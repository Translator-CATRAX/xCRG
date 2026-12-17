from pathlib import Path

import pytest
from translator_tom import (
    KnowledgeGraph,
    Message,
    Node,
    NodeBinding,
    QEdge,
    QEdgeConstraints,
    QNode,
    Query,
    QueryGraph,
)

from tests.utilities import make_ngd_db_file
from xcrg import ngd, ranking
from xcrg.config import Config
from xcrg.context import Run_Context
from xcrg.ngd import get_ngd_neighbors, get_ngd_score
from xcrg.reporting import Stub_Reporter
from xcrg.utilities import XCRG_Result


@pytest.fixture(autouse = True)
def empty_cache():
    ngd._NGD_NEIGHBOR_CACHE.clear()


@pytest.fixture
def rows_read(monkeypatch) -> list[str]:
    """The CURIEs whose NGD rows are asked for, in order."""
    read = list[str]()
    original = ngd.get_ngd_neighbors

    def get_neighbors(ngd_db_file, reporter, curie):
        read.append(curie)
        return original(ngd_db_file, reporter, curie)

    monkeypatch.setattr(ngd, "get_ngd_neighbors", get_neighbors)
    return read


def make_context(ngd_db_file: Path, chem_ids: list[str] | None = None, gene_ids: list[str] | None = None) -> Run_Context:
    query = Query(
        message = Message(
            query_graph = QueryGraph(
                nodes = {
                    "chem": QNode(ids = chem_ids, categories = ["biolink:ChemicalEntity"]),
                    "gene": QNode(ids = gene_ids, categories = ["biolink:Gene"])
                },
                edges = {
                    "e0": QEdge(
                        subject = "chem",
                        predicates = ["biolink:affects"],
                        object = "gene",
                        knowledge_type = "inferred",
                        constraints = QEdgeConstraints(
                            qualifiers = [{
                                "biolink:object_aspect_qualifier": "activity_or_abundance",
                                "biolink:object_direction_qualifier": "increased"
                            }]
                        )
                    )
                }
            )
        )
    )
    return Run_Context.new(
        query_id = "foo",
        query = query,
        config = Config(retriever_url = "https://example.org/query", curie_ngd_db_file = ngd_db_file),
        reporter = Stub_Reporter()
    )


def test_ngd(tmp_path: Path):
    ngd_db_file = make_ngd_db_file(tmp_path, [
        ("FOO:123", [["BAR:123", 0.123, [123, 456]], ["BAZ:123", 0.246, [789]]], 123),
        ("FOO:234", [["BAR:234", 0.234, [321, 654]], ["BAZ:234", 0.468, [987]]], 234)
    ])
    assert get_ngd_neighbors(ngd_db_file, Stub_Reporter(), "FOO:123") == {
        "BAR:123": 0.123,
        "BAZ:123": 0.246
    }
    assert get_ngd_neighbors(ngd_db_file, Stub_Reporter(), "FOO:234") == {
        "BAR:234": 0.234,
        "BAZ:234": 0.468
    }


def test_ngd_score_reads_one_row_when_it_has_entries(tmp_path: Path, rows_read):
    ctx = make_context(make_ngd_db_file(tmp_path, [
        ("GENE:1", [["CHEM:1", 0.1, []], ["CHEM:2", 0.2, []]], 9),
        ("CHEM:1", [["GENE:1", 0.1, []]], 5),
        ("CHEM:2", [["GENE:1", 0.2, []]], 5),
        ("CHEM:3", [["GENE:2", 0.3, []]], 5)
    ]))

    assert get_ngd_score(ctx, "GENE:1", "CHEM:1") == 0.1
    assert get_ngd_score(ctx, "GENE:1", "CHEM:2") == 0.2
    # No score for the pair: the row has entries, so the other is not read
    assert get_ngd_score(ctx, "GENE:1", "CHEM:3") is None
    assert rows_read == ["GENE:1", "GENE:1", "GENE:1"]


@pytest.mark.parametrize("gene_row", [[], None])
def test_ngd_score_reads_other_row_when_first_is_empty_or_missing(tmp_path: Path, rows_read, gene_row):
    rows: list = [
        ("CHEM:1", [["GENE:1", 0.1, []]], 5),
        ("CHEM:2", [], 1)
    ]
    if gene_row is not None:
        rows.append(("GENE:1", gene_row, 1))
    ctx = make_context(make_ngd_db_file(tmp_path, rows))

    assert get_ngd_score(ctx, "GENE:1", "CHEM:1") == 0.1
    assert get_ngd_score(ctx, "GENE:1", "CHEM:2") is None
    assert get_ngd_score(ctx, "GENE:1", "CHEM:9") is None
    assert rows_read == ["GENE:1", "CHEM:1", "GENE:1", "CHEM:2", "GENE:1", "CHEM:9"]


def test_ngd_score_of_missing_or_repeated_node_is_none(tmp_path: Path, rows_read):
    ctx = make_context(make_ngd_db_file(tmp_path, [("GENE:1", [["CHEM:1", 0.1, []]], 9)]))

    assert get_ngd_score(ctx, None, "CHEM:1") is None
    assert get_ngd_score(ctx, "GENE:1", None) is None
    assert get_ngd_score(ctx, "GENE:1", "GENE:1") is None
    assert rows_read == []


@pytest.mark.parametrize("pinned", ["chem", "gene"])
def test_ranking_reads_the_pinned_nodes_row(tmp_path: Path, monkeypatch, rows_read, pinned):
    """Whichever end of the query is pinned, its row serves every result."""
    pinned_id = "PINNED:1"
    answer_ids = [f"ANSWER:{i}" for i in range(5)]
    ctx = make_context(
        make_ngd_db_file(tmp_path, [
            (pinned_id, [[answer_id, (i + 1) / 10, []] for i, answer_id in enumerate(answer_ids)], 9),
            *[(answer_id, [[pinned_id, (i + 1) / 10, []]], 5) for i, answer_id in enumerate(answer_ids)]
        ]),
        chem_ids = [pinned_id] if pinned == "chem" else None,
        gene_ids = [pinned_id] if pinned == "gene" else None
    )
    # ranking imported the function by name
    monkeypatch.setattr(ranking, "get_ngd_score", get_ngd_score)
    answer_qid = "gene" if pinned == "chem" else "chem"
    assert ctx.get_answer_qid() == answer_qid
    message = Message(
        query_graph = ctx.query_graph,
        knowledge_graph = KnowledgeGraph(
            nodes = {curie: Node(categories = ["biolink:NamedThing"], attributes = []) for curie in answer_ids},
            edges = {}
        )
    )

    for i, answer_id in enumerate(answer_ids):
        result = XCRG_Result(node_bindings = {
            pinned: NodeBinding(ids = [pinned_id]),
            answer_qid: NodeBinding(ids = [answer_id])
        })
        summary = ranking.create_result_summary(ctx, message, result, answer_qid, False)
        assert summary.result.ngd_score == (i + 1) / 10

    assert rows_read == [pinned_id] * len(answer_ids)
