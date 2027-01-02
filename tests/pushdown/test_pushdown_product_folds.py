"""An aggregate over a cross product (vortex-rdflib#65): when every group key
comes from one side and every value the aggregate reads from the other,
each row of the key side folds the other side's rows into its group, and
the pairs are never made. A ``NOT EXISTS`` (or ``EXISTS``) whose pattern
joins the two sides is solved once, into the pairs of keys it matches,
which each row skips (or keeps); one over a single side's variables filters
that side. Group keys may come from both sides, or there may be none, and
the aggregates may be DISTINCT. The answers are checked against
Oxigraph's."""

import random

import pytest
from rdflib import Dataset
from tests import oracle
from tests.support import both_ways, captured_trace, left_to_rdflib, store_file
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.filters import numeric
from vortex_rdflib.pushdown import planner, product_folds
from vortex_rdflib.settings import SETTINGS

_XSD = "http://www.w3.org/2001/XMLSchema#"
_INT = f"<{_XSD}integer>"
_FLOAT = f"<{_XSD}float>"

DATA = f"""
<http://ex/p1> <http://ex/feature> <http://ex/f1> .
<http://ex/p1> <http://ex/feature> <http://ex/f2> .
<http://ex/p2> <http://ex/feature> <http://ex/f2> .
<http://ex/p3> <http://ex/feature> <http://ex/f3> .
<http://ex/p1> <http://ex/label> "one" .
<http://ex/p2> <http://ex/label> "two" .
<http://ex/p4> <http://ex/label> "four" .
<http://ex/o1> <http://ex/product> <http://ex/p1> .
<http://ex/o2> <http://ex/product> <http://ex/p1> .
<http://ex/o3> <http://ex/product> <http://ex/p2> .
<http://ex/o4> <http://ex/product> <http://ex/p4> .
_:b1 <http://ex/product> <http://ex/p3> .
<http://ex/o1> <http://ex/price> "10"^^{_INT} .
<http://ex/o2> <http://ex/price> "2"^^{_INT} .
<http://ex/o3> <http://ex/price> "5"^^{_INT} .
<http://ex/o4> <http://ex/price> "1"^^{_INT} .
_:b1 <http://ex/price> "3"^^{_INT} .
<http://ex/o1> <http://ex/weight> "0.1"^^{_FLOAT} .
<http://ex/o2> <http://ex/weight> "0.1"^^{_FLOAT} .
<http://ex/o3> <http://ex/weight> "0.1"^^{_FLOAT} .
<http://ex/o4> <http://ex/weight> "0.1"^^{_FLOAT} .
<http://ex/o1> <http://ex/rating> "3"^^{_INT} .
<http://ex/o3> <http://ex/rating> "n/a" .
<http://ex/o4> <http://ex/rating> "4"^^{_INT} .
<http://ex/o1> <http://ex/cost> "1"^^{_INT} .
<http://ex/o2> <http://ex/cost> "2.5"^^<{_XSD}decimal> .
<http://ex/o3> <http://ex/cost> "4"^^{_INT} .
<http://ex/o4> <http://ex/cost> "3"^^{_INT} .
<http://ex/o1> <http://ex/size> "2"^^{_INT} .
<http://ex/o2> <http://ex/size> "2"^^{_INT} .
<http://ex/o3> <http://ex/size> "3"^^{_INT} .
<http://ex/o4> <http://ex/size> "4"^^{_INT} .
_:b1 <http://ex/size> "3"^^{_INT} .
<http://ex/a> <http://ex/score> "1"^^{_INT} <http://ex/g1> .
<http://ex/b> <http://ex/score> "2"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/tag> <http://ex/t1> <http://ex/g1> .
"""

#: The features, each once: the key side of BSBM BI Q4's product.
_FEATURES = "{ SELECT DISTINCT ?f WHERE { ?p <http://ex/feature> ?f } }"
#: Each offer's product lacks the feature.
_LACKS = "FILTER NOT EXISTS { ?q <http://ex/feature> ?f }"

#: Aggregates over a cross product, each folded per row of its key side, by
#: name. Products p1 (offers o1, o2), p2 (o3), p3 (_:b1) and p4 (o4) have
#: the features f1 and f2, f2, f3 and none.
FOLDED = {
    # BSBM BI Q4's shape: the offers whose product lacks each feature.
    "not-exists": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) (AVG(?v) AS ?a)
        (MIN(?v) AS ?lo) (MAX(?v) AS ?hi) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v . {_LACKS} }} GROUP BY ?f""",
    "exists": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) (MAX(?v) AS ?hi) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v .
        FILTER EXISTS {{ ?q <http://ex/feature> ?f }} }} GROUP BY ?f""",
    # The same, the feature named in a body FILTER (vortex-rdflib#72): the
    # features are IRIs, so ?g = ?f is ?f shared.
    "not-exists-equal": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v .
        FILTER NOT EXISTS {{ ?q <http://ex/feature> ?g FILTER (?g = ?f) }} }} GROUP BY ?f""",
    "exists-same-term": f"""SELECT ?f (COUNT(*) AS ?n) (MAX(?v) AS ?hi) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v .
        FILTER EXISTS {{ ?q <http://ex/feature> ?g FILTER sameTerm(?f, ?g) }} }} GROUP BY ?f""",
    "no-filter": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/price> ?v }} GROUP BY ?f""",
    # Four equal floats: any order of the single-precision additions gives
    # the same sum, and any sample the same value.
    "single-precision": f"""SELECT ?f (SUM(?w) AS ?s) (AVG(<{_XSD}float>(?w)) AS ?a)
        (SAMPLE(?w) AS ?any) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/weight> ?w . {_LACKS} }}
        GROUP BY ?f""",
    # Integers and a decimal: f1 and f2 keep integers alone, summed as one
    # type; f3 keeps the decimal too.
    "mixed-types": f"""SELECT ?f (SUM(?c) AS ?s) (AVG(?c) AS ?a) (MIN(?c) AS ?lo)
        (MAX(?c) AS ?hi) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/cost> ?c . {_LACKS} }} GROUP BY ?f""",
    # o3's rating is no number: the sum of a group holding it is an error,
    # and f2's skips it (o3's product has f2).
    "errors": f"""SELECT ?f (SUM(?r) AS ?s) (COUNT(?r) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/rating> ?r . {_LACKS} }} GROUP BY ?f""",
    # The same for MIN and MAX of an expression (vortex-rdflib#100): f1's and
    # f3's groups hold o3's rating, an error, so they are unbound; f2's is o4's.
    "extremum-errors": f"""SELECT ?f (MIN(<{_XSD}integer>(?r)) AS ?lo) (MAX(?r + 0) AS ?hi)
        WHERE {{ {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/rating> ?r . {_LACKS} }}
        GROUP BY ?f""",
    # One BGP of two parts that share no variable. The key side keeps its
    # duplicates: f2 is the feature of two products.
    "one-bgp": """SELECT ?f (COUNT(*) AS ?n) (MAX(?v) AS ?hi) (COUNT(?p) AS ?k) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v
        FILTER NOT EXISTS { ?o <http://ex/product> ?p } } GROUP BY ?f""",
    "key-side-duplicates": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{
        {{ SELECT ?f WHERE {{ ?p <http://ex/feature> ?f }} }}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v . {_LACKS} }} GROUP BY ?f""",
    # Two group keys from the key side, and an EXISTS body of two patterns.
    "two-keys": """SELECT ?f ?p (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/product> ?q
        FILTER NOT EXISTS { ?q <http://ex/label> ?l ; <http://ex/feature> ?f } }
        GROUP BY ?f ?p""",
    # A NOT EXISTS over the value side's variables alone filters that side.
    "value-side-filter": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q FILTER NOT EXISTS {{ ?q <http://ex/label> ?l }} }}
        GROUP BY ?f""",
    "key-side-filter": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q
        FILTER EXISTS {{ ?x <http://ex/feature> ?f ; <http://ex/label> ?l }} }} GROUP BY ?f""",
    # A conjunct over one side's variables filters that side before the fold,
    # as a delivery filter on BSBM BI Q4's offers would.
    "value-side-conjunct": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v
        FILTER(?v > 1 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }} GROUP BY ?f""",
    "key-side-conjunct": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q
        FILTER(?f != <http://ex/f1> && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }}
        GROUP BY ?f""",
    "conjuncts-on-each-side": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v
        FILTER(?v > 1 && ?v != 3 && STRENDS(STR(?f), "3") = false
            && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }} GROUP BY ?f""",
    # No EXISTS: the conjunct alone filters its side.
    "conjunct-alone": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/price> ?v FILTER(?v >= 3) }} GROUP BY ?f""",
    # o3's rating is no number: the comparison errs, which drops its rows.
    "erring-conjunct": f"""SELECT ?f (COUNT(*) AS ?n) (SUM(?r) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/rating> ?r FILTER(?r < 4) }} GROUP BY ?f""",
    # A constant decides every pair alike: true keeps them, false leaves no
    # group, as the made product's rows would.
    "true-constant": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q FILTER(1 = 1 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }}
        GROUP BY ?f""",
    "false-constant": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q FILTER(1 = 2 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }}
        GROUP BY ?f""",
    # A variable neither side binds: the comparison errs on every pair.
    "unbound-variable": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q
        FILTER(?nowhere != 1 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }} GROUP BY ?f""",
    # Two groups, the value side solved under the key side's variables.
    "groups-conjunct": """SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        { ?p <http://ex/feature> ?f } { ?o <http://ex/price> ?v } FILTER(?v > 2) }
        GROUP BY ?f""",
    # p4's row leaves ?f unbound: !BOUND keeps it alone, a group of no key.
    "unbound-key-conjunct": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { ?x <http://ex/label> ?l OPTIONAL { ?x <http://ex/feature> ?f } }
        { ?o <http://ex/price> ?v } FILTER(!BOUND(?f)) } GROUP BY ?f""",
    # One BGP of two parts, a conjunct over each.
    "one-bgp-conjuncts": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v
        FILTER(?p != <http://ex/p3> && ?v > 2 && NOT EXISTS { ?o <http://ex/product> ?p }) }
        GROUP BY ?f""",
    "empty-value-side": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/none> ?v }} GROUP BY ?f""",
    "empty-key-side": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { SELECT DISTINCT ?f WHERE { ?p <http://ex/none> ?f } } ?o <http://ex/price> ?v }
        GROUP BY ?f""",
    # Two groups: rdflib joins them lazily, the right side solved under the
    # left side's variables.
    "groups": """SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        { ?p <http://ex/feature> ?f } { ?o <http://ex/price> ?v } } GROUP BY ?f""",
    "key-side-right": """SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        { ?o <http://ex/price> ?v } { ?p <http://ex/feature> ?f } } GROUP BY ?f""",
    # The NOT EXISTS pairs a key row's product and feature with an offer.
    "two-key-variables": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/product> ?q
        FILTER NOT EXISTS { ?o <http://ex/product> ?p . ?p <http://ex/feature> ?f } }
        GROUP BY ?f""",
    # p4 has a label and no feature: its rows are a group of no key.
    "unbound-key": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { ?x <http://ex/label> ?l OPTIONAL { ?x <http://ex/feature> ?f } }
        { ?o <http://ex/price> ?v } } GROUP BY ?f""",
    # DISTINCT: f1 keeps the sizes 3, 4 and 3, f2 4 and 3, f3 2, 2, 3 and 4.
    "distinct-count": f"""SELECT ?f (COUNT(DISTINCT ?v) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v . {_LACKS} }} GROUP BY ?f""",
    "distinct-sizes": f"""SELECT ?f (COUNT(DISTINCT ?z) AS ?n) (SUM(DISTINCT ?z) AS ?s)
        (AVG(DISTINCT ?z) AS ?a) (MAX(DISTINCT ?z) AS ?hi) (COUNT(?z) AS ?all) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/size> ?z . {_LACKS} }}
        GROUP BY ?f""",
    "distinct-exists": f"""SELECT ?f (COUNT(DISTINCT ?z) AS ?n) (SUM(DISTINCT ?z) AS ?s) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/size> ?z .
        FILTER EXISTS {{ ?q <http://ex/feature> ?f }} }} GROUP BY ?f""",
    "distinct-no-filter": f"""SELECT ?f (COUNT(DISTINCT ?z) AS ?n) (AVG(DISTINCT ?z) AS ?a)
        WHERE {{ {_FEATURES} ?o <http://ex/size> ?z }} GROUP BY ?f""",
    # A DISTINCT sum of an expression compares its results.
    "distinct-expression": f"""SELECT ?f (SUM(DISTINCT ?z + 1) AS ?s)
        (AVG(DISTINCT <{_XSD}float>(?w)) AS ?a) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/size> ?z ; <http://ex/weight> ?w . {_LACKS} }}
        GROUP BY ?f""",
    # o3's rating is no number, and o2 and _:b1 have none.
    "distinct-unbound": f"""SELECT ?f (COUNT(DISTINCT ?r) AS ?n) (SUM(DISTINCT ?r) AS ?s)
        WHERE {{ {_FEATURES} {{ ?o <http://ex/product> ?q OPTIONAL {{ ?o <http://ex/rating> ?r }} }}
        {_LACKS} }} GROUP BY ?f""",
    # A distinct count of each side's variable, over one BGP.
    "distinct-both-sides": """SELECT ?f (COUNT(DISTINCT ?p) AS ?k) (COUNT(DISTINCT ?o) AS ?m)
        WHERE { ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v
        FILTER NOT EXISTS { ?o <http://ex/product> ?p } } GROUP BY ?f""",
    # Without GROUP BY: one group, of every key row's pairs.
    "no-group-by": f"""SELECT (COUNT(*) AS ?n) (SUM(?v) AS ?s) (MIN(?v) AS ?lo)
        (COUNT(DISTINCT ?f) AS ?k) (COUNT(DISTINCT ?z) AS ?d) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v ; <http://ex/size> ?z .
        {_LACKS} }}""",
    "no-group-by-exists": f"""SELECT (COUNT(*) AS ?n) (MAX(?v) AS ?hi) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v .
        FILTER EXISTS {{ ?q <http://ex/feature> ?f }} }}""",
    "no-group-by-bgp": """SELECT (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v
        FILTER NOT EXISTS { ?o <http://ex/product> ?p } }""",
    "no-group-by-count": """SELECT (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v }""",
    # 84 over 20 pairs.
    "no-group-by-average": """SELECT (AVG(?v) AS ?a) (SUM(?v) AS ?s) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v }""",
    "no-group-by-groups": """SELECT (COUNT(*) AS ?n) (COUNT(?f) AS ?k) WHERE {
        { ?p <http://ex/feature> ?f } { ?o <http://ex/price> ?v } }""",
    # No pair: one group of no rows, its counts and sums 0, MAX unbound.
    "no-group-by-empty": f"""SELECT (COUNT(*) AS ?n) (SUM(?v) AS ?s) (AVG(?v) AS ?a)
        (MAX(?v) AS ?hi) WHERE {{ {_FEATURES} ?o <http://ex/none> ?v }}""",
    # Group keys from both sides: each key row's pairs split by the value
    # side's keys.
    "keys-on-both-sides": f"""SELECT ?f ?v (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v . {_LACKS} }} GROUP BY ?f ?v""",
    "keys-on-both-sides-folds": f"""SELECT ?q ?f (COUNT(*) AS ?n) (SUM(?z) AS ?s) (MAX(?v) AS ?hi)
        (COUNT(DISTINCT ?o) AS ?k) (SAMPLE(?q) AS ?any) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v ; <http://ex/size> ?z . {_LACKS} }}
        GROUP BY ?f ?q""",
    "keys-on-both-sides-exists": f"""SELECT ?f ?z (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v ; <http://ex/size> ?z .
        FILTER EXISTS {{ ?q <http://ex/feature> ?f }} }} GROUP BY ?f ?z""",
    "keys-on-both-sides-bgp": """SELECT ?f ?v (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/price> ?v
        FILTER NOT EXISTS { ?o <http://ex/product> ?p } } GROUP BY ?f ?v""",
    # Every group key from the value side: the key side is one group.
    "value-side-keys": f"""SELECT ?z (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v ; <http://ex/size> ?z . {_LACKS} }}
        GROUP BY ?z""",
    "value-on-the-key-side": """SELECT ?f (SUM(?c) AS ?s) WHERE {
        { SELECT ?f (COUNT(*) AS ?c) WHERE { ?p <http://ex/feature> ?f } GROUP BY ?f }
        ?o <http://ex/price> ?v } GROUP BY ?f""",
}

#: Aggregates over a product that are not folded per row, by name: the
#: product is made, as before.
MADE = {
    # The distinct rows are distinct pairs.
    "distinct-rows": f"""SELECT ?f (COUNT(DISTINCT *) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q . {_LACKS} }} GROUP BY ?f""",
    # Values folded from both sides.
    "folds-on-both-sides": """SELECT ?f (SUM(?c) AS ?s) (SUM(?v) AS ?t) WHERE {
        { SELECT ?f (COUNT(*) AS ?c) WHERE { ?p <http://ex/feature> ?f } GROUP BY ?f }
        ?o <http://ex/price> ?v } GROUP BY ?f""",
    # A conjunct over both sides' variables is decided per pair.
    "spanning-conjunct": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v
        FILTER(STRLEN(STR(?f)) + ?v > 15 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }}
        GROUP BY ?f""",
    # An EXISTS under another operator, over the value side alone, stays with
    # rdflib's evaluator on the product's rows.
    "exists-under-or": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/price> ?v FILTER(?v > 4 || EXISTS {{ ?o <http://ex/rating> ?r }}) }}
        GROUP BY ?f""",
    # The sides share ?p: a join, no product.
    "shared-variable": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/product> ?p } GROUP BY ?f""",
    # A FILTER in the body sees each row's feature, which no pair stands for.
    "body-filter-sees-the-key": f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q
        FILTER NOT EXISTS {{ ?q <http://ex/label> ?l FILTER(?f != <http://ex/f1>) }} }}
        GROUP BY ?f""",
    # Where a key row leaves ?f unbound, its body matches any feature.
    "nullable-shared-key": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { ?x <http://ex/label> ?l OPTIONAL { ?x <http://ex/feature> ?f } }
        ?o <http://ex/product> ?q FILTER NOT EXISTS { ?q <http://ex/feature> ?f } }
        GROUP BY ?f""",
}

#: RAND() draws anew for each of the product's pairs, where a side's FILTER
#: would draw once per row. Always true here, so the answer is fixed.
IMPURE = f"""SELECT ?f (COUNT(*) AS ?n) WHERE {{ {_FEATURES} ?o <http://ex/product> ?q
    FILTER(RAND() < 2 && NOT EXISTS {{ ?q <http://ex/feature> ?f }}) }} GROUP BY ?f"""

#: Aggregates over a product whose answers are checked, by name.
SHAPES = {
    **FOLDED,
    **MADE,
    "impure-conjunct": IMPURE,
    "named-graph": """SELECT ?t (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        GRAPH <http://ex/g1> { ?a <http://ex/tag> ?t . ?s <http://ex/score> ?v } } GROUP BY ?t""",
}


#: BSBM BI Q4's data in small, where most products have features and no
#: offer: p1 has the features f1 and f2, p2 f2 and p3 f3, the offers o1 and
#: o2 are p1's and o3 p2's, and 150 more products, offered by none, have f1
#: and f2. The NOT EXISTS body ``?q <feature> ?f`` holds 304 pairs.
UNOFFERED = "".join(
    [
        "<http://ex/p1> <http://ex/feature> <http://ex/f1> .\n",
        "<http://ex/p1> <http://ex/feature> <http://ex/f2> .\n",
        "<http://ex/p2> <http://ex/feature> <http://ex/f2> .\n",
        "<http://ex/p3> <http://ex/feature> <http://ex/f3> .\n",
        "<http://ex/o1> <http://ex/product> <http://ex/p1> .\n",
        "<http://ex/o2> <http://ex/product> <http://ex/p1> .\n",
        "<http://ex/o3> <http://ex/product> <http://ex/p2> .\n",
        f'<http://ex/o1> <http://ex/price> "10"^^{_INT} .\n',
        f'<http://ex/o2> <http://ex/price> "2"^^{_INT} .\n',
        f'<http://ex/o3> <http://ex/price> "6"^^{_INT} .\n',
        *[
            f"<http://ex/x{i}> <http://ex/feature> <http://ex/f{f}> .\n"
            for i in range(150)
            for f in (1, 2)
        ],
    ]
)


def _serialized(tmp_path_factory, name: str, quads: str) -> str:
    directory = tmp_path_factory.mktemp(name)
    source = directory / "data.nq"
    source.write_text(quads, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    return _serialized(tmp_path_factory, "product-folds", DATA)


@pytest.fixture(scope="module")
def unoffered_file(tmp_path_factory):
    return _serialized(tmp_path_factory, "unoffered", UNOFFERED)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row) for row in dataset.query(sparql)
    )


def _trace(monkeypatch, capsys, dataset: Dataset, sparql: str) -> list[dict]:
    """The query's trace, its aggregate left to no rdflib evaluator."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    handed_back = left_to_rdflib(trace)
    assert "AggregateJoin" not in handed_back
    return trace


def _folds(monkeypatch, capsys, dataset: Dataset, sparql: str) -> list[dict]:
    """The product folds the query's trace reports."""
    trace = _trace(monkeypatch, capsys, dataset, sparql)
    return [event for event in trace if event["event"] == "product_fold_complete"]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", SHAPES.values(), ids=SHAPES.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", FOLDED.values(), ids=FOLDED.keys())
def test_each_key_row_folds_the_other_side(quads_file, monkeypatch, capsys, sparql):
    """The aggregate is answered by one fold of the two sides: the product
    is not made."""
    assert len(_folds(monkeypatch, capsys, _dataset(quads_file), sparql)) == 1


@pytest.mark.parametrize("sparql", MADE.values(), ids=MADE.keys())
def test_other_aggregates_make_the_product(quads_file, monkeypatch, capsys, sparql):
    assert _folds(monkeypatch, capsys, _dataset(quads_file), sparql) == []


def test_q4_folds_each_feature_over_the_offers_without_it(quads_file, monkeypatch, capsys):
    """BSBM BI Q4's shape, written out: f1 skips p1's two offers, f2 those
    of p1 and p2, f3 p3's one. The fold reports both sides, the pairs the
    NOT EXISTS matches — (p1, f1), (p1, f2), (p2, f2) and (p3, f3) — and the
    rows it folds, those the product would keep."""
    dataset = _dataset(quads_file)
    sparql = FOLDED["not-exists"]
    assert _rows(dataset, sparql) == [
        ("<http://ex/f1>", *_ints(3, 9), _decimal("3"), *_ints(1, 5)),
        ("<http://ex/f2>", *_ints(2, 4), _decimal("2"), *_ints(1, 3)),
        ("<http://ex/f3>", *_ints(4, 18), _decimal("4.5"), *_ints(1, 10)),
    ]
    (fold,) = _folds(monkeypatch, capsys, dataset, sparql)
    assert (fold["key_rows"], fold["value_rows"], fold["matched_pairs"]) == (3, 5, 4)
    assert (fold["groups"], fold["folded_rows"]) == (3, 9)


def _body_read(monkeypatch, capsys, path: str, sparql: str) -> tuple[dict, dict]:
    """The query's answer checked against Oxigraph's over :data:`UNOFFERED`,
    and its trace's one side join — the spanning body's — and one fold."""
    dataset = _dataset(path)
    assert _rows(dataset, sparql) == oracle.query_rows(UNOFFERED, sparql)
    trace = _trace(monkeypatch, capsys, dataset, sparql)
    (plan,) = [event for event in trace if event["event"] == "join_plan_complete"]
    (fold,) = [event for event in trace if event["event"] == "product_fold_complete"]
    return plan, fold


def test_the_body_is_read_for_the_value_sides_codes(unoffered_file, monkeypatch, capsys):
    """BSBM BI Q4's NOT EXISTS body is matched for the products the offers
    bind alone, p1 and p2, which are fewer than the key side's features, as
    a lazy join's one-pattern side is for its left rows: of its 304 pairs it
    reads p1's two and p2's one, not those of the products no offer has."""
    plan, fold = _body_read(monkeypatch, capsys, unoffered_file, FOLDED["not-exists"])
    assert plan["strategy"] in ("probe", "keep_scan")
    assert plan["input_rows"] == 2
    assert (fold["key_rows"], fold["value_rows"], fold["matched_pairs"]) == (3, 3, 3)


def test_the_body_is_read_for_the_key_sides_codes_where_fewer(unoffered_file, monkeypatch, capsys):
    """Where the key side binds fewer codes — p3's one feature, against the
    offers' two products — the body is matched for those: it reads f3's one
    pair."""
    sparql = """SELECT ?f (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        <http://ex/p3> <http://ex/feature> ?f . ?o <http://ex/product> ?q ; <http://ex/price> ?v
        FILTER NOT EXISTS { ?q <http://ex/feature> ?f } } GROUP BY ?f"""
    plan, fold = _body_read(monkeypatch, capsys, unoffered_file, sparql)
    assert plan["strategy"] in ("probe", "keep_scan")
    assert plan["input_rows"] == 1
    assert (fold["key_rows"], fold["value_rows"], fold["matched_pairs"]) == (1, 3, 1)


@pytest.mark.parametrize("keep_scanned", [False, True], ids=["probed", "keep-scanned"])
@pytest.mark.parametrize("sparql", FOLDED.values(), ids=FOLDED.keys())
def test_a_body_read_for_one_sides_codes_answers_alike(
    quads_file, monkeypatch, keep_scanned, sparql
):
    """With every one-pattern side planned for its left rows (no fanout
    asked), probed or, past a probe budget of no rows, keep-scanned, the
    answers stay SPARQL's."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", 0)
    if keep_scanned:
        monkeypatch.setattr(planner, "probe_budget", lambda: 0)
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)


def test_a_conjunct_that_draws_anew_leaves_the_aggregate_to_rdflib(quads_file, monkeypatch, capsys):
    """``RAND()`` is drawn once per pair of the made product: the aggregate
    goes back to rdflib whole, as before, and is not folded."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    _rows(_dataset(quads_file), IMPURE)
    trace = captured_trace(capsys)
    handed_back = left_to_rdflib(trace)
    assert "AggregateJoin" in handed_back
    assert not [e for e in trace if e["event"] == "product_fold_complete"]


def test_a_conjunct_over_one_side_filters_that_side(quads_file, monkeypatch, capsys):
    """Each side is filtered by its own conjuncts before the fold: the key
    side keeps f1 and f2, the value side the offers priced over 1 but 3 —
    o1 (10), o2 (2) and o3 (5). f1 then skips p1's offers, keeping o3, and
    f2 skips them all."""
    dataset = _dataset(quads_file)
    sparql = FOLDED["conjuncts-on-each-side"]
    assert _rows(dataset, sparql) == [("<http://ex/f1>", *_ints(1, 5))]
    (fold,) = _folds(monkeypatch, capsys, dataset, sparql)
    assert (fold["key_rows"], fold["value_rows"]) == (2, 3)
    assert (fold["groups"], fold["folded_rows"]) == (1, 1)


def _decimal(spelling: str) -> str:
    return f'"{spelling}"^^<{_XSD}decimal>'


def _ints(*values: int) -> tuple:
    return tuple(f'"{value}"^^{_INT}' for value in values)


def test_two_spellings_of_a_group_key_are_two_groups(tmp_path, monkeypatch, capsys):
    """``07`` and ``7`` are two terms of one value, so two groups, as the
    product's rows would be."""
    lines = [
        f'<http://ex/k1> <http://ex/key> "07"^^{_INT} .\n',
        f'<http://ex/k2> <http://ex/key> "7"^^{_INT} .\n',
        f'<http://ex/o1> <http://ex/price> "2"^^{_INT} .\n',
        f'<http://ex/o2> <http://ex/price> "3"^^{_INT} .\n',
    ]
    graph = Dataset(store=VortexRdflibStore(store_file(tmp_path, lines)), default_union=False)
    sparql = """SELECT ?k (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {
        ?x <http://ex/key> ?k . ?o <http://ex/price> ?v } GROUP BY ?k"""
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 2
    (fold,) = _folds(monkeypatch, capsys, graph, sparql)
    assert (fold["key_rows"], fold["groups"], fold["folded_rows"]) == (2, 2, 4)


def test_keys_on_both_sides_split_each_key_rows_pairs(quads_file, monkeypatch, capsys):
    """A feature's offers without it, by size: f1 keeps o3 and _:b1 (size 3)
    and o4 (4), f2 o4 and _:b1, f3 o1 and o2 (2), o3 and o4. The fold
    reports the groups the made product's rows would form."""
    dataset = _dataset(quads_file)
    sparql = f"""SELECT ?f ?z (COUNT(*) AS ?n) (SUM(?v) AS ?s) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/price> ?v ; <http://ex/size> ?z . {_LACKS} }}
        GROUP BY ?f ?z"""
    assert _rows(dataset, sparql) == sorted(
        [
            ("<http://ex/f1>", *_ints(3, 2, 8)),
            ("<http://ex/f1>", *_ints(4, 1, 1)),
            ("<http://ex/f2>", *_ints(3, 1, 3)),
            ("<http://ex/f2>", *_ints(4, 1, 1)),
            ("<http://ex/f3>", *_ints(2, 2, 12)),
            ("<http://ex/f3>", *_ints(3, 1, 5)),
            ("<http://ex/f3>", *_ints(4, 1, 1)),
        ]
    )
    (fold,) = _folds(monkeypatch, capsys, dataset, sparql)
    assert (fold["key_rows"], fold["value_rows"], fold["matched_pairs"]) == (3, 5, 4)
    assert (fold["groups"], fold["folded_rows"]) == (7, 9)


def _kept_reads(monkeypatch) -> list:
    """The value rows' entries read for the key rows one at a time: a list
    that grows by one per read."""
    reads: list = []
    select = product_folds._Kept.select

    def spy(self, column, member):
        reads.append(member)
        return select(self, column, member)

    monkeypatch.setattr(product_folds._Kept, "select", spy)
    return reads


def test_an_exact_sum_reads_the_matched_rows_alone(quads_file, monkeypatch):
    """An integer SUM and AVG under a NOT EXISTS is the value side's total
    less the prices of the rows each feature skips: no key row reads the
    value rows it keeps."""
    reads = _kept_reads(monkeypatch)
    sparql = f"""SELECT ?f (SUM(?v) AS ?s) (AVG(?v) AS ?a) (COUNT(?v) AS ?n) WHERE {{
        {_FEATURES} ?o <http://ex/product> ?q ; <http://ex/price> ?v . {_LACKS} }}
        GROUP BY ?f"""
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert reads == []


def _native_sums(monkeypatch) -> list:
    """The batches of native sums made: for each, how many sums it holds."""
    batches: list = []
    selected = numeric.selected_sums

    def spy(rank, numbers, selections, all_but):
        batches.append(len(selections))
        return selected(rank, numbers, selections, all_but)

    monkeypatch.setattr(numeric, "selected_sums", spy)
    return batches


def test_float_sums_are_one_native_call(quads_file, monkeypatch):
    """The sums of floats of every group of one key row are one native call:
    no key row's kept values are read in Python (vortex-rdflib#69). Key rows
    that keep the same value rows, every one here without the NOT EXISTS,
    share one sum."""
    reads, batches = _kept_reads(monkeypatch), _native_sums(monkeypatch)
    dataset = _dataset(quads_file)
    for filtered, sums in ((_LACKS, 3), ("", 1)):
        sparql = f"""SELECT ?f (SUM(?w) AS ?s) WHERE {{ {_FEATURES}
            ?o <http://ex/product> ?q ; <http://ex/weight> ?w . {filtered} }} GROUP BY ?f"""
        assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
        assert (reads, batches) == ([], [sums])
        batches.clear()


def test_a_float_sum_over_several_key_rows_runs_on(quads_file, monkeypatch):
    """A group of several key rows has one sum, whose additions run on from
    one key row's kept values to the next one's: f2 is the feature of two
    products, each a key row."""
    reads, batches = _kept_reads(monkeypatch), _native_sums(monkeypatch)
    sparql = f"""SELECT ?f (SUM(?w) AS ?s) WHERE {{
        {{ SELECT ?f WHERE {{ ?p <http://ex/feature> ?f }} }}
        ?o <http://ex/product> ?q ; <http://ex/weight> ?w . {_LACKS} }} GROUP BY ?f"""
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert (len(reads), batches) == (2, [2])


@pytest.fixture(scope="module")
def weighed_file(tmp_path_factory):
    """Offers whose weights are of many magnitudes, so that a sum depends on
    the order of its additions: floats, doubles, and floats among which one
    offer's is NaN and another's no number. 60 products have some of 12
    features each, and up to five offers."""
    rng = random.Random(69)
    lines = []
    for p in range(60):
        for f in rng.sample(range(12), rng.randrange(5)):
            lines.append(f"<http://ex/p{p}> <http://ex/feature> <http://ex/f{f}> .\n")
        for o in range(rng.randrange(6)):
            offer = f"<http://ex/o{p}-{o}>"
            lines.append(f"{offer} <http://ex/product> <http://ex/p{p}> .\n")
            single, double = (rng.uniform(-1, 1) * 10.0 ** rng.randrange(-6, 7) for _ in "12")
            odd = {7: f'"NaN"^^{_FLOAT}', 11: '"n/a"'}.get(p, f'"{single:.5e}"^^{_FLOAT}')
            lines.append(f'{offer} <http://ex/single> "{single:.5e}"^^{_FLOAT} .\n')
            lines.append(f'{offer} <http://ex/double> "{double!r}"^^<{_XSD}double> .\n')
            lines.append(f"{offer} <http://ex/odd> {odd} .\n")
    return _serialized(tmp_path_factory, "weighed", "".join(lines))


@pytest.mark.parametrize("weight", ["single", "double", "odd"])
@pytest.mark.parametrize(
    "filtered",
    ["", _LACKS, _LACKS.replace("NOT ", "")],
    ids=["no-filter", "not-exists", "exists"],
)
def test_float_sums_add_as_over_the_made_product(weighed_file, monkeypatch, weight, filtered):
    """Each sum and average is, to the last bit, what the made product's rows
    add up to in order; one that meets a NaN is NaN, and one that meets a
    term that is no number is unbound."""
    sparql = f"""SELECT ?f (SUM(?w) AS ?s) (AVG(?w) AS ?a) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/{weight}> ?w . {filtered} }} GROUP BY ?f"""
    batches = _native_sums(monkeypatch)
    folded = _rows(_dataset(weighed_file), sparql)
    assert batches
    monkeypatch.setattr(product_folds, "_product_fold", lambda *args: None)
    assert folded == _rows(_dataset(weighed_file), sparql)
    assert len(folded) == 12


def test_a_decimal_sum_is_written_as_a_sum_in_order(tmp_path, monkeypatch, capsys):
    """f1's offers without it cost 1.10 and 2.5: the sum is "3.60", as rdflib
    writes the sum in order, not the total 3.601 less the matched 0.001,
    "3.600"; their average "1.80"."""
    lines = [
        "<http://ex/p1> <http://ex/feature> <http://ex/f1> .\n",
        "<http://ex/p2> <http://ex/feature> <http://ex/f2> .\n",
        "<http://ex/o1> <http://ex/product> <http://ex/p2> .\n",
        "<http://ex/o2> <http://ex/product> <http://ex/p2> .\n",
        "<http://ex/o3> <http://ex/product> <http://ex/p1> .\n",
        f'<http://ex/o1> <http://ex/cost> "1.10"^^<{_XSD}decimal> .\n',
        f'<http://ex/o2> <http://ex/cost> "2.5"^^<{_XSD}decimal> .\n',
        f'<http://ex/o3> <http://ex/cost> "0.001"^^<{_XSD}decimal> .\n',
    ]
    graph = Dataset(store=VortexRdflibStore(store_file(tmp_path, lines)), default_union=False)
    sparql = f"""SELECT ?f (SUM(?c) AS ?s) (AVG(?c) AS ?a) WHERE {{ {_FEATURES}
        ?o <http://ex/product> ?q ; <http://ex/cost> ?c . {_LACKS} }} GROUP BY ?f"""
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert sorted(_rows(graph, sparql)) == [
        ("<http://ex/f1>", _decimal("3.60"), _decimal("1.80")),
        ("<http://ex/f2>", _decimal("0.001"), _decimal("0.001")),
    ]
    assert len(_folds(monkeypatch, capsys, graph, sparql)) == 1


def test_two_spellings_of_a_value_are_two_values(tmp_path, monkeypatch, capsys):
    """``07`` and ``7`` are two terms of one value, so a DISTINCT aggregate
    takes both, and as a value side's key they are two groups."""
    lines = [
        "<http://ex/p1> <http://ex/feature> <http://ex/f1> .\n",
        "<http://ex/p2> <http://ex/feature> <http://ex/f2> .\n",
        f'<http://ex/o1> <http://ex/size> "07"^^{_INT} .\n',
        f'<http://ex/o2> <http://ex/size> "7"^^{_INT} .\n',
    ]
    graph = Dataset(store=VortexRdflibStore(store_file(tmp_path, lines)), default_union=False)
    distinct = """SELECT ?f (COUNT(DISTINCT ?z) AS ?n) (SUM(DISTINCT ?z) AS ?s) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/size> ?z } GROUP BY ?f"""
    keyed = """SELECT ?z (COUNT(*) AS ?n) (SUM(?z) AS ?s) WHERE {
        ?p <http://ex/feature> ?f . ?o <http://ex/size> ?z } GROUP BY ?z"""
    for sparql, answer in ((distinct, (2, 14)), (keyed, (2, 14))):
        with_pushdown, without_pushdown = both_ways(graph, sparql)
        assert with_pushdown == without_pushdown
        assert [tuple(map(int, row[1:])) for row in with_pushdown] == [answer] * 2
        (fold,) = _folds(monkeypatch, capsys, graph, sparql)
        assert fold["groups"] == 2
