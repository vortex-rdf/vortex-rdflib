"""The pattern a join step takes: the smallest that shares a variable with the
relation, or ahead of it one whose variables the relation all binds. Joined,
that one adds no variable and no row, it only drops rows, so it goes first
once reading it costs no more than the step it goes ahead of."""

import pytest
from rdflib import Graph, Variable
from tests.join_corpus import _PREFIX, EX, _fields, _traced_both_ways
from vortex_rdf import serialize_rdf

import vortex_rdflib.pushdown as pd
from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.pushdown import matching
from vortex_rdflib.pushdown.matching import Pattern
from vortex_rdflib.settings import SETTINGS

X, Y, Z = (Variable(name) for name in "xyz")


def _statements() -> str:
    triples = [("town", "in", "c0"), ("hub", "to", "a0"), ("hub", "to", "a1")]
    for i in range(20):
        triples += [(f"offer{i}", "shipsTo", f"c{i % 2}"), (f"offer{i}", "includes", f"item{i}")]
    for i in range(40):
        triples += [(f"person{i}", "from", f"c{i % 10}"), (f"person{i}", "likes", f"item{i % 20}")]
    triples += [(f"order{i}", "contains", f"item{i % 20}") for i in range(300)]
    triples += [(f"a{i}", "near", f"z{i}") for i in range(5)]
    triples += [(f"a{i}", "rel", f"z{i}") for i in range(300)]
    triples += [(f"z{i}", "many", f"b{i}-{j}") for i in range(4) for j in range(5)]
    triples += [(f"s{i}", "holds", f"k{i}") for i in range(20)]
    triples += [(f"k{i}", "loop", f"k{i}") for i in range(10)]
    triples += [(f"k{i}", "loop", f"l{i}-{j}") for i in range(10) for j in range(10)]
    return "".join(f"<{EX}{s}> <{EX}{p}> <{EX}{o}> .\n" for s, p, o in triples)


@pytest.fixture(scope="module")
def order_vortex(tmp_path_factory):
    d = tmp_path_factory.mktemp("join-order")
    nt = d / "order.nt"
    nt.write_text(_statements(), encoding="utf-8")
    out = d / "order.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary", indexes=["secondary-by-copy"])
    return out


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(order_vortex, request):
    return Graph(store=VortexRdflibStore(str(order_vortex), in_memory=request.param))


def test_a_pattern_that_only_drops_rows_goes_before_one_that_makes_some(graph, monkeypatch, capsys):
    """Next to the one-row `town`, `?x :from ?c` is left uncounted when
    planned, so it ranks behind the 300 rows of `?order :contains ?item`.
    Once `likes` has joined, the relation binds both its variables: it keeps
    four of the 20 rows, and `contains` makes its 15 rows an item of those
    four alone."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", 5)
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph,
        monkeypatch,
        capsys,
        _PREFIX
        + """SELECT * WHERE { :town :in ?c . ?offer :shipsTo ?c . ?x :from ?c .
        ?offer :includes ?item . ?x :likes ?item . ?order :contains ?item }""",
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 60
    [plan] = _fields(events, "bgp_plan_complete")
    assert plan["execution_order"] == [0, 1, 3, 4, 2, 5]
    steps = _fields(events, "bgp_join_step_complete")
    assert [step["output_rows"] for step in steps] == [10, 10, 20, 4, 60]


@pytest.mark.parametrize(
    ("running", "binds", "tests", "first"),
    [
        (100, 200, 300, "tests"),
        (100, 200, 301, "binds"),
        (100, 20_000, 10_100, "tests"),
        (2, 10_000, 1_000_000, "tests"),
        (2, 190, 1_000_000, "binds"),
    ],
    ids=["as-much", "more", "both-probed", "both-probed-small", "probed-for-less"],
)
def test_what_a_pattern_that_only_drops_rows_may_cost(running, binds, tests, first):
    """The step it goes ahead of reads its own pattern, at most 100 rows of
    it for each of the relation's, and carries those on. Read whole, or
    probed once a row at the cost of 100 rows read, it goes first up to that
    cost."""
    rel = pd.relation.Relation((X, Y), None, [(1, 1)] * running, running)
    patterns = {
        "binds": Pattern((None, "p", None, None), {X: [0], Z: [2]}, estimate=binds),
        "tests": Pattern((None, "q", None, None), {X: [0], Y: [2]}, estimate=tests),
    }
    linked = [patterns["binds"], patterns["tests"]]
    plan = pd.planner._Plan(None, pd.tracing._BgpStats())
    chosen = pd.planner._next_pattern(plan, rel, linked)
    assert chosen is patterns[first]


def test_a_count_that_stopped_short_is_made_again(graph, monkeypatch, capsys):
    """At a fan-out of 15, two rows weigh `?a :rel ?z` by the 31 rows its
    count stops at, more than the 20 of `?z :many ?b`, which goes first and
    makes ten rows. Against those, 31 says nothing: the pattern is counted
    again, up to 151 of its 300 rows, and probed, not read whole."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", 15)
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph,
        monkeypatch,
        capsys,
        _PREFIX + "SELECT * WHERE { :hub :to ?a . ?a :near ?z . ?a :rel ?z . ?z :many ?b }",
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 10
    [plan] = _fields(events, "bgp_plan_complete")
    assert plan["execution_order"] == [0, 1, 3, 2]
    step = _fields(events, "bgp_join_step_complete")[-1]
    names = ("strategy", "input_rows", "estimated_rows", "estimate_limit")
    assert [step[name] for name in names] == ["probe", 10, 151, 151]


@pytest.mark.parametrize(("rows_per_row", "seed"), [(8, 0), (1, 1)], ids=["compared", "zipped"])
def test_a_pattern_that_repeats_a_variable_ranks_by_what_it_costs(
    graph, monkeypatch, capsys, rows_per_row, seed
):
    """`?k :loop ?k` counts 110 rows and `?s :holds ?k` 20. Where a row that
    is only compared costs an eighth of one that is joined, the 110 cost less
    than 20 and seed the plan."""
    monkeypatch.setattr(matching, "REPEATED_ROWS_PER_ROW", rows_per_row)
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, _PREFIX + "SELECT * WHERE { ?k :loop ?k . ?s :holds ?k }"
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 10
    [plan] = _fields(events, "bgp_plan_complete")
    assert plan["seed_pattern_index"] == seed
