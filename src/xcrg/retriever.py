from __future__ import annotations

import asyncio
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import httpx
from translator_tom import (
    Edge,
    EdgeID,
    QNodeID,
    Query,
    QueryGraph,
    Response,
    Result,
)

from . import trapi
from .constants import DIRECT_QEDGE_ID, TF_QNODE_ID, TP53_CURIE
from .context import Run_Context
from .models import Message_Statistics, Progress_Tracker
from .reporting import Reporter
from .utilities import format_json_for_log, make_stable_id

# The expires_at value when TTL is not set.
# The value needs to be implausible, but also not extreme.
# This is because systems like Windows can have hard limits on their datetime data structures.
NO_TTL = timedelta(weeks = 52 * 100)

_CACHE_DB_FILENAME = "retriever_cache.db"
_CACHE_LOCK = asyncio.Lock() # Avoid race conditions with asyncio
_CACHE: Retriever_Cache | None = None


@dataclass
class Retriever_Cache:
    reporter         : Reporter
    cache_dir        : Path
    connection       : sqlite3.Connection = field(init = False)
    ttl              : timedelta | None   = field(default = None)
    cleanup_interval : timedelta          = field(default = timedelta(days = 1))
    next_cleanup     : datetime           = field(init = False)

    def __post_init__(self):
        self.connection = sqlite3.connect(
            database = self.cache_dir / _CACHE_DB_FILENAME,
            check_same_thread = False
            # TODO Python 3.12+: autocommit = False,
        )
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS Cache_Entry (
                filename   TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
        """)
        self.connection.commit()
        self.next_cleanup = datetime.now(UTC) + self.cleanup_interval

    def get_entries(self) -> list[tuple[Path, datetime]]:
        entries = list[tuple[Path, datetime]]()
        try:
            rows = self.connection.execute("SELECT * FROM Cache_Entry").fetchall()
            for (filename, expires_at) in rows:
                entries.append((self.cache_dir / filename, datetime.fromtimestamp(expires_at, UTC)))
        except Exception as e:
            self.reporter.warning("Failed to get entries: %s", e)
        return entries

    def remove_all_files(self):
        try:
            self.reporter.debug("Removing all cache files: %s", self.cache_dir)
            self.connection.execute("DELETE FROM Cache_Entry")
            self.connection.commit()
            for pattern in ("*.json", "*.tmp"):
                for file in self.cache_dir.glob(pattern):
                    file.unlink()
                    self.reporter.debug("Removed cache file: %s", file)
            self.reporter.debug("All cache files removed OK")
        except Exception as e:
            self.reporter.warning("Failed to clear cache: %s", e)

    def remove_expired_files(self):
        try:
            self.next_cleanup = datetime.now(UTC) + self.cleanup_interval
            self.reporter.debug("Removing expired cache files: %s", self.cache_dir)
            rows = self.connection.execute("""
                DELETE FROM Cache_Entry
                WHERE expires_at <= UNIXEPOCH()
                RETURNING filename
            """).fetchall()
            self.connection.commit()
            for (filename,) in rows:
                file = self.cache_dir / filename
                if not file.exists():
                    self.reporter.warning("Skipping missing cache file: %s", file)
                    continue
                file.unlink()
                self.reporter.debug("Removed cache file: %s", file)
        except Exception as e:
            self.reporter.warning("Failed to remove expired cache files: %s", e)

    def write_file(self, filename: str, payload: str):
        file = self.cache_dir / filename
        try:
            expires_at = datetime.now(UTC) + (self.ttl or NO_TTL)
            self.connection.execute("""
                INSERT INTO Cache_Entry (filename, expires_at)
                VALUES (?, ?)
                ON CONFLICT (filename) DO UPDATE SET
                    expires_at = EXCLUDED.expires_at
            """, (filename, expires_at.timestamp()))
            self.connection.commit()
            tmp_file = self.cache_dir / f"{uuid.uuid4()}.tmp"
            with open(tmp_file, "w", encoding = "utf-8") as f:
                f.write(payload)
                f.flush()
            tmp_file.replace(file) # ought to be atomic
            self.reporter.debug("Wrote cache file: %s", file)
        except Exception as e:
            self.reporter.warning("Failed to write cache file %s: %s", file, e)

    def read_file(self, filename: str) -> str | None:
        file = self.cache_dir / filename
        try:
            row = self.connection.execute("SELECT * FROM Cache_Entry WHERE filename = ?", (filename,)).fetchone()
            if not row: return None
            (filename, expires_at) = row
            if not file.exists(): return None
            if expires_at <= datetime.now(UTC).timestamp(): return None
            with open(file, "r", encoding = "utf-8") as f:
                return f.read()
        except Exception as e:
            self.reporter.warning("Failed to read cache file %s: %s", file, e)
            return None
        finally:
            if self.next_cleanup <= datetime.now(UTC):
                self.remove_expired_files()

def _result_has_edge_predicate(
    result: Result,
    edges: dict[EdgeID, Edge],
    predicate: str
) -> bool:
    """Return True when any bound knowledge graph edge has the given predicate."""
    for analysis in result.analyses_list:
        for binding in analysis.edge_bindings_dict.values():
            edge = edges.get(binding.ids[0])
            if not edge:
                continue
            if edge.predicate == predicate:
                return True
    return False


def _result_preserves_direct_direction(
    result: Result,
    edges: dict[EdgeID, Edge],
    subject_qid: QNodeID,
    object_qid: QNodeID,
) -> bool:
    """Check that a direct result preserves the original source->target direction."""
    source_id = trapi.get_bound_node_curie(result, subject_qid)
    target_id = trapi.get_bound_node_curie(result, object_qid)
    if not source_id or not target_id:
        return False

    for analysis in result.analyses_list:
        edge_bindings = analysis.edge_bindings or {}

        direct_bindings = edge_bindings.get(DIRECT_QEDGE_ID)
        if not direct_bindings: return False

        for binding_id in direct_bindings.ids:
            edge = edges.get(binding_id)
            if not edge or edge.subject != source_id or edge.object != target_id:
                return False

    return True


def _result_preserves_direction(
    result: Result,
    edges: dict[EdgeID, Edge],
    subject_qid: QNodeID,
    object_qid: QNodeID,
) -> bool:
    """Check that the result preserves source->tf and tf->target edge directions."""
    source_curie = trapi.get_bound_node_curie(result, subject_qid)
    tf_curie = trapi.get_bound_node_curie(result, TF_QNODE_ID)
    target_curie = trapi.get_bound_node_curie(result, object_qid)
    if not source_curie or not tf_curie or not target_curie:
        return False

    for analysis in result.analyses_list:
        e0_bindings = analysis.edge_bindings_dict.get("e0")
        e1_bindings = analysis.edge_bindings_dict.get("e1")
        if not e0_bindings or not e1_bindings: return False

        for binding_id in e0_bindings.ids:
            edge = edges.get(binding_id)
            if not edge or edge.subject != source_curie or edge.object != tf_curie:
                return False

        for binding_id in e1_bindings.ids:
            edge = edges.get(binding_id)
            if not edge or edge.subject != tf_curie or edge.object != target_curie:
                return False

    return True


def _filter_direct_response(ctx: Run_Context, response: Response) -> Response:
    """Filter subclass and wrong-direction results from a direct Retriever response."""
    message = response.message

    edges: dict[EdgeID, Edge] = {}
    if message.knowledge_graph:
        edges = message.knowledge_graph.edges_dict

    filtered_results: list[Result] = []
    for result in message.results_list:
        if _result_has_edge_predicate(result, edges, "biolink:subclass_of"):
            continue
        if not _result_preserves_direct_direction(result, edges, ctx.subject_qid, ctx.object_qid):
            continue
        filtered_results.append(result)

    # Only the result list differs, so the graphs are shared rather than copied
    filtered_message = message.model_copy()
    filtered_message.results = filtered_results

    # Stamp response with version information if upstream omitted it
    return Response(
        schema_version = response.schema_version or ctx.trapi_schema_version,
        biolink_version = response.biolink_version or ctx.config.biolink_version,
        data_release_versions = response.data_release_versions,
        message = filtered_message,
    )


def _filter_inferred_response(ctx: Run_Context, response: Response) -> Response:
    """Filter subclass and wrong-direction results from a two-hop Retriever response."""
    message = response.message

    edges = dict[EdgeID, Edge]()
    if message.knowledge_graph:
        edges = message.knowledge_graph.edges_dict

    filtered_results = []
    for result in message.results_list:
        tf_id = trapi.get_bound_node_curie(result, TF_QNODE_ID)
        if tf_id == TP53_CURIE:
            continue
        if _result_has_edge_predicate(result, edges, "biolink:subclass_of"):
            continue
        if not _result_preserves_direction(result, edges, ctx.subject_qid, ctx.object_qid):
            continue
        filtered_results.append(result)

    # Only the result list differs, so the graphs are shared rather than copied
    filtered_message = message.model_copy()
    filtered_message.results = filtered_results

    # Stamp response with version information if upstream omitted it
    return Response(
        schema_version = response.schema_version or ctx.trapi_schema_version,
        biolink_version = response.biolink_version or ctx.config.biolink_version,
        data_release_versions = response.data_release_versions,
        message = filtered_message
    )


async def process_http_response(response: httpx.Response, progress: Progress_Tracker) -> str:
    """Assemble and track progress for a streaming HTTP response."""
    total_bytes = int(response.headers["Content-Length"])
    progress.max_value = total_bytes

    data = bytearray(total_bytes)
    offset = 0

    async for chunk in response.aiter_bytes():
        start  = offset
        end    = start + len(chunk)
        offset = end

        data[start:end] = chunk

        progress.current_value = response.num_bytes_downloaded
        progress.notify_upstream()

    return data.decode("utf-8")


async def _get_trapi_response_from_retriever(
    ctx: Run_Context,
    progress: Progress_Tracker,
    cache: Retriever_Cache | None,
    query: Query
) -> tuple[int, Response]:
    """Make HTTP query to Retriever and return HTTP status code + TRAPI Response"""

    # Try and return a cached TRAPI Response if appropriate options are set
    cache_filename: str | None = None
    if cache:
        cache_filename: str = make_stable_id("retriever_trapi_response", query) + ".json"
        if not query.get_parameters().bypass_cache and (text := cache.read_file(cache_filename)):
            ctx.reporter.info(f"Returning cached TRAPI response: {cache_filename}")
            progress.finish_and_notify_upstream()
            return 200, Response.from_json(text)

    # TODO: We need to clarify the correct behavior for timeout
    # TODO: timeout = httpx.Timeout(ctx.timeout - ctx.elapsed_time().seconds)
    timeout = httpx.Timeout(timeout = ctx.timeout.total_seconds())

    async with httpx.AsyncClient(timeout = timeout) as client:
        http_response_status_code: int
        http_response_text: str

        async with client.stream("POST", ctx.config.retriever_url, json = query.to_dict()) as http_response:
            http_response_status_code = http_response.status_code
            http_response_text = await process_http_response(http_response, progress)

            if http_response.is_error:
                ctx.reporter.error(
                    "xCRG Retriever HTTP error %s from %s: %s",
                    http_response_status_code,
                    ctx.config.retriever_url,
                    http_response_text[:2000],
                )
                http_response.raise_for_status()


        # Write HTTP response to cache if appropriate options are set
        if cache and cache_filename:
            ctx.reporter.debug(f"Writing TRAPI Response to cache file: {cache_filename}")
            cache.write_file(cache_filename, http_response_text)

        progress.finish_and_notify_upstream()
        return http_response_status_code, Response.from_json(http_response_text)


async def run_sync_lookup(ctx: Run_Context, progress: Progress_Tracker, query: Query) -> Response:
    """Run a sync Retriever lookup and return its TRAPI response."""
    ctx.reporter.info("Sending xCRG lookup query to %s", ctx.config.retriever_url)
    ctx.reporter.debug(
        "xCRG Retriever query graph: %s",
        format_json_for_log(query.message.query_graph),
    )

    # Initialize cache singleton to manage TRAPI Responses from Retriever
    global _CACHE
    async with _CACHE_LOCK:
        if not _CACHE and (cache_dir := ctx.get_cache_dir()):
            _CACHE = Retriever_Cache(ctx.reporter, cache_dir, ctx.config.cache_ttl)
            if _CACHE and ctx.config.cache_clear_on_start:
                _CACHE.remove_all_files()

    # TODO: xCRG Retriever parameters: {"tiers": [0], "timeout": 210}
    #  I do not think these parameters are being used like this (at least anymore)
    # reporter.debug(
    #     "xCRG Retriever parameters: %s",
    #     format_json_for_log(query.parameters),
    # )
    http_status_code, response = await _get_trapi_response_from_retriever(ctx, progress, _CACHE, query)

    message = response.message
    if not message:
        raise ValueError("Retriever response did not contain a TRAPI message.")

    counts = Message_Statistics.get_from(response)
    ctx.reporter.info(
        "xCRG Retriever response HTTP %s; status=%s; results=%s; nodes=%s; edges=%s; description=%s",
        http_status_code,
        response.status,
        counts.result_count,
        counts.node_count,
        counts.edge_count,
        response.description,
    )

    if response.status != "Success":
        ctx.reporter.warning(
            "xCRG Retriever returned non-complete status %s: %s",
            response.status,
            response.description,
        )
        for entry in response.logs_list[:5]:
            ctx.reporter.info("xCRG Retriever log [%s] %s", entry.level or "INFO", entry.message)

    # ctx.debug_dump_json("raw_response", response)

    # Filter response to ensure we have results with correct subclasses, directions, etc.
    qgraph = cast(QueryGraph, query.message.query_graph)
    if trapi.is_two_hop_query(qgraph):
        response = _filter_inferred_response(ctx, response)
    else:
        response = _filter_direct_response(ctx, response)

    return response
