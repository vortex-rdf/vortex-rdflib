"""FILTER conditions the order of vortex-rdf's codes decides: a comparison
with a number, a date or a dateTime, a test of the language, the datatype or
an IRI's prefix. Codes rank the literals by type and then by value, so the
codes that pass are a few ranges, which narrow the native match of every
pattern that binds the variable (``filters.native.native_restriction``): the
rows that fail never reach Python, and a LIMIT, a COUNT(*) or an ASK stops or
counts the match itself."""

import pytest
from rdflib import Dataset, Graph, Literal, URIRef
from tests.support import (
    both_ways,
    captured_trace,
    file_codes,
    filter_spy,
    kept_codes,
    native_call_events,
    native_spy,
    run,
    store_file,
    typed,
)
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
N = 200
RESIDENCY = pytest.mark.parametrize("in_memory", [True, False], ids=["mem", "file"])
INDEXES = pytest.mark.parametrize(
    "indexes",
    [(), ("secondary-by-copy",), ("secondary-by-reference",)],
    ids=["none", "by-copy", "by-reference"],
)


def _price(i: int) -> int:
    return (i * 37) % 1000


def _day(i: int) -> str:
    return f"2008-{1 + i % 12:02}-{1 + i % 28:02}"


def _offers(indexes=(), odd=()) -> list[str]:
    """`N` offers, each with a price, the day it starts, the moment it ends,
    a label in English or in French and one of seven vendors; with ``odd``,
    further offers of those prices or days."""
    lines = []
    for i in range(N):
        offer = f"<{EX}offer{i:03}>"
        lines += [
            f"{offer} <{EX}price> {typed(str(_price(i)), 'integer')} .\n",
            f"{offer} <{EX}from> {typed(_day(i), 'date')} .\n",
            f"{offer} <{EX}until> {typed(_day(i) + 'T12:00:00', 'dateTime')} .\n",
            f'{offer} <{EX}label> "offer {i}"@{"en" if i % 3 else "fr"} .\n',
            f"{offer} <{EX}vendor> <{EX}vendor{i % 7}> .\n",
        ]
    return lines + [f"<{EX}odd{j}> <{EX}{p}> {o} .\n" for j, (p, o) in enumerate(odd)]


def _graph(tmp_path, indexes=(), in_memory=True, odd=()) -> Graph:
    path = store_file(tmp_path, _offers(odd=odd), indexes=list(indexes))
    store = VortexRdflibStore(path, in_memory=in_memory)
    store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    register_sparql_pushdown()
    return Graph(store=store)


#: id -> (the pattern, the condition, the offers it holds for, the position
#: of its variable, the predicates of its one filter_ranges_all call).
CONDITIONS = {
    "number": (f"?s <{EX}price> ?v", "?v < 300", lambda i: _price(i) < 300, 2, ["num_lt"]),
    "window": (
        f"?s <{EX}price> ?v",
        "?v >= 100 && 300.5 > ?v",
        lambda i: 100 <= _price(i) < 300.5,
        2,
        ["num_ge", "num_lt"],
    ),
    "one number": (f"?s <{EX}price> ?v", "?v = 37.0", lambda i: _price(i) == 37, 2, ["num_eq"]),
    "days": (
        f"?s <{EX}from> ?v",
        '?v >= "2008-04-15"^^xsd:date && ?v < "2008-06-02"^^xsd:date',
        lambda i: "2008-04-15" <= _day(i) < "2008-06-02",
        2,
        ["date_ge", "date_lt"],
    ),
    "moment": (
        f"?s <{EX}until> ?v",
        '?v > "2008-10-05T12:00:00"^^xsd:dateTime',
        lambda i: _day(i) > "2008-10-05",
        2,
        ["datetime_gt"],
    ),
    "language": (f"?s <{EX}label> ?v", 'lang(?v) = "fr"', lambda i: not i % 3, 2, ["lang"]),
    "language range": (
        f"?s <{EX}label> ?v",
        'langMatches(lang(?v), "EN")',
        lambda i: i % 3,
        2,
        ["lang_matches"],
    ),
    "datatype": (
        "?s ?p ?v",
        "datatype(?v) = xsd:date",
        lambda i: True,
        2,
        ["datatype"],
    ),
    "prefix": (
        f"?v <{EX}price> ?o",
        f'strstarts(str(?v), "{EX}offer01")',
        lambda i: 10 <= i < 20,
        0,
        ["str_prefix"],
    ),
}
EVERY_CONDITION = pytest.mark.parametrize("name", list(CONDITIONS))
PREFIX = "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "


@INDEXES
@RESIDENCY
@EVERY_CONDITION
def test_only_the_rows_that_pass_leave_the_match(
    tmp_path, monkeypatch, capsys, name, in_memory, indexes
):
    """One match, narrowed by the ranges of the codes that pass: it returns
    the answer's rows and no others, and no code of it is evaluated."""
    pattern, condition, passes, position, kinds = CONDITIONS[name]
    graph = _graph(tmp_path, indexes, in_memory)
    query = f"{PREFIX}SELECT * WHERE {{ {pattern} FILTER({condition}) }}"
    spy = filter_spy(graph)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, query)
    events = captured_trace(capsys)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    assert len(rows) == sum(1 for i in range(N) if passes(i)) > 0
    [match] = native_call_events(events, "match_codes")
    assert match["returned_rows"] == len(rows)
    [pushed] = [e for e in events if e["event"] == "bgp_native_restriction"]
    assert pushed["variable"] == "v"
    assert (pushed["pushed_predicate_count"], pushed["residual_predicate_count"]) == (len(kinds), 0)
    assert match["keep"] == pushed["keep"]
    [(at, keep)] = match["keep"].items()
    assert at == str(position) and set(keep) <= {"range", "ranges"}
    assert [[kind for kind, _, _ in call] for call in spy.ranged] == [kinds]
    assert spy.calls == [] and spy.batches == []
    assert not [e for e in events if e["event"] == "bgp_restriction_complete"]
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert rows == with_pushdown == without_pushdown


@INDEXES
def test_a_condition_every_term_there_meets_narrows_nothing(tmp_path, monkeypatch, capsys, indexes):
    """No subject of the store is a blank node, and no predicate anywhere:
    the condition is settled before a row is read, without a keep."""
    graph = _graph(tmp_path, indexes)
    query = "SELECT * WHERE { ?s ?p ?v FILTER(isIRI(?s) && !isLiteral(?p)) } LIMIT 7"
    spy = filter_spy(graph)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, query)
    events = captured_trace(capsys)
    assert len(rows) == 7
    [match] = native_call_events(events, "match_codes")
    assert match.get("keep") is None and match["returned_rows"] == 7
    pushed = [e for e in events if e["event"] == "bgp_native_restriction"]
    assert [(e["variable"], e["pushed_predicate_count"], e["keep"]) for e in pushed] == [
        ("s", 1, None),
        ("p", 1, None),
    ]
    assert spy.calls == spy.ranged == []
    assert not [e for e in events if e["event"] == "bgp_restriction_complete"]


@INDEXES
@RESIDENCY
@EVERY_CONDITION
def test_a_limit_a_count_and_an_ask_reach_the_match(tmp_path, name, in_memory, indexes):
    """A LIMIT stops the kept match, COUNT(*) counts it without a row, and an
    ASK stops at its first row: nothing is left to drop in Python."""
    pattern, condition, passes, position, _ = CONDITIONS[name]
    graph = _graph(tmp_path, indexes, in_memory)
    body = f"WHERE {{ {pattern} FILTER({condition}) }}"
    spy = native_spy(graph)
    few = f"{PREFIX}SELECT * {body} LIMIT 3 OFFSET 2"
    limited = run(graph, few)
    [(name_, options)] = spy.calls
    assert (name_, options["limit"], list(options["keep"])) == ("match_codes", 5, [position])
    spy.calls.clear()
    counted = run(graph, f"{PREFIX}SELECT (COUNT(*) AS ?n) {body}")
    asked = run(graph, f"{PREFIX}ASK {body}")
    assert counted == [(Literal(sum(1 for i in range(N) if passes(i))),)] and asked is True
    assert [name for name, _ in spy.calls] == ["count_quads", "count_quads"]
    assert [options.get("limit") for _, options in spy.calls] == [None, 1]
    assert all(list(options["keep"]) == [position] for _, options in spy.calls)
    assert limited == both_ways(graph, few)[1]


def test_a_condition_no_term_meets_makes_no_call(tmp_path):
    """No price and no day of the file passes: the ranges are empty, so
    nothing is counted or matched."""
    graph = _graph(tmp_path)
    spy = native_spy(graph)
    for pattern, condition in [
        (f"?s <{EX}price> ?v", "?v < 0"),
        (f"?s <{EX}from> ?v", '?v > "2009-01-01"^^xsd:date'),
        (f"?s <{EX}label> ?v", 'lang(?v) = "de"'),
        (f"?v <{EX}label> ?o", f'strstarts(str(?v), "{EX}nobody")'),
    ]:
        body = f"WHERE {{ {pattern} FILTER({condition}) }}"
        assert run(graph, f"{PREFIX}SELECT * {body}") == []
        assert run(graph, f"{PREFIX}ASK {body}") is False
        assert run(graph, f"{PREFIX}SELECT (COUNT(*) AS ?n) {body}") == [(Literal(0),)]
    assert spy.calls == []


def _reads(spy) -> list[tuple]:
    """Every native read of a pattern, a plain call's or a batch's probe: its
    predicate's code and its keep."""
    reads = []
    for (name, options), args in zip(spy.calls, spy.args, strict=True):
        if name in ("match_codes", "match_code_chunks"):
            reads.append((args[1], options.get("keep", {})))
        elif name == "match_codes_many":
            probes = [
                p if isinstance(p, dict) else dict(zip("spog", p, strict=True)) for p in args[0]
            ]
            reads += [(probe["p"], probe.get("keep", {})) for probe in probes]
    return reads


@pytest.mark.parametrize("fanout", [0, 100, 10**9], ids=["probe", "default", "hash"])
@INDEXES
def test_a_join_step_narrows_its_match_or_its_probes(tmp_path, monkeypatch, fanout, indexes):
    """A pattern of a join is narrowed whichever way it is read, whole or
    probed per row of the others, and the codes it brings are not evaluated
    again."""
    graph = _graph(tmp_path, indexes)
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    spy, filtered = native_spy(graph), filter_spy(graph)
    query = f"""SELECT ?s ?v ?l WHERE {{
        ?s <{EX}vendor> <{EX}vendor3> . ?s <{EX}price> ?v . ?s <{EX}label> ?l
        FILTER(?v < 300 && lang(?l) = "en") }}"""
    rows = run(graph, query)
    assert len(rows) == sum(1 for i in range(N) if i % 7 == 3 and _price(i) < 300 and i % 3) > 0
    assert filtered.calls == [] and filtered.batches == []
    encode = file_codes(graph.store).term_dict.encode
    price, label = encode(f"<{EX}price>"), encode(f"<{EX}label>")
    narrowed = [(predicate, 2 in keep) for predicate, keep in _reads(spy)]
    assert {(price, True), (label, True)} <= set(narrowed)
    assert not {(price, False), (label, False)} & set(narrowed)
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert rows == with_pushdown == without_pushdown


@RESIDENCY
def test_a_pattern_is_planned_at_the_rows_that_pass(tmp_path, monkeypatch, capsys, in_memory):
    """A ``secondary-by-copy`` run counts a range without reading a row, so
    the planner sees how few rows pass and starts there."""
    graph = _graph(tmp_path, ("secondary-by-copy",), in_memory)
    query = f"""SELECT ?s ?l WHERE {{ ?s <{EX}label> ?l . ?s <{EX}price> ?v FILTER(?v < 100) }}"""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, query)
    events = captured_trace(capsys)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    passing = sum(1 for i in range(N) if _price(i) < 100)
    [seed] = [e for e in events if e["event"] == "bgp_seed_complete"]
    assert (seed["original_pattern_index"], seed["estimated_rows"]) == (1, passing)
    assert len(rows) == seed["matched_rows"] == passing
    assert rows == both_ways(graph, query)[1]


#: Prices vortex-rdf leaves undecided against a whole number: past 64 bits,
#: and a double with no place among the values. One offer's price is text.
ODD_PRICES = [
    ("price", typed("-123456789012345678901234567890", "integer")),
    ("price", typed("123456789012345678901234567890", "integer")),
    ("price", typed("-INF", "double")),
    ("price", '"12"'),
    ("price", f"<{EX}free>"),
]


@RESIDENCY
def test_undecided_codes_stay_in_the_match_and_are_evaluated(tmp_path, in_memory):
    """The ranges hold the codes vortex-rdf leaves undecided too: the match
    brings them with the rows that pass, and no row that fails, and the
    condition is evaluated over the codes it brought."""
    graph = _graph(tmp_path, in_memory=in_memory, odd=ODD_PRICES)
    spy, filtered = native_spy(graph), filter_spy(graph)
    query = f"SELECT ?s ?v WHERE {{ ?s <{EX}price> ?v FILTER(?v < 300) }}"
    rows = run(graph, query)
    passing = sum(1 for i in range(N) if _price(i) < 300)
    assert len(rows) == passing + 2  # the negative integer past 64 bits, and -INF
    [(_, options)] = [call for call in spy.calls if call[0] == "match_codes"]
    dictionary = file_codes(graph.store).term_dict
    kept = set(kept_codes(options["keep"][2]))
    odd = {spelling: dictionary.encode(spelling) for _, spelling in ODD_PRICES}
    assert {odd[typed("-INF", "double")]} <= kept
    assert all(dictionary.encode(typed(str(price), "integer")) not in kept for price in (300, 999))
    assert odd['"12"'] not in kept and odd[f"<{EX}free>"] not in kept
    [(kind, _, _, codes)] = filtered.calls
    assert kind == "num_lt" and set(codes) <= kept
    # Over a limit, a count and an ASK the condition is evaluated as well.
    spy.calls.clear()
    limited = run(graph, query + " LIMIT 4")
    assert len(limited) == 4 and "limit" not in spy.calls[0][1]
    count = f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s <{EX}price> ?v FILTER(?v < 300) }}"
    assert run(graph, count) == [(Literal(len(rows)),)]


#: The offers priced within 100 of offer 0's price, 0: once its pattern has
#: bound ``?ref``, both comparisons test ``?v`` alone.
BAND = f"""SELECT ?s ?v WHERE {{
    <{EX}offer000> <{EX}price> ?ref .
    ?s <{EX}price> ?v
    FILTER(?v < ?ref + 100 && ?v > ?ref - 100) }}"""


@INDEXES
@RESIDENCY
def test_a_band_around_an_anchor_narrows_the_match(
    tmp_path, monkeypatch, capsys, in_memory, indexes
):
    """BSBM Explore Q5's band: the comparisons with the anchor's value are
    keeps on the match of the pattern they test, in one call for the band."""
    graph = _graph(tmp_path, indexes, in_memory)
    spy = filter_spy(graph)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, BAND)
    events = captured_trace(capsys)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    passing = sum(1 for i in range(N) if _price(i) < 100)
    assert len(rows) == passing
    specialized = [e["native_predicate"] for e in events if e["event"] == "bgp_tuple_specialized"]
    assert specialized == ["num_lt", "num_gt"]
    assert [[kind for kind, _, _ in call] for call in spy.ranged] == [["num_lt", "num_gt"]]
    assert spy.calls == [] and spy.batches == []
    [step] = [e for e in events if e["event"] == "bgp_join_step_complete"]
    matched = native_call_events(events, "match_codes")[-1]
    assert matched["returned_rows"] == step["output_rows"] == passing
    assert rows == both_ways(graph, BAND)[1]


@RESIDENCY
def test_a_band_step_is_planned_at_the_rows_that_pass(tmp_path, monkeypatch, capsys, in_memory):
    """The band narrows the step's pattern to fewer rows than the relation's
    probes would pay for: counted again with its keep, where a
    ``secondary-by-copy`` run settles it, the pattern is matched once."""
    graph = _graph(tmp_path, ("secondary-by-copy",), in_memory)
    monkeypatch.setattr(SETTINGS, "probe_fanout", 3)
    query = f"""SELECT ?s ?v WHERE {{
        <{EX}offer000> <{EX}price> ?ref .
        ?s <{EX}vendor> <{EX}vendor0> . ?s <{EX}price> ?v
        FILTER(?v < ?ref + 100) }}"""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, query)
    events = captured_trace(capsys)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    vendor0 = sum(1 for i in range(N) if not i % 7)
    passing = sum(1 for i in range(N) if _price(i) < 100)
    step = [e for e in events if e["event"] == "bgp_join_step_complete"][-1]
    assert vendor0 * 3 < N and vendor0 * 3 > passing
    assert (step["input_rows"], step["estimated_rows"]) == (vendor0, passing)
    assert step["strategy"].startswith("hash")
    assert rows == both_ways(graph, query)[1] and rows


def test_a_band_no_price_meets_reads_the_anchor_alone(tmp_path):
    """The specialized keep admits nothing: the pattern it narrows is not
    read, and the block has no row."""
    graph = _graph(tmp_path)
    anchor = file_codes(graph.store).term_dict.encode(f"<{EX}offer000>")
    spy = native_spy(graph)
    query = f"""SELECT ?s ?v WHERE {{
        <{EX}offer000> <{EX}price> ?ref . ?s <{EX}price> ?v FILTER(?v < ?ref - 1) }}"""
    assert run(graph, query) == []
    read = [args[0] for name, args in zip(spy.names(), spy.args, strict=True) if "match" in name]
    assert read == [anchor]


def test_a_kept_pattern_over_the_budget_is_read_in_chunks(tmp_path, monkeypatch):
    """Nothing is left to evaluate over a whole column, so the last step
    streams its pattern in chunks the ranges narrow."""
    graph = _graph(tmp_path, ("secondary-by-copy",))
    monkeypatch.setattr(SETTINGS, "pair_budget", 20)
    spy, filtered = native_spy(graph), filter_spy(graph)
    query = f"""SELECT ?s ?v ?l WHERE {{
        ?s <{EX}label> ?l . ?s <{EX}price> ?v
        FILTER(?v >= 100 && lang(?l) = "fr") }}"""
    rows = run(graph, query)
    assert len(rows) == sum(1 for i in range(N) if _price(i) >= 100 and not i % 3)
    [(_, options)] = [call for call in spy.calls if call[0] == "match_code_chunks"]
    assert list(options["keep"]) == [2]
    assert filtered.calls == [] and filtered.batches == []
    assert rows == both_ways(graph, query)[1]


@pytest.mark.parametrize(
    "body",
    [
        "?s <{EX}vendor> <{EX}vendor3> OPTIONAL { ?s <{EX}price> ?v FILTER(?v < 300) }",
        "?s <{EX}vendor> <{EX}vendor3> FILTER EXISTS { ?s <{EX}price> ?v FILTER(?v < 300) }",
        "?s <{EX}vendor> <{EX}vendor3> FILTER NOT EXISTS { ?s <{EX}price> ?v FILTER(?v < 300) }",
        "?s <{EX}vendor> <{EX}vendor3> MINUS { ?s <{EX}price> ?v FILTER(?v < 300) }",
        "{ ?s <{EX}vendor> <{EX}vendor3> } { ?s <{EX}price> ?v FILTER(?v < 300) }",
        "{ ?s <{EX}price> ?v FILTER(?v < 300) } UNION { ?s <{EX}price> ?v FILTER(?v >= 900) }",
    ],
    ids=["optional", "exists", "not-exists", "minus", "join", "union"],
)
@INDEXES
def test_a_condition_inside_a_group_narrows_that_groups_match(tmp_path, body, indexes):
    """Wherever its pattern stands, the condition is its keep: no code is
    evaluated, and the answer is rdflib's."""
    graph = _graph(tmp_path, indexes)
    filtered = filter_spy(graph)
    query = "SELECT * WHERE { " + body.replace("{EX}", EX) + " }"
    rows = run(graph, query)
    assert rows and filtered.ranged
    assert filtered.calls == [] and filtered.batches == []
    assert rows == both_ways(graph, query)[1]


VENDOR3 = f"?s <{EX}vendor> <{EX}vendor3>"
#: id -> (a group with an OPTIONAL, the predicates whose every read the
#: OPTIONAL's condition narrows).
OPTIONALS = {
    "one pattern": (f"{VENDOR3} OPTIONAL {{ ?s <{EX}price> ?v FILTER(?v < 300) }}", {"price"}),
    "several patterns": (
        f"""{VENDOR3} OPTIONAL {{ ?s <{EX}price> ?v . ?s <{EX}label> ?l
            FILTER(?v < 300 && lang(?l) = "en") }}""",
        {"price", "label"},
    ),
    "a part of the condition": (
        f"""{VENDOR3} . ?s <{EX}from> ?d OPTIONAL {{ ?s <{EX}price> ?v
            FILTER(?v < 300 && ?v != 111 && ?d > "2008-04-01"^^xsd:date) }}""",
        {"price"},
    ),
    "no offer passes": (f"{VENDOR3} OPTIONAL {{ ?s <{EX}price> ?v FILTER(?v < 0) }}", {"price"}),
    # A variable of the left side: a row that fails it stays, unextended.
    "the left side's variable": (
        f"{VENDOR3} . ?s <{EX}price> ?v OPTIONAL {{ ?s <{EX}label> ?l FILTER(?v < 300) }}",
        set(),
    ),
    "a shared variable": (
        f"""{VENDOR3} . ?s <{EX}price> ?v
            OPTIONAL {{ ?t <{EX}price> ?v . ?t <{EX}label> ?l FILTER(?v < 300) }}""",
        set(),
    ),
    # A row of the side that leaves ?v unbound fails the test, as no inner
    # row does.
    "a variable the side may leave unbound": (
        f"""{VENDOR3} OPTIONAL {{ ?s <{EX}label> ?l OPTIONAL {{ ?s <{EX}price> ?v }}
            FILTER(!bound(?v) || ?v < 300) FILTER(?v < 500) }}""",
        set(),
    ),
}


@pytest.mark.parametrize("fanout", [0, 100, 10**9], ids=["probe", "default", "hash"])
@INDEXES
@pytest.mark.parametrize("name", list(OPTIONALS))
def test_an_optionals_condition_narrows_the_side_it_adds(
    tmp_path, monkeypatch, fanout, indexes, name
):
    """A conjunct over a variable only the OPTIONAL's side binds, in each of
    its rows, fails or holds on that side alone: where the order of the codes
    decides it, it narrows the side's match or its probes. The others test
    the joined rows, and a left row none of whose matches pass stays."""
    body, kept = OPTIONALS[name]
    graph = _graph(tmp_path, indexes)
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    spy = native_spy(graph)
    query = f"{PREFIX}SELECT * WHERE {{ {body} }}"
    rows = run(graph, query)
    assert len(rows) >= sum(1 for i in range(N) if i % 7 == 3)
    encode = file_codes(graph.store).term_dict.encode
    codes = {p: encode(f"<{EX}{p}>") for p in ("price", "label")}
    narrowed = {p: {2 in keep for code, keep in _reads(spy) if code == codes[p]} for p in codes}
    assert all(narrowed[p] <= {p in kept} for p in codes)
    assert rows == both_ways(graph, query)[1]


@pytest.mark.parametrize("fanout", [0, 10**9], ids=["probe", "hash"])
@pytest.mark.parametrize("more", ["", f". ?s <{EX}price> ?w"], ids=["one-pattern", "several"])
def test_what_an_optionals_ranges_leave_undecided_is_evaluated(tmp_path, monkeypatch, fanout, more):
    """A price vortex-rdf leaves undecided comes with the side's rows, and
    the condition is evaluated over it: the negative integer past 64 bits
    and -INF pass, the positive one leaves its row unextended."""
    graph = _graph(tmp_path, odd=ODD_PRICES)
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    query = f"""SELECT ?s ?v WHERE {{ ?s <{EX}price> ?any
        OPTIONAL {{ ?s <{EX}price> ?v {more} FILTER(?v < 300) }} }}"""
    rows = run(graph, query)
    assert len(rows) == N + len(ODD_PRICES)
    passing = [f"offer{i:03}" for i in range(N) if _price(i) < 300] + ["odd0", "odd2"]
    assert {s for s, v in rows if v is not None} == {URIRef(EX + name) for name in passing}


def test_a_variable_of_two_patterns_is_narrowed_in_both(tmp_path):
    """Every pattern that binds the variable takes the ranges, at the
    position it takes there."""
    graph = _graph(tmp_path, ("secondary-by-copy",))
    spy, filtered = native_spy(graph), filter_spy(graph)
    query = f"""SELECT ?v ?p WHERE {{ ?v <{EX}price> ?p . ?v <{EX}vendor> <{EX}vendor3>
        FILTER(strstarts(str(?v), "{EX}offer0")) }}"""
    rows = run(graph, query)
    assert len(rows) == sum(1 for i in range(100) if i % 7 == 3)
    assert filtered.calls == [] and filtered.batches == []
    assert rows == both_ways(graph, query)[1]
    seed = next(options for name, options in spy.calls if name == "match_codes")
    assert list(seed["keep"]) == [0]


def test_the_graph_variables_keep_and_the_ranges_ride_one_match(tmp_path):
    """Under ``GRAPH ?g`` the match is kept to the named graphs and to the
    codes that pass; a condition on ``?g`` itself narrows the graphs."""
    lines = [
        f"<{EX}s{i}> <{EX}price> {typed(str(i), 'integer')}{graph} .\n"
        for i in range(20)
        for graph in ("", f" <{EX}g{i % 3}>")
    ]
    source = tmp_path / "quads.nq"
    source.write_text("".join(lines), encoding="utf-8")
    out = tmp_path / "quads.vortex"
    serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
    dataset = Dataset(store=VortexRdflibStore(str(out)), default_union=True)
    register_sparql_pushdown()
    spy = native_spy(dataset)
    query = f"""SELECT ?g ?s ?v WHERE {{ GRAPH ?g {{ ?s <{EX}price> ?v }}
        FILTER(?v < 9 && strstarts(str(?g), "{EX}g1")) }}"""
    rows = run(dataset, query)
    assert {row[2].toPython() for row in rows} == {1, 4, 7}
    assert {row[0] for row in rows} == {URIRef(f"{EX}g1")}
    [(_, options)] = [call for call in spy.calls if call[0] == "match_codes"]
    assert set(options["keep"]) == {2, 3}
    assert rows == both_ways(dataset, query)[1]


def test_the_switch_keeps_every_condition_out_of_the_match(tmp_path, monkeypatch):
    """``VORTEX_RDF_NATIVE_FILTERS=0``: no ranges are asked for and no keep
    rides a match; the answer is the same."""
    monkeypatch.setattr(SETTINGS, "native_filters", False)
    graph = _graph(tmp_path)
    spy, filtered = native_spy(graph), filter_spy(graph)
    for pattern, condition, passes, _, _ in CONDITIONS.values():
        query = f"{PREFIX}SELECT * WHERE {{ {pattern} FILTER({condition}) }}"
        assert len(run(graph, query)) == sum(1 for i in range(N) if passes(i))
    assert run(graph, BAND)
    assert filtered.ranged == [] and filtered.calls == [] and filtered.batches == []
    assert not any("keep" in options for _, options in spy.calls)
