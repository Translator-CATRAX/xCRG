"""Reusable xCRG direct and inferred lookup logic."""

from __future__ import annotations

import asyncio
import json
import uuid
from copy import deepcopy
from typing import cast, overload

from opentelemetry import trace
from translator_tom import (
    CURIE,
    Analysis,
    Attribute,
    AuxGraphID,
    AuxiliaryGraph,
    AuxiliaryGraphsDict,
    Edge,
    EdgeBinding,
    EdgeID,
    FastJsonValue,
    KnowledgeGraph,
    Message,
    Node,
    NodeBinding,
    QEdge,
    QEdgeID,
    QNodeID,
    Qualifier,
    Query,
    QueryGraph,
    Response,
    Result,
    RetrievalSource,
)

from . import Debug_Level, ngd, ranking, retriever, trapi
from .config import Config
from .constants import DIRECT_QEDGE_ID
from .context import Run_Context
from .models import (
    # Debug_Summary,
    Progress_Tracker,
    TF_Batch_Summary,
    DIRECTION_TEMPLATES,
    Direction_Template,
    Message_Statistics,
    Progress_Key,
    TF_Batch,
    Template_Summary,
)
from .queries import Direction, build_one_hop_query, build_relaxed_two_hop_queries, build_two_hop_query, validate_query
from .reporting import Log_Reporter, Reporter, Stub_Reporter
from .utilities import XCRG_Result, make_stable_id

DEFAULT_REPORTER = Log_Reporter()
# Defer to the parent application to instantiate global opentelemetry provider.
# We can put tracer in a separate module if we wind up using it elsewhere.
tracer = trace.get_tracer("xcrg")


# def build_combined_query_graph(ctx: Run_Context) -> QueryGraph:
#     """Build a response query graph that can bind direct and TF-mediated results."""
#     query = build_one_hop_query(ctx)
#     assert (qgraph := query.message.query_graph)
#     qgraph.nodes[TF_QNODE_ID] = QNode(
#         ids = ctx.tf_list,
#         categories = ["biolink:Gene"]
#     )
#     qgraph.edges_dict["e0"] = QEdge(
#         subject = ctx.subject_qid,
#         predicates = ["biolink:affects"],
#         object = TF_QNODE_ID
#     )
#     qgraph.edges_dict["e1"] = QEdge(
#         subject = TF_QNODE_ID,
#         predicates = ["biolink:affects"],
#         object = ctx.object_qid
#     )
#     return qgraph


def merge_responses(ctx: Run_Context, responses: list[Response], query_graph: QueryGraph) -> Response:
    """Merge filtered Retriever responses into a single TRAPI response."""
    nodes = dict[CURIE, Node]()
    edges = dict[EdgeID, Edge]()
    aux_graph = AuxiliaryGraphsDict()
    seen_results = set()
    results = list[Result]()

    schema_version: str | None = None
    biolink_version: str | None = None
    data_release_versions: dict[str, str] | None = None

    for response in responses:
        message = response.message

        if not schema_version: schema_version = response.schema_version
        if not biolink_version: biolink_version = response.biolink_version
        if not data_release_versions: data_release_versions = response.data_release_versions

        if kg_graph := message.knowledge_graph:
            merge_retriever_nodes(nodes, kg_graph.nodes)
            merge_retriever_edges(edges, kg_graph.edges_dict)

        aux_graph.update(message.auxiliary_graphs_dict)

        for result in message.results_list:
            # TODO: Is there a better way to do this?
            result_dict = result.to_dict()
            key = json.dumps(
                {
                    "node_bindings": result_dict.get('node_bindings', {}),
                    "analyses": result_dict.get('analyses', [])
                },
                sort_keys=True,
            )

            if key not in seen_results:
                seen_results.add(key)
                results.append(result)

    return Response(
        schema_version = schema_version or ctx.trapi_schema_version,
        biolink_version = biolink_version or ctx.biolink_version,
        data_release_versions = data_release_versions,
        message = Message(
            query_graph = query_graph,
            knowledge_graph = KnowledgeGraph(nodes = nodes, edges = edges),
            results = results,
            auxiliary_graphs = aux_graph or None # cannot be empty in TRAPI 2.0
        )
    )


def merge_retriever_nodes(merged_nodes: dict[CURIE, Node], incoming_nodes: dict[CURIE, Node]) -> None:
    """Merge Retriever KG nodes without letting sparse duplicates erase metadata."""
    for node_id, incoming_node in incoming_nodes.items():
        existing_node = merged_nodes.get(node_id)
        if existing_node is None or metadata_weight(incoming_node) > metadata_weight(existing_node):
            merged_nodes[node_id] = deepcopy(incoming_node)


def merge_retriever_edges(merged_edges: dict[EdgeID, Edge], incoming_edges: dict[EdgeID, Edge]) -> None:
    """Merge Retriever KG edges without letting sparse duplicates erase metadata."""
    for edge_id, incoming_edge in incoming_edges.items():
        existing_edge = merged_edges.get(edge_id)
        if existing_edge is None or metadata_weight(incoming_edge) > metadata_weight(existing_edge):
            merged_edges[edge_id] = deepcopy(incoming_edge)


# TODO: This function needs to be reevaluated after the typing refactor
def metadata_weight(entity: Edge | Node | None) -> int:
    """Approximate how much Retriever-provided metadata an entity carries."""
    if entity is None:
        return 0
    weight = 1 # +1 simply for existing
    match entity:
        case Edge() as e:
            weight += len(e.sources)
            weight += len(e.attributes_list)
            weight += len(e.qualifiers_list)
        case Node() as n:
            weight += len(n.attributes_list)
            weight += len(n.categories)
            if n.name:
                weight += 1
    return weight


def query_qualifiers_to_edge_qualifiers(qedge: QEdge) -> list[Qualifier]:
    """Convert the first QEdge qualifier set into KG edge qualifiers."""
    qualifier_constraints = qedge.constraints
    if not qualifier_constraints: return []
    return [
        Qualifier(qualifier_type_id = type_id, qualifier_value = value)
        for qualifier in qualifier_constraints.qualifiers_list
        for type_id, value in qualifier.items()
    ]


def make_xcrg_inferred_edge(
    ctx: Run_Context,
    subject_id: CURIE,
    object_id: CURIE,
    original_qedge: QEdge,
    support_graph_ids: list[str],
) -> tuple[EdgeID, Edge]:
    """Create the final source->target inferred edge supported by TF paths."""
    predicate = (original_qedge.predicates_list or ["biolink:affects"])[0]

    edge_id = make_stable_id(
        "xcrg_inferred_edge",
        {
            "source": subject_id,
            "target": object_id,
            "predicate": predicate,
            "support_graphs": support_graph_ids,
        },
    )

    edge = Edge(
        subject = subject_id,
        predicate = predicate,
        object = object_id,
        qualifiers = query_qualifiers_to_edge_qualifiers(original_qedge) or None,
        knowledge_level = "prediction",
        agent_type = "computational_model",
        attributes = [
            Attribute(
                attribute_type_id = "biolink:knowledge_level",
                value = "prediction",
                attribute_source = ctx.config.resource_id
            ),
            Attribute(
                attribute_type_id = "biolink:agent_type",
                value = "computational_model",
                attribute_source = ctx.config.resource_id
            ),
            Attribute(
                attribute_type_id = "biolink:support_graphs",
                value = cast(FastJsonValue, support_graph_ids), # TODO
                attribute_source = ctx.config.resource_id
            ),
        ],
        sources = [
            RetrievalSource(
                resource_id = ctx.config.resource_id,
                resource_role = "primary_knowledge_source"
            )
        ]
    )

    return edge_id, edge


def copy_query_bound_node(
    qnode_id: QNodeID,
    node_id: CURIE | None,
    original_qgraph: QueryGraph,
    retriever_nodes: dict[CURIE, Node],
    final_nodes: dict[CURIE, Node],
) -> None:
    """Copy explicit query-node metadata for a pinned answer endpoint."""
    if not node_id or node_id in final_nodes:
        return

    retriever_node = retriever_nodes.get(node_id)
    if retriever_node and retriever_node.categories:
        return

    qnode = original_qgraph.nodes.get(qnode_id)
    if not qnode:
        return

    if node_id not in qnode.ids_list:
        return

    categories = qnode.categories_list
    if not qnode.categories:
        return

    final_nodes[node_id] = Node(
        categories = deepcopy(categories),
        attributes = [],
    )


def copy_retriever_edge_and_nodes(
    edge_id: EdgeID | None,
    retriever_edges: dict[EdgeID, Edge],
    retriever_nodes: dict[CURIE, Node],
    final_edges: dict[EdgeID, Edge],
    final_nodes: dict[CURIE, Node],
    retriever_auxiliary_graphs: AuxiliaryGraphsDict | None = None,
    final_auxiliary_graphs: AuxiliaryGraphsDict | None = None,
    copied_auxiliary_graphs: set[AuxGraphID] | None = None,
) -> bool:
    """Copy a Retriever KG edge and endpoint nodes verbatim when present."""
    if not edge_id or edge_id not in retriever_edges:
        return False

    edge = deepcopy(retriever_edges[edge_id])
    subject_id = edge.subject
    object_id = edge.object

    if not node_is_present_for_evidence(subject_id, retriever_nodes, final_nodes):
        return False
    if not node_is_present_for_evidence(object_id, retriever_nodes, final_nodes):
        return False

    final_edges[edge_id] = edge
    trapi.copy_node(subject_id, retriever_nodes, final_nodes)
    trapi.copy_node(object_id, retriever_nodes, final_nodes)
    copy_retriever_edge_support_graphs(
        edge,
        retriever_edges,
        retriever_nodes,
        cast(dict, retriever_auxiliary_graphs), # TODO
        final_edges,
        final_nodes,
        final_auxiliary_graphs,
        copied_auxiliary_graphs,
    )

    return True


def copy_retriever_edge_support_graphs(
    edge: Edge,
    retriever_edges: dict[EdgeID, Edge],
    retriever_nodes: dict[CURIE, Node],
    retriever_auxiliary_graphs: AuxiliaryGraphsDict,
    final_edges: dict[EdgeID, Edge],
    final_nodes: dict[CURIE, Node],
    final_auxiliary_graphs: AuxiliaryGraphsDict | None,
    copied_auxiliary_graphs: set[AuxGraphID] | None,
) -> None:
    """Copy Retriever auxiliary graphs referenced by edge support_graphs attrs."""
    if final_auxiliary_graphs is None:
        return

    if not retriever_auxiliary_graphs:
        remove_edge_support_graph_attrs(edge)
        return

    if copied_auxiliary_graphs is None:
        copied_auxiliary_graphs = set()

    for support_graph_id in get_edge_support_graph_ids(edge):
        copy_retriever_auxiliary_graph(
            support_graph_id,
            retriever_edges,
            retriever_nodes,
            retriever_auxiliary_graphs,
            final_edges,
            final_nodes,
            final_auxiliary_graphs,
            copied_auxiliary_graphs,
        )

    trim_edge_support_graph_attrs(edge, final_auxiliary_graphs)


def trim_edge_support_graph_attrs(edge: Edge, aux_graph: AuxiliaryGraphsDict) -> None:
    """Drop support graph references that are not present in final aux graphs."""
    trimmed_attributes = []

    for attribute in edge.attributes_list:
        if attribute.attribute_type_id != "biolink:support_graphs":
            trimmed_attributes.append(attribute)
            continue

        value = attribute.value

        if isinstance(value, list):
            copied_values = [
                support_graph_id
                for support_graph_id in value
                if support_graph_id in aux_graph
            ]
            if copied_values:
                copied_attribute = deepcopy(attribute)
                copied_attribute.value = cast(FastJsonValue, copied_values) # TODO
                trimmed_attributes.append(copied_attribute)
        elif isinstance(value, str) and value in aux_graph:
            trimmed_attributes.append(attribute)

    edge.attributes = trimmed_attributes


def remove_edge_support_graph_attrs(edge: Edge) -> None:
    """Remove support_graphs attrs when no Retriever aux graph map is available."""
    edge.attributes = [
        attribute
        for attribute in edge.attributes_list
        if attribute.attribute_type_id != "biolink:support_graphs"
    ]


def get_edge_support_graph_ids(edge: Edge) -> list[AuxGraphID]:
    """Return support graph IDs referenced by a Retriever KG edge."""
    support_graph_ids = list[AuxGraphID]()
    for attribute in edge.attributes_list:
        if attribute.attribute_type_id != "biolink:support_graphs":
            continue
        value = attribute.value
        if isinstance(value, list):
            support_graph_ids.extend(item for item in value if isinstance(item, str))
        elif isinstance(value, str):
            support_graph_ids.append(value)
    return support_graph_ids


def copy_retriever_auxiliary_graph(
    support_graph_id: AuxGraphID,
    retriever_edges: dict[EdgeID, Edge],
    retriever_nodes: dict[CURIE, Node],
    retriever_auxiliary_graphs: AuxiliaryGraphsDict,
    final_edges: dict[EdgeID, Edge],
    final_nodes: dict[CURIE, Node],
    final_auxiliary_graphs: AuxiliaryGraphsDict,
    copied_auxiliary_graphs: set[AuxGraphID],
) -> bool:
    """Copy a Retriever auxiliary graph and its referenced KG edges."""
    if support_graph_id in final_auxiliary_graphs:
        return True
    if support_graph_id in copied_auxiliary_graphs:
        return support_graph_id in final_auxiliary_graphs

    aux_graph = retriever_auxiliary_graphs.get(support_graph_id)
    if not aux_graph:
        return False

    copied_auxiliary_graphs.add(support_graph_id)
    copied_edges = []

    for edge_id in aux_graph.edges:
        # TODO: This if block is pretty gnarly
        if edge_id in final_edges or copy_retriever_edge_and_nodes(
            edge_id,
            retriever_edges,
            retriever_nodes,
            final_edges,
            final_nodes,
            retriever_auxiliary_graphs,
            final_auxiliary_graphs,
            copied_auxiliary_graphs,
        ):
            copied_edges.append(edge_id)

    if not copied_edges:
        return False

    copied_auxiliary_graph = deepcopy(aux_graph)
    copied_auxiliary_graph.edges = copied_edges
    final_auxiliary_graphs[support_graph_id] = copied_auxiliary_graph

    return True


def node_is_present_for_evidence(
    node_id: CURIE | None,
    retriever_nodes: dict[CURIE, Node],
    final_nodes: dict[CURIE, Node],
) -> bool:
    """Return True when an evidence edge has an endpoint node to reference."""
    if not node_id:
        return False
    if node_id in final_nodes:
        return True
    return node_id in retriever_nodes


def add_direct_evidence(final_result: XCRG_Result, bindings: list[EdgeBinding]) -> None:
    """Attach direct one-hop KG edge bindings to a final result."""
    for binding in bindings:
        for edge_id in binding.ids:
            final_result.xcrg_direct_binding_ids.add(edge_id)


def add_support_path_edges(final_result: XCRG_Result, path_edge_ids: list[EdgeID]) -> None:
    """Collect unique TF-mediated path edges for the final predicted edge."""
    for edge_id in path_edge_ids:
        if edge_id in final_result.xcrg_support_edge_ids:
            continue
        final_result.xcrg_support_edge_ids.add(edge_id)


def finalize_clean_result_analyses(
    ctx: Run_Context,
    final_result: XCRG_Result,
    original_qgraph: QueryGraph,
    retriever_nodes: dict[CURIE, Node],
    retriever_edges: dict[EdgeID, Edge],
    retriever_auxiliary_graphs: AuxiliaryGraphsDict,
    kg_nodes: dict[CURIE, Node],
    kg_edges: dict[EdgeID, Edge],
    auxiliary_graphs: AuxiliaryGraphsDict,
    original_qedge_id: QEdgeID,
    original_qedge: QEdge,
) -> None:
    """Build final Retriever/xCRG analyses after evidence grouping."""
    source_qnode = original_qedge.subject
    source_id = final_result.node_bindings[source_qnode].ids[0]
    copy_query_bound_node(
        source_qnode,
        source_id,
        original_qgraph,
        retriever_nodes,
        kg_nodes,
    )

    target_qnode = original_qedge.object
    target_id = final_result.node_bindings[target_qnode].ids[0]
    copy_query_bound_node(
        target_qnode,
        target_id,
        original_qgraph,
        retriever_nodes,
        kg_nodes,
    )

    xcrg_bindings = list[EdgeID]()

    direct_bindings = final_result.xcrg_direct_binding_ids
    for edge_id in direct_bindings:
        if copy_retriever_edge_and_nodes(
            edge_id,
            retriever_edges,
            retriever_nodes,
            kg_edges,
            kg_nodes,
            retriever_auxiliary_graphs,
            auxiliary_graphs,
        ):
            xcrg_bindings.append(edge_id)

    support_edges = final_result.xcrg_support_edge_ids
    copied_support_edges = [
        edge_id
        for edge_id in support_edges
        if copy_retriever_edge_and_nodes(
            edge_id,
            retriever_edges,
            retriever_nodes,
            kg_edges,
            kg_nodes,
            retriever_auxiliary_graphs,
            auxiliary_graphs,
        )
    ]

    if copied_support_edges:
        support_graph_id = make_stable_id(
            "xcrg_support",
            {
                "source": source_id,
                "target": target_id,
                "edges": copied_support_edges,
            },
        )

        auxiliary_graphs[support_graph_id] = AuxiliaryGraph(edges = copied_support_edges)

        trapi.copy_node(source_id, retriever_nodes, kg_nodes)
        trapi.copy_node(target_id, retriever_nodes, kg_nodes)

        inferred_edge_id, inferred_edge = make_xcrg_inferred_edge(
            ctx,
            source_id,
            target_id,
            original_qedge,
            [support_graph_id]
        )

        kg_edges[inferred_edge_id] = inferred_edge
        xcrg_bindings.append(inferred_edge_id)

    if xcrg_bindings:
        analysis = Analysis(
            resource_id = ctx.config.resource_id,
            edge_bindings = {
                original_qedge_id: EdgeBinding(ids = xcrg_bindings)
            }
        )
        ngd.add_ngd_analysis_support_graph(
            ctx,
            analysis,
            final_result.ngd_score,
            kg_edges,
            kg_nodes,
            auxiliary_graphs,
            retriever_nodes,
            source_id,
            target_id
        )
        final_result.analyses = [analysis]
    else:
        final_result.analyses = []


def build_trapi_clean_response(ctx: Run_Context, old_response: Response) -> Response:
    """Convert debug-shaped direct+2-hop results into one-hop TRAPI results."""
    old_kgraph = old_response.message.knowledge_graph or KnowledgeGraph.new()
    old_aux_graphs = old_response.message.auxiliary_graphs_dict

    new_qgraph = deepcopy(ctx.query_graph)
    new_kgraph = KnowledgeGraph.new()
    new_aux_graphs = AuxiliaryGraphsDict()

    new_results = dict[tuple[CURIE, CURIE], XCRG_Result]()

    progress = ctx.get_progress_tracker(Progress_Key.FINALIZING)
    # x2 because we iterate twice over the results
    progress.max_value = len(old_response.message.results_list) * 2

    for old_result in old_response.message.results_list:
        subject_id = trapi.get_bound_node_curie(old_result, ctx.subject_qid)
        object_id = trapi.get_bound_node_curie(old_result, ctx.object_qid)
        if not subject_id or not object_id:
            continue

        key = (subject_id, object_id)

        new_result: XCRG_Result
        if key in new_results:
            new_result = new_results[key]
        else:
            new_result = XCRG_Result(node_bindings = {
                ctx.subject_qid: NodeBinding(ids = [subject_id]),
                ctx.object_qid: NodeBinding(ids = [object_id])
            })
            new_results[key] = new_result

        if trapi.is_two_hop_result(old_result):
            path_edge_ids: list[str] = [
                edge_id
                for qedge_id in ("e0", "e1")
                for binding in trapi.get_edge_bindings(old_result, qedge_id)
                for edge_id in binding.ids
            ]
            if path_edge_ids:
                add_support_path_edges(new_result, path_edge_ids)
        else:
            add_direct_evidence(new_result, trapi.get_edge_bindings(old_result, DIRECT_QEDGE_ID))

        progress.increment_and_notify_upstream()


    ranked_results = ranking.rank_results(ctx, old_response, list(new_results.values()))
    total = len(ranked_results)

    final_results = list[Result]()
    for i, result in enumerate(ranked_results):
        finalize_clean_result_analyses(
            ctx,
            result,
            new_qgraph,
            old_kgraph.nodes,
            old_kgraph.edges_dict,
            old_aux_graphs,
            new_kgraph.nodes,
            new_kgraph.edges_dict,
            new_aux_graphs,
            ctx.query_edge_id,
            ctx.query_edge
        )

        # Assign rank-derived TRAPI Analysis.score values
        score = float(total - i) / total
        for analysis in result.analyses:
            if ctx.resource_id != analysis.resource_id:
                continue
            analysis.score = score
            analysis.scoring_method = ctx.scoring_method

        final_results.append(result.to_trapi_result())
        progress.increment_and_notify_upstream()

    progress.finish_and_notify_upstream()

    return Response(
        schema_version = old_response.schema_version,
        biolink_version = old_response.biolink_version,
        data_release_versions = old_response.data_release_versions,
        message = Message(
            query_graph = new_qgraph,
            knowledge_graph = new_kgraph,
            results = final_results,
            auxiliary_graphs = new_aux_graphs or None # cannot be empty in TRAPI 2.0
        )
    )


async def run_direct_lookup(ctx: Run_Context) -> Response:
    """Run a direct (one-hop) xCRG lookup."""
    progress = ctx.get_progress_tracker(Progress_Key.LOOKUP_QUERY)
    return await retriever.run_sync_lookup(ctx, progress, ctx.query)


async def _run_batched_tf_mediated_lookup(ctx: Run_Context) -> Response:
    final_direction = trapi.get_qualifier_value(ctx.query_edge, "biolink:object_direction_qualifier") or ""
    templates = DIRECTION_TEMPLATES[Direction(final_direction.lower())] # TODO: raise better error message

    ctx.reporter.info(
        "Running inferred xCRG lookup with %s TFs across %s batches of up to %s IDs.",
        len(ctx.tf_list),
        len(ctx.inferred_batches),
        ctx.config.tf_batch_size,
    )

    # TODO: FIX THIS
    # debug_summary = Debug_Summary(
    #     query_id = ctx.query_id,
    #     debug_run_dir = str(ctx.debug_ctx and ctx.debug_ctx.run_dir or ""), # TODO
    #     final_direction = final_direction,
    #     tf_count = len(ctx.tf_list),
    #     batch_size = ctx.config.tf_batch_size,
    #     batch_count = len(ctx.inferred_batches),
    #     direct_response = Message_Statistics.get_from(direct_response)
    # )

    # Represents the task that will be performed for each batch
    async def process_batch(batch: TF_Batch) -> tuple[Response, TF_Batch_Summary]:
        two_hop_query = build_two_hop_query(ctx, batch.tf_ids, batch.template[0], batch.template[1])
        ctx.debug_dump_json(f"batch_query_{batch.key}", two_hop_query)

        response = await retriever.run_sync_lookup(ctx, batch.progress, two_hop_query)
        ctx.debug_dump_json(f"batch_response_{batch.key}", response)

        summary = TF_Batch_Summary(
            batch_index = batch.index,
            tf_ids = batch.tf_ids,
            tf_count = len(batch.tf_ids),
            response = Message_Statistics.get_from(response)
        )

        return response, summary

    # Send template groups one at a time to refrain from overwhelming Retriever
    # Template groups still processes batches asynchronously to work around response times from Retriever

    groups = dict[Direction_Template, list[TF_Batch]]()
    for batch in ctx.inferred_batches:
        groups.setdefault(batch.template, []).append(batch)

    filtered_responses = list[Response]()
    for template, batches in groups.items():
        # Type safety is pretty busted in this section...
        template_summary = Template_Summary(template)
        tasks = [process_batch(batch) for batch in batches]

        results: list[tuple[Response, TF_Batch_Summary]] = await asyncio.gather(*tasks)
        for response, summary in results:
            filtered_responses.append(response)
            template_summary.batches.append(summary)

        template_summary.batches.sort(key = lambda x: x.batch_index) # Put back in original order
        # TODO: debug_summary.templates.append(template_summary)

    qgraph = build_two_hop_query(
        ctx,
        ctx.tf_list,
        templates[0][0],
        templates[0][1],
    ).message.query_graph
    assert qgraph

    return merge_responses(ctx, filtered_responses, qgraph)


async def _run_relaxed_lookup(ctx: Run_Context) -> Response:
    # TODO: Move this logic to context
    direction = Direction(trapi.get_qualifier_value(ctx.query_edge, "biolink:object_direction_qualifier") or "")
    query01, query02 = build_relaxed_two_hop_queries(ctx, direction)
    # TODO: debugging
    response01 = await retriever.run_sync_lookup(ctx, Progress_Tracker.make_noop_tracker(), query01)
    response02 = await retriever.run_sync_lookup(ctx, Progress_Tracker.make_noop_tracker(), query02)
    return merge_responses(ctx, [response01, response02], ctx.query_graph)


async def run_inferred_lookup(ctx: Run_Context) -> Response:
    """Run inferred (a.k.a. creative) xCRG lookup."""
    ctx.debug_dump_json("original_inferred_query", ctx.query, level = Debug_Level.BASIC)

    one_hop_query = build_one_hop_query(ctx)
    ctx.debug_dump_json("direct_lookup_query", one_hop_query)

    progress = ctx.get_progress_tracker(Progress_Key.LOOKUP_QUERY)
    response = await retriever.run_sync_lookup(ctx, progress, one_hop_query)
    ctx.debug_dump_json("direct_filtered_response", response)

    # If we did not get enough results from direct query, run batched two-hop queries
    # if len(response.message.results_list) < 10:
    batched_response = await _run_batched_tf_mediated_lookup(ctx)
    response = merge_responses(ctx, [response, batched_response], ctx.query_graph)

    # If we still do not have enough results, run relaxed queries
    if len(response.message.results_list) == 0: # < 20
        relaxed_response = await _run_relaxed_lookup(ctx)
        response = merge_responses(ctx, [response, relaxed_response], ctx.query_graph)

    ctx.debug_dump_json("merged_response", response)
    final_response = build_trapi_clean_response(ctx, response)
    # TODO: debug_summary.merged_response = Message_Statistics.get_from(final_response)
    # TODO: ctx.debug_dump_json("inferred_debug_summary", debug_summary)
    ctx.debug_dump_json("final_response", final_response, level = Debug_Level.BASIC)

    return final_response


@overload
async def async_run_query(
    query: str,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> str:
    ...


@overload
async def async_run_query(
    query: dict,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> dict:
    ...


@overload
async def async_run_query(
    query: Query,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> Response:
    ...


async def async_run_query(
    query: Query | dict | str,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> Response | dict | str:
    """Run xCRG query asynchronously and return a complete TRAPI response."""
    with tracer.start_as_current_span("xcrg.run_query") as span:
        query_id = query_id or uuid.uuid4().hex[:8]
        span.set_attribute("query_id", query_id)

        _query: Query
        match query:
            case Query(): _query = query
            case dict():  _query = Query.from_dict(query)
            case str():   _query = Query.from_json(query)

        # TODO: Query.timeout will become available in TRAPI 2.0
        # query.timeout = query.timeout or config.timeout
        _query.submitter = _query.submitter or config.resource_id

        validate_query(_query)

        ctx = Run_Context.new(
            query_id = query_id,
            query = _query,
            config = config,
            reporter = reporter or Stub_Reporter()
        )

        response: Response
        if ctx.query_edge.knowledge_type == "inferred":
            response = await run_inferred_lookup(ctx)
        else:
            response = await run_direct_lookup(ctx)

        match query:
            case Query(): return response
            case dict():  return response.to_dict()
            case str():   return response.to_json(as_str = True)


@overload
def run_query(
    query: str,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> str:
    ...


@overload
def run_query(
    query: dict,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> dict:
    ...


@overload
def run_query(
    query: Query,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> Response:
    ...


def run_query(
    query: Query | dict | str,
    config: Config,
    reporter: Reporter | None = DEFAULT_REPORTER,
    query_id: str | None = None,
) -> Response | dict | str:
    """Run xCRG query and return a complete TRAPI response."""
    # PyCharm is confused here, but ruff + ty report correctly
    # noinspection bad-argument-type
    return asyncio.run(
        async_run_query(
            query = query,
            config=config,
            reporter=reporter,
            query_id=query_id,
        )
    )
