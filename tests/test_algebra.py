"""The typed blocks the solver takes (``pushdown.algebra.block``): what each
kind mentions, binds and may leave unbound, whether its rows carry a
``GRAPH ?g``'s column, and what conversion refuses — the capability check."""

import dataclasses

import pytest
from rdflib.plugins.sparql import prepareQuery
from rdflib.term import Literal, Variable

import vortex_rdflib.pushdown as pd
from vortex_rdflib import filters, settings

A, B, C, D, G = (Variable(name) for name in "abcdg")


def _where(sparql: str):
    """The block under a SELECT's projection, converted."""
    return pd.algebra.block(prepareQuery(sparql).algebra.p.p)


def test_an_optional_may_leave_its_right_side_unbound():
    node = _where("SELECT * { ?a <p> ?b OPTIONAL { ?b <q> ?c } }")
    assert isinstance(node, pd.algebra.LeftJoin)
    assert node.vars == (A, B, C)
    assert node.bound_vars == (A, B, C)
    assert node.nullable == {C}


def test_a_minus_right_side_binds_nothing():
    node = _where("SELECT * { ?a <p> ?b MINUS { ?b <q> ?c } }")
    assert isinstance(node, pd.algebra.Minus)
    assert node.vars == (A, B, C)
    assert node.bound_vars == (A, B)
    assert node.nullable == frozenset()


def test_a_values_table_may_leave_an_undef_unbound():
    node = _where("SELECT * { VALUES (?a ?b) { (1 2) (3 UNDEF) } }")
    assert isinstance(node, pd.algebra.Values)
    assert set(node.vars) == {A, B}
    assert node.nullable == {B}


def test_a_graph_variable_binds_after_its_block():
    node = _where("SELECT * { GRAPH ?g { ?a <p> ?b } }")
    assert isinstance(node, pd.algebra.Graph)
    assert node.vars == (A, B, G)
    assert node.bound_vars == (A, B, G)
    assert node.carries_graph(G)


@pytest.mark.parametrize(
    ("sparql", "carries"),
    [
        ("SELECT * { GRAPH ?g { VALUES ?a { 1 } } }", False),
        ("SELECT * { GRAPH ?g { ?a <p> ?b MINUS { ?b <q> ?c } } }", True),
        ("SELECT * { GRAPH ?g { { VALUES ?a { 1 } } { ?a <p> ?b } } }", True),
    ],
    ids=["values-only", "minus-left", "join-either"],
)
def test_a_block_carries_the_graph_column_where_a_pattern_is_matched(sparql, carries):
    node = _where(sparql)
    assert isinstance(node, pd.algebra.Graph)
    assert node.inner.carries_graph(G) is carries


def test_an_optional_whose_right_side_alone_carries_the_graph_is_refused():
    node = _where("SELECT * { GRAPH ?g { { VALUES ?a { 1 } } OPTIONAL { ?a <p> ?b } } }")
    with pytest.raises(NotImplementedError):
        node.inner.carries_graph(G)


@pytest.mark.parametrize(
    "sparql",
    [
        "SELECT * { ?a <p> ?b BIND(1 AS ?c) }",
        "SELECT * { { ?a <p> ?b } UNION { ?a <q> ?b } }",
    ],
    ids=["bind", "union"],
)
def test_conversion_refuses_what_the_solver_does_not_take(sparql):
    """Conversion checks the shape; a pattern's own terms (a property path)
    are checked when it is resolved."""
    with pytest.raises(NotImplementedError):
        _where(sparql)


@pytest.mark.parametrize(
    ("sparql", "kind"),
    [
        ("SELECT * { ?a <p> ?b { SELECT ?b ?c { ?b <q> ?c } } }", pd.algebra.Join),
        ("SELECT * { ?a <p> ?b OPTIONAL { SELECT ?b ?c { ?b <q> ?c } } }", pd.algebra.LeftJoin),
        ("SELECT * { ?a <p> ?b MINUS { SELECT ?b ?c { ?b <q> ?c } } }", pd.algebra.Minus),
    ],
    ids=["join", "optional", "minus"],
)
def test_a_sub_select_beside_a_group_is_the_table_of_its_solutions(sparql, kind):
    """A sub-SELECT on a side of a group join, an OPTIONAL or a MINUS is a
    leaf of the block: the table of the solutions it projects. What they
    bind is known only once it is solved, so each of them may be unbound."""
    node = _where(sparql)
    assert isinstance(node, kind)
    assert isinstance(node.right, pd.algebra.SubSelect)
    assert node.right.vars == node.right.bound_vars == (B, C)
    assert node.right.nullable == {B, C}


@pytest.mark.parametrize(
    "sparql",
    [
        "SELECT * { { SELECT ?b { ?b <q> ?c } } }",
        "SELECT * { GRAPH <g> { ?a <p> ?b { SELECT ?b { ?b <q> ?c } } } }",
        "SELECT * { GRAPH ?g { ?a <p> ?b { SELECT ?b { ?b <q> ?c } } } }",
    ],
    ids=["alone", "named-graph", "graph-variable"],
)
def test_a_sub_select_is_no_leaf_alone_or_under_a_graph(sparql):
    """A sub-SELECT alone is read as rdflib solves it (``subselect``), and
    one under a GRAPH is solved in the graph rdflib's ``evalGraph`` makes
    active, the group below it a block of its own."""
    with pytest.raises(NotImplementedError):
        _where(sparql)


def _unions(sparql: str):
    """The block under a SELECT's projection, converted as an aggregate's
    group is, every row read: with UNIONs, and a sub-SELECT alone."""
    return pd.algebra.block(prepareQuery(sparql).algebra.p.p, every_row=True)


def test_a_union_is_a_block_under_an_aggregate():
    """A variable one branch binds and the other does not may be unbound;
    one both bind is unbound only where a branch may leave it so."""
    node = _unions("SELECT * { { ?a <p> ?b } UNION { ?a <q> ?c OPTIONAL { ?c <r> ?d } } }")
    assert isinstance(node, pd.algebra.Union)
    assert node.vars == (A, B, C, D)
    assert node.bound_vars == (A, B, C, D)
    assert node.nullable == {B, C, D}


def test_a_union_reads_the_branches_rdflib_nests_in_a_row():
    node = _unions("SELECT * { { ?a <p> ?b } UNION { ?a <q> ?b } UNION { VALUES ?a { 1 } } }")
    assert isinstance(node.left, pd.algebra.Union)
    assert [type(branch) for branch in node.branches] == [
        pd.algebra.Bgp,
        pd.algebra.Bgp,
        pd.algebra.Values,
    ]
    assert node.nullable == {B}


@pytest.mark.parametrize(
    ("sparql", "kind"),
    [
        ("SELECT * { FILTER(?b > 1) { ?a <p> ?b } UNION { ?a <q> ?b } }", pd.algebra.Filter),
        ("SELECT * { ?a <r> ?c { ?a <p> ?b } UNION { ?a <q> ?b } }", pd.algebra.Join),
        (
            "SELECT * { ?a <r> ?c OPTIONAL { { ?a <p> ?b } UNION { ?a <q> ?b } } }",
            pd.algebra.LeftJoin,
        ),
        ("SELECT * { ?a <r> ?c MINUS { { ?a <p> ?b } UNION { ?a <q> ?b } } }", pd.algebra.Minus),
        ("SELECT * { GRAPH ?g { { ?a <p> ?b } UNION { ?a <q> ?b } } }", pd.algebra.Graph),
    ],
    ids=["filter", "join", "optional", "minus", "graph"],
)
def test_a_union_below_a_block_is_one_of_its_blocks(sparql, kind):
    node = _unions(sparql)
    assert isinstance(node, kind)
    with pytest.raises(NotImplementedError):
        _where(sparql)


@pytest.mark.parametrize(
    ("sparql", "kind"),
    [
        ("SELECT * { { SELECT ?b { ?b <q> ?c } } }", pd.algebra.SubSelect),
        ("SELECT * { { SELECT ?b { ?b <q> ?c } } FILTER(?b != <x>) }", pd.algebra.Filter),
    ],
    ids=["alone", "filtered"],
)
def test_a_sub_select_alone_is_a_leaf_under_an_aggregate(sparql, kind):
    """An aggregate reads every row, so a sub-SELECT alone is the table of
    its solutions, as one beside a group is."""
    node = _unions(sparql)
    assert isinstance(node, kind)
    leaf = node if isinstance(node, pd.algebra.SubSelect) else node.inner
    assert isinstance(leaf, pd.algebra.SubSelect)
    assert leaf.vars == leaf.bound_vars == (B,)
    assert leaf.nullable == {B}


def test_a_sub_select_alone_under_a_graph_is_no_leaf_under_an_aggregate():
    """rdflib's ``evalGraph`` makes the graph active for the sub-SELECT."""
    with pytest.raises(NotImplementedError):
        _unions("SELECT * { GRAPH <g> { { SELECT ?b { ?b <q> ?c } } } }")


def test_a_branch_may_be_a_sub_select():
    node = _unions("SELECT * { { SELECT ?b { ?b <q> ?c } } UNION { ?a <p> ?b } }")
    assert isinstance(node.left, pd.algebra.SubSelect)
    assert node.nullable == {A, B}


@pytest.mark.parametrize(
    ("sparql", "carries"),
    [
        ("SELECT * { GRAPH ?g { { ?a <p> ?b } UNION { ?a <q> ?b } } }", True),
        ("SELECT * { GRAPH ?g { { VALUES ?a { 1 } } UNION { VALUES ?a { 2 } } } }", False),
    ],
    ids=["patterns", "values"],
)
def test_a_union_carries_the_graph_column_where_every_branch_does(sparql, carries):
    assert _unions(sparql).inner.carries_graph(G) is carries


def test_a_union_whose_branches_part_on_the_graph_column_is_refused():
    """A VALUES branch is the same in every named graph, and a pattern's is
    not: the solver would leave the table's rows without a graph."""
    node = _unions("SELECT * { GRAPH ?g { { VALUES ?a { 1 } } UNION { ?a <p> ?b } } }")
    with pytest.raises(NotImplementedError):
        node.inner.carries_graph(G)


def test_every_operation_has_a_handler_function():
    assert pd.hook._HANDLERS.keys() == settings.ALL_OPS
    assert all(callable(handler) for handler in pd.hook._HANDLERS.values())


def test_every_kind_of_block_has_a_solver():
    kinds = {
        pd.algebra.Bgp,
        pd.algebra.Filter,
        pd.algebra.Join,
        pd.algebra.LeftJoin,
        pd.algebra.Minus,
        pd.algebra.Values,
        pd.algebra.SubSelect,
        pd.algebra.Graph,
        pd.algebra.Union,
    }
    assert pd.blocks._SOLVERS.keys() == kinds


def test_the_package_exports_the_registration_functions():
    assert pd.__all__ == ["register_sparql_pushdown", "unregister_sparql_pushdown"]


def test_a_filter_block_carries_its_expression_and_what_it_may_see():
    """A FILTER's block carries its expression and the context variables it
    may see — rdflib's ``_vars`` of the node — or ``None`` directly inside
    an EXISTS body, where it sees every binding: no solver reads rdflib's
    node for them."""
    source = prepareQuery("SELECT * { ?a <p> ?b FILTER(?b > 1) }").algebra.p.p
    node = pd.algebra.block(source)
    assert isinstance(node, pd.algebra.Filter)
    assert node.expr is source.expr
    assert node.kept == frozenset(source._vars)
    outer = prepareQuery("SELECT * { ?a <p> ?b FILTER EXISTS { ?b <q> ?c FILTER(?c > ?a) } }")
    body = filters.exprs.exists_shape(outer.algebra.p.p.expr)[1]
    inner = pd.algebra.block(pd.algebra._unwrap_empty_joins(body))
    assert isinstance(inner, pd.algebra.Filter) and inner.kept is None


def _blocks(node):
    """``node`` and every block under it."""
    yield node
    for field in dataclasses.fields(node):
        value = getattr(node, field.name)
        if isinstance(value, pd.algebra.Block):
            yield from _blocks(value)


def _exists_body(group: str):
    """The body of ``FILTER EXISTS { group }`` as rdflib translates it, its
    joins to an empty BGP and all: rdflib's ``simplify`` never reaches an
    EXISTS body."""
    query = prepareQuery(f"SELECT * {{ ?a <r> ?z FILTER EXISTS {{ {group} }} }}", base="http://e/")
    return filters.exprs.exists_shape(query.algebra.p.p.expr)[1]


@pytest.mark.parametrize(
    "group, kind",
    [
        ("?a <p> ?b", pd.algebra.Bgp),
        ("?a <p> ?b . FILTER(?b = <x>)", pd.algebra.Filter),
        ("?a <p> ?b OPTIONAL { ?b <q> ?c }", pd.algebra.LeftJoin),
        ("?a <p> ?b MINUS { ?b <q> ?c }", pd.algebra.Minus),
        ("GRAPH ?g { ?a <p> ?b }", pd.algebra.Graph),
        ("?a <p> ?b { ?b <q> ?c }", pd.algebra.Join),
        ("?a <p> ?b { SELECT ?b { ?b <q> ?c } }", pd.algebra.Join),
    ],
    ids=["triples", "filter", "optional", "minus", "graph", "group", "subselect"],
)
def test_an_exists_body_joins_no_empty_bgp(group, kind):
    """rdflib leaves a join to an empty BGP around each group of an EXISTS
    body: at its top, and under a FILTER, an OPTIONAL, a MINUS or a GRAPH.
    One empty solution joins every solution unchanged, so the body's block
    holds none of them: each group is its own block (vortex-rdflib#120)."""
    node = pd.algebra.block(_exists_body(group))
    assert isinstance(node, kind)
    assert all(not isinstance(b, pd.algebra.Bgp) or b.triples for b in _blocks(node))


def test_an_empty_exists_body_is_one_empty_solution():
    """``EXISTS {}`` is an empty BGP alone, which yields one empty solution:
    its block stays that BGP, joined to nothing (vortex-rdflib#120)."""
    node = pd.algebra.block(_exists_body(""))
    assert isinstance(node, pd.algebra.Bgp) and node.triples == ()


def test_an_optional_block_carries_its_condition():
    """An OPTIONAL's block carries its condition."""
    source = prepareQuery("SELECT * { ?a <p> ?b OPTIONAL { ?b <q> ?c FILTER(?c > 1) } }")
    node = pd.algebra.block(source.algebra.p.p)
    assert isinstance(node, pd.algebra.LeftJoin)
    assert node.expr is source.algebra.p.p.expr


def test_values_rows_are_tuples_in_variable_order():
    """A VALUES table's rows are tuples of its terms in ``vars`` order, an
    UNDEF unbound (``None``)."""
    node = _where("SELECT * { VALUES (?a ?b) { (1 2) (3 UNDEF) } }")
    assert isinstance(node, pd.algebra.Values)
    assert node.vars == (A, B)
    assert node.rows == ((Literal(1), Literal(2)), (Literal(3), None))
    assert node.nullable == {B}
