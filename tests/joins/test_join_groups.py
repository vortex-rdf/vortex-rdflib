"""Past a step over the pair budget: the other patterns that share a variable
with the relation are tried, each by its own step, and where none fits, the
patterns left that variables of their own link are joined with each other
first and then with the relation, whole or, as the last step, streamed. What
does not fit either way is rdflib's. The answers are rdflib's throughout."""

import random
import re

import pytest
from rdflib import Dataset, Graph
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.algebra import traverse
from tests.join_corpus import _PREFIX, EX, _fields, _traced_both_ways
from tests.support import run, run_ordered
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.settings import SETTINGS

#: Ten cities; 30 of the 300 people live in each. 60 people play and 60
#: speak, three of them both.
LIVING = ":hub :has ?c . ?p :livesIn ?c . ?p :plays ?g . ?p :speaks ?l"
#: 40 stops, four a city, and the 300 people with their ages.
STOPS = "?t :stop ?c . ?p :livesIn ?c . ?p :age ?a"


def _triples(people: int = 300) -> list[tuple[str, str, str]]:
    fifth = people // 5
    triples = [("hub", "has", f"c{i}") for i in range(10)]
    triples += [(f"t{i}", "stop", f"c{i % 10}") for i in range(40)]
    triples += [(f"p{i}", "livesIn", f"c{i % 10}") for i in range(people)]
    triples += [(f"p{i}", "age", f"a{i % 50}") for i in range(people)]
    triples += [(f"p{i}", "plays", f"g{i % 7}") for i in range(fifth)]
    triples += [(f"p{i}", "speaks", f"l{i % 3}") for i in range(fifth - 3, 2 * fifth - 3)]
    triples += [(f"e{i}", "near", f"c{i % 10}") for i in range(people)]
    triples += [(f"c{i}", "twin", f"d{i}") for i in (*range(3), *range(10, 127))]
    triples += [(f"x{i}", "apart", f"y{i}") for i in range(300)]
    triples += [(f"y{i}", "rare", f"z{i}") for i in range(297, 357)]
    return triples


@pytest.fixture(scope="module")
def triples_vortex(tmp_path_factory):
    lines = [f"<{EX}{s}> <{EX}{p}> <{EX}{o}> ." for s, p, o in _triples()]
    return _serialized(tmp_path_factory, "groups.nt", lines)


@pytest.fixture(scope="module")
def quads_vortex(tmp_path_factory):
    """Every triple in the graph `g1`, and all but those of the people from
    the hundredth on in `g2` too."""
    lines = []
    for s, p, o in _triples():
        lines.append(f"<{EX}{s}> <{EX}{p}> <{EX}{o}> <{EX}g1> .")
        if s[0] != "p" or int(s[1:]) < 100:
            lines.append(f"<{EX}{s}> <{EX}{p}> <{EX}{o}> <{EX}g2> .")
    return _serialized(tmp_path_factory, "groups.nq", lines, format="nquads")


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    """The same data with 60 people, as a graph."""
    lines = [f"<{EX}{s}> <{EX}{p}> <{EX}{o}> ." for s, p, o in _triples(people=60)]
    return Graph(store=VortexRdflibStore(str(_serialized(tmp_path_factory, "small.nt", lines))))


def _serialized(tmp_path_factory, name: str, lines, **options):
    d = tmp_path_factory.mktemp("join-groups")
    (d / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = d / "groups.vortex"
    serialize_rdf(str(d / name), str(out), layout="dictionary", **options)
    return out


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(triples_vortex, request):
    return Graph(store=VortexRdflibStore(str(triples_vortex), in_memory=request.param))


class _Joined:
    """What a traced query's basic graph pattern did, its patterns named by
    their predicates: a trace counts them in the order rdflib hands them over,
    which is not the query's."""

    def __init__(self, sparql: str, events: list[dict]):
        names: list[str] = []

        def visit(node):
            if not names and getattr(node, "name", None) == "BGP":
                names.extend(str(predicate).removeprefix(EX) for _, predicate, _ in node.triples)

        traverse(prepareQuery(sparql).algebra, visitPost=visit)
        self.events = events
        #: Each step over the budget: its pattern and its pairs.
        self.over = [
            (names[over["original_pattern_index"]], over["pair_count"])
            for over in _fields(events, "bgp_over_budget")
        ]
        #: Each step made: its event's fields, every pattern named, those of a
        #: group in the order they joined each other.
        self.steps = []
        for step in _fields(events, "bgp_join_step_complete"):
            step["pattern"] = names[step["original_pattern_index"]]
            for field in ("group_pattern_indices", "reordered_around"):
                if step[field] is not None:
                    step[field] = [names[index] for index in step[field]]
            self.steps.append(step)
        #: Per plan, the patterns left to rdflib.
        self.rest = [
            [names[index] for index in plan["rest_pattern_indices"] or ()]
            for plan in _fields(events, "bgp_plan_complete")
        ]
        self.order = [
            [names[index] for index in plan["execution_order"]]
            for plan in _fields(events, "bgp_plan_complete")
        ]

    def fields(self, *names) -> list[tuple]:
        """These fields of each step made."""
        return [tuple(step[name] for name in names) for step in self.steps]


def _joined(graph, monkeypatch, capsys, sparql, budget, runner=run):
    """The answer to ``sparql`` under ``budget``, which has to be rdflib's,
    and what its basic graph pattern did."""
    monkeypatch.setattr(SETTINGS, "pair_budget", budget)
    sparql = _PREFIX + sparql
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql, runner
    )
    assert with_pushdown == without_pushdown
    return with_pushdown, _Joined(sparql, events)


@pytest.mark.parametrize(
    ("fanout", "pairs", "strategy", "estimate"),
    [(100, 300, "hash_columns", 120), (10, None, "probe", 101)],
    ids=["counted", "capped"],
)
def test_a_pattern_left_uncounted_is_tried(
    graph, monkeypatch, capsys, fanout, pairs, strategy, estimate
):
    """Next to the ten cities of the hub neither other pattern is counted
    when planned. `livesIn` makes 300 pairs, over a budget of 200; `twin` is
    tried next, its step counting it, whole or up to its cap, and joins three
    of its 120 rows. `livesIn` then has 90 left to make."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    sparql = "SELECT * WHERE { :hub :has ?c . ?b :livesIn ?c . ?c :twin ?d }"
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 200)
    assert len(rows) == 90
    assert bgp.over == [("livesIn", pairs)]
    names = ("pattern", "reordered_around", "strategy", "estimated_rows", "input_rows")
    assert bgp.fields(*names)[0] == ("twin", ["livesIn"], strategy, estimate, 10)
    assert bgp.fields("pattern", "reordered_around", "input_rows")[1:] == [("livesIn", None, 3)]
    assert bgp.rest == [[]]


def test_every_pattern_is_tried_until_one_fits(graph, monkeypatch, capsys):
    """Two patterns over the budget are put back, the third fits, and both
    join after it."""
    sparql = (
        "SELECT ?c ?d (COUNT(*) AS ?n) "
        "WHERE { :hub :has ?c . ?a :livesIn ?c . ?b :near ?c . ?c :twin ?d } GROUP BY ?c ?d"
    )
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 200)
    assert len(rows) == 3
    assert bgp.over[:2] == [("livesIn", 300), ("near", 300)]
    assert bgp.fields("pattern", "reordered_around", "output_rows")[:2] == [
        ("twin", ["livesIn", "near"], 3),
        ("livesIn", None, 90),
    ]
    assert bgp.rest == [[]]


def test_patterns_left_join_each_other_before_the_relation(graph, monkeypatch, capsys):
    """`livesIn` is over the budget, and no other pattern shares a variable
    with the ten cities. Joined with each other first, the three patterns
    over `?p` come down to the three people who both play and speak, and
    those join the cities as one step."""
    rows, bgp = _joined(graph, monkeypatch, capsys, f"SELECT * WHERE {{ {LIVING} }}", 200)
    assert len(rows) == 3
    assert bgp.over == [("livesIn", 300)]
    assert (bgp.order, bgp.rest) == ([["has", "plays", "speaks", "livesIn"]], [[]])
    steps = bgp.fields(
        "pattern",
        "group_pattern_indices",
        "strategy",
        "cardinality_source",
        "input_rows",
        "output_rows",
    )
    assert steps == [
        ("speaks", None, "hash_columns", "matched", 60, 3),
        ("livesIn", None, "hash_columns", "matched", 3, 3),
        ("livesIn", ["plays", "speaks", "livesIn"], "hash_columns", "joined", 10, 3),
    ]


def test_a_group_counts_its_patterns_whole(graph, monkeypatch, capsys):
    """At a fan-out of 10 the ten cities count `livesIn` up to 101 rows, no
    more than it takes to join it a city at a time. Against the 60 rows each
    of `plays` and `speaks` that says too little, so the group's own plan
    counts its 300."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", 10)
    rows, bgp = _joined(graph, monkeypatch, capsys, f"SELECT * WHERE {{ {LIVING} }}", 200)
    assert len(rows) == 3
    [over] = _fields(bgp.events, "bgp_over_budget")
    assert over["estimated_rows"] == 101
    names = ("pattern", "strategy", "input_rows", "estimated_rows", "estimate_limit")
    assert bgp.fields(*names)[1] == ("livesIn", "probe", 3, 300, None)


def test_a_group_joins_around_a_pattern_over_the_budget(graph, monkeypatch, capsys):
    """Two patterns are over the budget. `near` stands alone: no other
    pattern could make it smaller. `livesIn` has two to join first, and once
    those three have joined the relation, so does `near`."""
    sparql = f"SELECT * WHERE {{ {LIVING} . ?e :near ?c }}"
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 200)
    assert len(rows) == 90
    assert sorted(bgp.over) == [("livesIn", 300), ("near", 300)]
    names = ("pattern", "group_pattern_indices", "reordered_around", "input_rows")
    assert bgp.fields(*names)[2:] == [
        ("livesIn", ["plays", "speaks", "livesIn"], ["near"], 10),
        ("near", None, None, 3),
    ]
    assert bgp.rest == [[]]


#: What reads the rows of a streamed group: everything above a BGP.
CONSUMERS = {
    "rows": (f"SELECT * WHERE {{ {STOPS} }}", 1200),
    "count": (f"SELECT (COUNT(*) AS ?n) WHERE {{ {STOPS} }}", 1),
    "groups": (f"SELECT ?c (COUNT(DISTINCT ?a) AS ?n) WHERE {{ {STOPS} }} GROUP BY ?c", 10),
    "distinct": (f"SELECT DISTINCT ?c ?a WHERE {{ {STOPS} }}", 50),
    "filter": (f"SELECT * WHERE {{ {STOPS} FILTER(!STRENDS(STR(?a), '7')) }}", 1080),
    "filter-across": (f"SELECT * WHERE {{ {STOPS} FILTER(STR(?t) != STR(?p)) }}", 1200),
    "optional": (f"SELECT * WHERE {{ {STOPS} OPTIONAL {{ ?p :plays ?g }} }}", 1200),
}


@pytest.mark.parametrize("name", CONSUMERS)
def test_the_last_group_streams(graph, monkeypatch, capsys, name):
    """40 stops and 300 people make 1,200 pairs on their city. Over a budget
    of 500 the people are joined with their ages first, 300 rows, and as
    nothing else is left to join, the pairs are gathered as they are read."""
    monkeypatch.setattr(SETTINGS, "piece_rows", 64)
    sparql, count = CONSUMERS[name]
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 500)
    assert len(rows) == count
    step = bgp.fields("group_pattern_indices", "strategy", "feed", "input_rows")[-1]
    assert step == (["livesIn", "age"], "stream", "slices", 40)
    assert bgp.rest == [[]]


def test_a_streamed_group_stops_with_the_window(graph, monkeypatch, capsys):
    """A LIMIT reads one piece: 64 of the 300 people, at four stops each."""
    monkeypatch.setattr(SETTINGS, "pair_budget", 500)
    monkeypatch.setattr(SETTINGS, "piece_rows", 64)
    sparql = _PREFIX + f"SELECT * WHERE {{ {STOPS} }} LIMIT 5"
    (with_pushdown, _), events = _traced_both_ways(graph, monkeypatch, capsys, sparql)
    assert len(with_pushdown) == 5
    [stream] = _fields(events, "bgp_stream_complete")
    assert (stream["pieces"], stream["output_rows"]) == (1, 256)


def test_a_group_over_the_budget_is_left_to_rdflib(graph, monkeypatch, capsys):
    """The people and their ages make 300 pairs: a budget of 299 takes
    neither them nor what follows."""
    rows, bgp = _joined(graph, monkeypatch, capsys, f"SELECT * WHERE {{ {STOPS} }}", 299)
    assert len(rows) == 1200
    assert bgp.over == [("livesIn", 1200), ("age", 300)]
    assert (bgp.steps, bgp.rest) == ([], [["livesIn", "age"]])


def test_a_group_that_is_not_the_last_has_to_fit(small, monkeypatch, capsys):
    """The 40 stops by the 60 people make 240 pairs, and by the 60 events as
    many: neither fits in 100, nor do the people joined with their ages, and
    only a last step streams. Under an ORDER BY the whole goes back to
    rdflib, which offers the BGP alone."""
    sparql = f"SELECT ?t ?p WHERE {{ {STOPS} . ?e :near ?c }} ORDER BY ?t ?p LIMIT 40"
    _, bgp = _joined(small, monkeypatch, capsys, sparql, 100, run_ordered)
    assert set(bgp.over) == {("livesIn", 240), ("near", 240)}
    assert sorted(bgp.rest[-1]) == ["age", "livesIn", "near"]


def test_patterns_that_share_no_variable_join_each_other_first(graph, monkeypatch, capsys):
    """The 40 stops share no variable with the other two patterns: 40 by the
    60 `rare` rows is over a budget of 500, and 40 by the three rows the two
    make together is not."""
    sparql = "SELECT * WHERE { ?t :stop ?c . ?x :apart ?y . ?y :rare ?z }"
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 500)
    assert len(rows) == 120
    assert bgp.over == [("rare", 2400)]
    step = bgp.fields("group_pattern_indices", "strategy", "output_rows")[-1]
    assert step == (["rare", "apart"], "hash_rows", 120)


def test_a_group_empties_the_relation(graph, monkeypatch, capsys):
    """No one who lives in a city is rare: the group is empty, and so is the
    answer."""
    sparql = "SELECT * WHERE { :hub :has ?c . ?p :livesIn ?c . ?p :rare ?z }"
    rows, bgp = _joined(graph, monkeypatch, capsys, sparql, 200)
    assert not rows
    assert bgp.fields("group_pattern_indices", "output_rows")[-1] == (["rare", "livesIn"], 0)
    assert bgp.rest == [[]]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize(
    ("scope", "rows", "group"),
    [("GRAPH ?graph", 6, ["speaks", "plays", "livesIn"]), ("GRAPH :g2", 3, None)],
)
def test_a_group_under_a_graph(quads_vortex, monkeypatch, capsys, scope, rows, group, in_memory):
    """Under `GRAPH ?graph` every pattern binds the graph, so the group joins
    the relation on the city and on the graph. The 100 people of `g2` fit."""
    store = VortexRdflibStore(str(quads_vortex), in_memory=in_memory)
    dataset = Dataset(store=store, default_union=True)
    sparql = f"SELECT * WHERE {{ {scope} {{ {LIVING} }} }}"
    answer, bgp = _joined(dataset, monkeypatch, capsys, sparql, 200)
    assert len(answer) == rows
    assert bgp.steps[-1]["group_pattern_indices"] == group


#: What else there is to ask of a city, and of a person who lives in it.
CITY = (":hub :has ?c", "?t :stop ?c", "?e :near ?c", "?c :twin ?d")
PERSON = ("?p :plays ?g", "?p :speaks ?l", "?p :age ?a")


def _random_block(rng: random.Random) -> str:
    """One or two patterns over `?c`, up to three over `?p` and the one that
    links the two, in any order, every other time under a FILTER over two of
    their variables."""
    patterns = [*rng.sample(CITY, rng.randint(1, 2)), *rng.sample(PERSON, rng.randint(0, 3))]
    patterns.insert(rng.randint(0, len(patterns)), "?p :livesIn ?c")
    block = " . ".join(patterns)
    if rng.random() < 0.5:
        a, b = rng.sample(sorted(set(re.findall(r"[?]\w+", block))), 2)
        block += f" FILTER(STR({a}) {rng.choice('<>')} STR({b}))"
    return block


def test_any_block_at_any_budget_answers_as_rdflib(small, monkeypatch, capsys):
    """Whichever patterns join first, join each other, stream or stay
    rdflib's, the answer is the same, and the blocks reach each of these."""
    monkeypatch.setattr(SETTINGS, "piece_rows", 3)
    rng = random.Random(3)
    steps: list[dict] = []
    left: list[str] = []
    for budget in (0, 15, 40, 60) * 30:
        sparql = f"SELECT * WHERE {{ {_random_block(rng)} }}"
        _, bgp = _joined(small, monkeypatch, capsys, sparql, budget)
        steps += bgp.steps
        left += [name for names in bgp.rest for name in names]
    assert left
    assert any(step["reordered_around"] for step in steps)
    reached = {(step["strategy"], step["group_pattern_indices"] is not None) for step in steps}
    assert reached >= {("hash_columns", True), ("stream", True), ("stream", False)}
