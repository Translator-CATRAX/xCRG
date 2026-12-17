"""A run shares objects with the Retriever answers instead of deep-copying
them, so nothing it does afterwards may change one in place."""

import json
import random
import re
import sqlite3
import struct
from datetime import timedelta
from pathlib import Path

import pytest
from translator_tom import Response

import xcrg
from xcrg import ngd, pmid, retriever

GENE = "NCBIGene:999999"


def make_edge(rng: random.Random, subject: str, obj: str, direction: str, support: list[str] | None = None) -> dict:
    attributes: list[dict] = [
        {
            "attribute_type_id": "biolink:publications",
            "value": [f"PMID:{rng.randrange(10**6)}" for _ in range(rng.randrange(4))],
        },
        {"attribute_type_id": "biolink:evidence_count", "value": rng.randrange(9)},
        {"attribute_type_id": "biolink:has_confidence_score", "value": rng.random()},
    ]
    if support:
        attributes.append({"attribute_type_id": "biolink:support_graphs", "value": support})
    return {
        "subject": subject,
        "object": obj,
        "predicate": "biolink:affects",
        "knowledge_level": "knowledge_assertion",
        "agent_type": "manual_agent",
        "sources": [{"resource_id": "infores:ctd", "resource_role": "primary_knowledge_source"}],
        "qualifiers": [{
            "qualifier_type_id": "biolink:object_direction_qualifier",
            "qualifier_value": direction,
        }],
        "attributes": attributes,
    }


def make_node(name: str, category: str, sparse: bool = False) -> dict:
    node: dict = {"name": name, "categories": [category]}
    if not sparse:
        node["attributes"] = [{"attribute_type_id": "biolink:information_content", "value": 50.0}]
    return node


def make_retriever_answer(query: dict) -> dict:
    """A Retriever answer for the direct lookup or for one TF batch.

    It has what the run filters, merges and copies: results in the wrong
    direction or over subclass edges, edges with support graphs (some of them
    missing), and nodes that are sparser in one answer than in another.
    """
    qgraph = query["message"]["query_graph"]
    nodes = {GENE: make_node("target", "biolink:Gene")}
    edges: dict[str, dict] = {}
    results: list[dict] = []
    aux: dict[str, dict] = {}

    if "e0" not in qgraph["edges"]:
        rng = random.Random("direct")
        for c in range(0, 40, 3):
            chem = f"CHEBI:{c}"
            nodes[chem] = make_node(f"chem {c}", "biolink:SmallMolecule", sparse = bool(c % 2))
            edge_id = f"d-{c}"
            wrong_way = c == 9
            edges[edge_id] = make_edge(rng, GENE if wrong_way else chem, chem if wrong_way else GENE, "x")
            results.append({
                "node_bindings": {"chem": {"ids": [chem]}, "gene": {"ids": [GENE]}},
                "analyses": [{
                    "resource_id": "infores:retriever",
                    "edge_bindings": {"direct": {"ids": [edge_id]}},
                }],
            })
    else:
        qualifier = "biolink:object_direction_qualifier"
        d0 = qgraph["edges"]["e0"]["constraints"]["qualifiers"][0][qualifier]
        d1 = qgraph["edges"]["e1"]["constraints"]["qualifiers"][0][qualifier]
        for tf in qgraph["nodes"]["tf"]["ids"]:
            rng = random.Random(f"{tf}:{d0}:{d1}")
            if rng.random() < 0.9:
                continue
            nodes[tf] = make_node(tf, "biolink:Gene")
            e1 = f"e1-{tf}-{d1}"
            support_edge = f"s-{tf}-{d1}"
            aux[f"aux-{tf}-{d1}"] = {"edges": [support_edge, "missing-edge"]}
            edges[support_edge] = make_edge(rng, tf, GENE, d1)
            edges[e1] = make_edge(rng, tf, GENE, d1, support = [f"aux-{tf}-{d1}", "aux-missing"])
            for c in rng.sample(range(40), 6):
                chem = f"CHEBI:{c}"
                nodes[chem] = make_node(f"chem {c}", "biolink:SmallMolecule", sparse = not c % 2)
                e0 = f"e0-{c}-{tf}-{d0}"
                edges[e0] = make_edge(rng, chem, tf, d0)
                if rng.random() < 0.1:
                    edges[e0]["predicate"] = "biolink:subclass_of"
                results.append({
                    "node_bindings": {
                        "chem": {"ids": [chem]},
                        "tf": {"ids": [tf]},
                        "gene": {"ids": [GENE]},
                    },
                    "analyses": [{
                        "resource_id": "infores:retriever",
                        "edge_bindings": {"e0": {"ids": [e0]}, "e1": {"ids": [e1]}},
                    }],
                })

    message: dict = {"knowledge_graph": {"nodes": nodes, "edges": edges}, "results": results}
    if aux:
        message["auxiliary_graphs"] = aux
    return {"status": "Success", "schema_version": "2.0.0", "message": message}


def make_query() -> dict:
    return {
        "message": {
            "query_graph": {
                "nodes": {
                    "chem": {"categories": ["biolink:ChemicalEntity"]},
                    "gene": {"ids": [GENE], "categories": ["biolink:Gene"]},
                },
                "edges": {
                    "t": {
                        "subject": "chem",
                        "object": "gene",
                        "predicates": ["biolink:affects"],
                        "knowledge_type": "inferred",
                        "constraints": {
                            "qualifiers": [{
                                "biolink:object_aspect_qualifier": "activity_or_abundance",
                                "biolink:object_direction_qualifier": "decreased",
                            }]
                        },
                    }
                },
            }
        }
    }


@pytest.fixture
def config(tmp_path: Path) -> xcrg.Config:
    scores = {f"CHEBI:{c}": round(0.1 + c / 100, 2) for c in range(0, 40, 3)}
    rows = {GENE: json.dumps([[chem, score, 3] for chem, score in scores.items()])}
    for chem, score in scores.items():
        rows[chem] = json.dumps([["NCBIGene:1", 0.9, 3], [GENE, score, 3]])
    ngd_db_file = tmp_path / "curie_ngd.sqlite"
    with sqlite3.connect(ngd_db_file) as db:
        db.execute("CREATE TABLE curie_ngd (curie TEXT PRIMARY KEY, ngd TEXT)")
        db.executemany("INSERT INTO curie_ngd VALUES (?, ?)", rows.items())

    pmids_db_file = tmp_path / "curie_to_pmids.sqlite"
    with sqlite3.connect(pmids_db_file) as db:
        db.execute("CREATE TABLE curie_to_pmids (curie TEXT PRIMARY KEY, pmids BLOB)")
        for curie in [GENE] + [f"CHEBI:{c}" for c in range(40)]:
            db.execute("INSERT INTO curie_to_pmids VALUES (?, ?)", (curie, struct.pack("<4I", 1, 2, 3, 4)))

    ngd._NGD_NEIGHBOR_CACHE.clear()
    pmid._PMID_CACHE.clear()
    return xcrg.Config(
        retriever_url = "http://retriever.test/query",
        curie_ngd_db_file = ngd_db_file,
        curie_to_pmids_db_file = pmids_db_file,
        timeout = timedelta(seconds = 30),
        tf_batch_size = 200,
        cache_dir = None,
        debug_level = xcrg.Debug_Level.NONE,
    )


def run(monkeypatch: pytest.MonkeyPatch, config: xcrg.Config, kept: list | None = None) -> dict:
    """Run the query against the made-up Retriever; `kept` collects each answer
    it gave, with its content at the time."""
    async def lookup(ctx, progress, cache, query):
        response = Response.from_dict(make_retriever_answer(query.to_dict()))
        if kept is not None:
            kept.append((response, response.to_dict()))
        return 200, response

    monkeypatch.setattr(retriever, "_get_trapi_response_from_retriever", lookup)
    answer = xcrg.run_query(query = make_query(), config = config, reporter = xcrg.Stub_Reporter())
    # The NGD edges carry the time they were made
    text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(\+00:00)?", "T", json.dumps(answer, sort_keys = True))
    return json.loads(text)


def test_run_exercises_filter_merge_and_copy(monkeypatch, config):
    message = run(monkeypatch, config)["message"]

    assert len(message["results"]) > 10
    assert any(key.startswith("aux-") for key in message["auxiliary_graphs"])
    # A missing support graph is trimmed from the copy of the edge
    support = [
        attribute["value"]
        for edge in message["knowledge_graph"]["edges"].values()
        for attribute in edge.get("attributes") or []
        if attribute["attribute_type_id"] == "biolink:support_graphs"
        and attribute["value"][0].startswith("aux-")
    ]
    assert support
    assert all("aux-missing" not in value for value in support)
    # ...and a missing edge from the copy of the support graph
    assert all(
        "missing-edge" not in graph["edges"]
        for key, graph in message["auxiliary_graphs"].items()
        if key.startswith("aux-")
    )


def test_run_leaves_retriever_answers_unchanged(monkeypatch, config):
    kept: list = []
    run(monkeypatch, config, kept)

    assert len(kept) > 1
    for response, before in kept:
        assert response.to_dict() == before


def test_repeated_run_gives_the_same_answer(monkeypatch, config):
    assert run(monkeypatch, config) == run(monkeypatch, config)
