"""A (NOT) EXISTS or MINUS body solved whole gives its keys from its columns
(vortex-rdflib#116): a columnar body's keys are its shared columns' distinct
codes, read by the native kernel for one shared variable and by a zip of the
columns for several, not one row tuple and one key tuple per solution. A body
with row predicates still to apply, or a streamed or row body, is read as
rows. The answer is rdflib's either way."""

import pytest
from rdflib import Graph
from tests.support import both_ways, store_file
from vortex_rdf import U64Column

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.pushdown import relation
from vortex_rdflib.pushdown.relation import Relation

EX = "http://ex.org/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
PREFIX = f"PREFIX ex: <{EX}>\n"

#: BSBM BI Q7's NOT EXISTS: the products no vendor in the US offers.
_NO_US_OFFER = """SELECT ?product WHERE {
  ?product a ex:Product .
  FILTER NOT EXISTS {
    ?offer ex:product ?product ; ex:vendor ?vendor .
    ?vendor ex:country ex:US .
  }
}"""


def _offers_graph(tmp_path, in_memory: bool) -> Graph:
    """300 products, each with a maker, and 3,000 offers of them by 20
    vendors, a fifth of them in the US: product ``p``'s ten offers are all by
    vendor ``7p mod 20``, in the US where ``p`` is a multiple of 4, and by
    its maker where ``p`` is a multiple of 10."""
    lines = []
    for p in range(300):
        lines.append(f"<{EX}p{p}> <{RDF_TYPE}> <{EX}Product> .\n")
        lines.append(f"<{EX}p{p}> <{EX}maker> <{EX}v{p % 20}> .\n")
    for v in range(20):
        lines.append(f"<{EX}v{v}> <{EX}country> <{EX}{'US' if v % 4 == 0 else 'DE'}> .\n")
    for k in range(3000):
        lines.append(f"<{EX}o{k}> <{EX}product> <{EX}p{k % 300}> .\n")
        lines.append(f"<{EX}o{k}> <{EX}vendor> <{EX}v{(7 * k) % 20}> .\n")
    path = store_file(tmp_path, lines, "offers")
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _zipped(monkeypatch) -> list:
    """The schema of each columnar relation read as rows, as it is read."""
    read: list = []
    original = relation._code_rows

    def spy(rel):
        if rel.cols is not None:
            read.append(rel.schema)
        return original(rel)

    monkeypatch.setattr(relation, "_code_rows", spy)
    return read


def _body_read(read: list, variable: str) -> bool:
    """Whether a relation read as rows binds the body's ``variable``."""
    return any(variable in {str(v) for v in schema} for schema in read)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("kind, kept", [("NOT EXISTS", 225), ("EXISTS", 75)])
def test_an_exists_body_gives_its_keys_from_its_columns(
    tmp_path, monkeypatch, in_memory, kind, kept
):
    """BSBM BI Q7's shape: the body (each offer by a US vendor, with its
    product) is solved once, as columns, and its ``?product`` codes are
    read from its column, not from one row per offer. The products kept
    are rdflib's."""
    graph = _offers_graph(tmp_path, in_memory)
    sparql = PREFIX + _NO_US_OFFER.replace("NOT EXISTS", kind)
    read = _zipped(monkeypatch)
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == kept
    assert not _body_read(read, "offer")


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_an_exists_body_keys_several_variables_from_its_columns(tmp_path, monkeypatch, in_memory):
    """A body sharing two variables with the rows (the product and its
    maker) gives its keys as pairs, zipped from its two columns: the
    products their maker does not offer are rdflib's."""
    graph = _offers_graph(tmp_path, in_memory)
    sparql = (
        PREFIX
        + """SELECT ?product WHERE {
      ?product ex:maker ?vendor .
      FILTER NOT EXISTS { ?offer ex:product ?product ; ex:vendor ?vendor }
    }"""
    )
    read = _zipped(monkeypatch)
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 270
    assert not _body_read(read, "offer")


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_minus_body_gives_its_keys_from_its_columns(tmp_path, monkeypatch, in_memory):
    """MINUS's right side, solved whole as columns, gives the keys of the
    anti-join from its column: the products no US vendor offers are
    rdflib's."""
    graph = _offers_graph(tmp_path, in_memory)
    sparql = (
        PREFIX
        + """SELECT ?product WHERE {
      ?product a ex:Product .
      MINUS { ?offer ex:product ?product ; ex:vendor ?vendor . ?vendor ex:country ex:US }
    }"""
    )
    read = _zipped(monkeypatch)
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 225
    assert not _body_read(read, "offer")


def _columns(*columns: list) -> tuple:
    """Each list of codes as a u64 view, as a matched pattern's columns."""
    return tuple(memoryview(U64Column(codes)).cast("Q") for codes in columns)


def _rows_keys(rel: Relation, positions: list) -> set:
    """The keys of ``rel``'s rows, as a body's rows give them: each row's
    code at the one position of ``positions``, the tuple of its codes at
    several."""
    rows = list(relation._code_rows(rel))
    if len(positions) == 1:
        return {row[positions[0]] for row in rows}
    return {tuple(row[i] for i in positions) for row in rows}


@pytest.mark.parametrize("positions", [[0], [2], [0, 2], [2, 1, 0]])
@pytest.mark.parametrize("body", ["columns", "columns with a predicate", "rows", "pieces"])
def test_key_sets_are_the_rows_keys(positions, body):
    """The keys of a body are its rows' codes at the one shared position,
    or the tuples of their codes at several (as ``relation._join``'s keys
    are), whichever way the body holds them: columns (one read from the
    native kernel, several zipped), columns with a row predicate still to
    apply, rows, or streamed pieces."""
    a, b, c = [5, 3, 5, 9, 3, 5], [1, 1, 2, 2, 3, 3], [7, 7, 7, 8, 8, 9]
    schema = ("a", "b", "c")

    def made() -> Relation:
        if body == "rows":
            return Relation.from_rows(schema, list(zip(a, b, c, strict=True)))
        if body == "pieces":
            pieces = iter([_columns(a[:4], b[:4], c[:4]), _columns(a[4:], b[4:], c[4:])])
            return Relation(schema, None, None, 0, pieces=pieces)
        rel = Relation.from_cols(schema, _columns(a, b, c))
        if body == "columns with a predicate":
            rel.preds = (lambda row: row[1] != 2,)
        return rel

    assert relation._key_set(made(), positions) == _rows_keys(made(), positions)
