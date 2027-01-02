"""Random group patterns over a tiny graph, with the answers Oxigraph gives.

Patterns nobody would think of: OPTIONAL, MINUS, UNION, VALUES, BIND,
sub-SELECT, GRAPH and (NOT) EXISTS nested in one another, over seven nodes and
four predicates. Oxigraph passes the W3C SPARQL test suite, so an answer that
differs from its own is most likely wrong; an engine that shares its parser
or its optimiser needs another reference.

    python -m bench.generic.patterns 1 2000 patterns.jsonl [--paths]

writes the queries of seeds 1 to 2000, a JSON object a line: ``seed``,
``data`` (the file it reads, ``patterns.nt`` or ``patterns.nq``, written
beside the output), ``query``, ``variables`` and ``rows``, a bag of N-Triples
terms with ``null`` for unbound and ``_:`` for any blank node. Two of three
queries find nothing; only every fifth of those is written. ``--paths`` mixes
property paths in. Oxigraph is ``pip install pyoxigraph``.
"""

import argparse
import json
import random
from collections.abc import Iterator
from pathlib import Path

import pyoxigraph as ox

BASE = "http://pattern.example/"
XSD = "http://www.w3.org/2001/XMLSchema#"
PREDICATES = [f"<{BASE}p{k}>" for k in range(4)]
VARIABLES = ["?a", "?b", "?c", "?d"]
#: The answer of a COUNT over no rows.
ZERO = f'"0"^^<{XSD}integer>'


def triples() -> list[tuple[str, str, str]]:
    """Seven nodes, two of them blank, linked by the first two predicates and
    described by numbers under the others, equal ones of two datatypes among
    them."""
    draw = random.Random(99)
    nodes = [f"<{BASE}n{k}>" for k in range(5)] + ["_:b0", "_:b1"]
    numbers = [f'"{k}"^^<{XSD}integer>' for k in (1, 2, 3)]
    numbers += [f'"{k}"^^<{XSD}decimal>' for k in ("2.0", "1.5")]
    found = set()
    for node in nodes:
        for predicate in PREDICATES:
            for _ in range(draw.choice([0, 2, 3, 3])):
                values = nodes if predicate in PREDICATES[:2] else numbers
                found.add((node, predicate, draw.choice(values)))
    return sorted(found)


def write_data(directory: Path) -> None:
    """``patterns.nt``, and ``patterns.nq`` with the same triples spread over
    the default graph and two named ones, some in two of them."""
    draw = random.Random(5)
    one, two = f"<{BASE}g1>", f"<{BASE}g2>"
    homes = [("",), (one,), (two,), ("", one), (one, two)]
    data = triples()
    (directory / "patterns.nt").write_text("".join(" ".join(t) + " .\n" for t in data))
    with open(directory / "patterns.nq", "w", encoding="utf-8") as file:
        for triple in data:
            for graph in draw.choice(homes):
                file.write(" ".join((*triple, graph)).rstrip() + " .\n")


class Patterns:
    """One query's pattern, drawn part by part."""

    def __init__(self, draw: random.Random, graphs: bool, paths: bool) -> None:
        self.draw = draw
        self.graphs = graphs
        self.paths = paths
        self._extra = 0

    def _new_variable(self) -> str:
        self._extra += 1
        return f"?e{self._extra}"

    def _variable(self) -> str:
        return self.draw.choices(VARIABLES, [3, 3, 3, 1])[0]

    def _name(self) -> str:
        """One of the five nodes with an IRI, or one the data lacks."""
        return f"<{BASE}n{self.draw.randrange(6)}>"

    def _predicate(self) -> str:
        draw = self.draw
        if self.paths and draw.random() < 0.3:
            one, other = draw.sample(PREDICATES, 2)
            forms = [f"{one}/{other}", f"^{one}", f"({one}|{other})", f"^{one}/{other}"]
            forms += [f"!({one}|{other})", f"{PREDICATES[0]}*", f"{PREDICATES[1]}+"]
            return draw.choice([*forms, f"({PREDICATES[0]}|{PREDICATES[1]})?"])
        return draw.choice(PREDICATES) if draw.random() < 0.9 else draw.choice(["?p", "?d"])

    def _triple(self) -> str:
        draw = self.draw
        subject = self._variable() if draw.random() < 0.93 else self._name()
        predicate = self._predicate()
        if draw.random() < 0.07:
            value = draw.choice([self._name(), "1", "2"])
        elif predicate in PREDICATES[2:] and draw.random() < 0.8:
            value = "?d"  # a number: mostly in a variable of its own, so that joins find rows
        else:
            value = self._variable()
        return f"{subject} {predicate} {value} ."

    def _triples(self) -> str:
        return " ".join(self._triple() for _ in range(self.draw.choice([1, 1, 1, 2, 2, 3])))

    def _condition(self, depth: int) -> str:
        draw, one, other = self.draw, self._variable(), self._variable()
        simple = [
            f"{one} = {other}",
            f"{one} != {other}",
            f"(isNUMERIC({one}) && {one} > 1)",
            f"BOUND({one})",
            f"!BOUND({one})",
            f"isIRI({one})",
            f"{one} IN ({self._name()}, {self._name()}, 1)",
            f"{one} = {self._name()}",
            f"sameTerm({one}, {other})",
        ]
        if not depth or draw.random() < 0.7:
            return draw.choice(simple)
        if draw.random() < 0.25:
            sign = draw.choice(["||", "&&"])
            return f"({self._condition(depth - 1)} {sign} {self._condition(depth - 1)})"
        return f"{draw.choice(['EXISTS', 'NOT EXISTS'])} {self.group(depth - 1, [1, 1, 2])}"

    def _values(self) -> str:
        draw = self.draw
        names = draw.sample(VARIABLES, draw.choice([1, 1, 2]))

        def cell() -> str:
            return draw.choice(["UNDEF", *[self._name()] * 5, "1", "2"])

        rows = [" ".join(cell() for _ in names) for _ in range(draw.randint(1, 3))]
        return f"VALUES ({' '.join(names)}) {{ {' '.join(f'({row})' for row in rows)} }}"

    def _bind(self) -> str:
        source = self._variable()
        value = self.draw.choice([source, f"STR({source})", self._name(), f"{source} + 1"])
        return f"BIND({value} AS {self._new_variable()})"

    def _subselect(self, depth: int) -> str:
        draw = self.draw
        names, where = draw.sample(VARIABLES, draw.choice([1, 2])), self.group(depth)
        if draw.random() < 0.4:
            count = f"(COUNT(*) AS {self._new_variable()})"
            return f"{{ SELECT {names[0]} {count} WHERE {where} GROUP BY {names[0]} }}"
        return f"{{ SELECT {draw.choice(['', 'DISTINCT '])}{' '.join(names)} WHERE {where} }}"

    def _part(self, depth: int) -> str:
        draw = self.draw
        if not depth:
            return self._triples()
        kinds = ["triples", "optional", "minus", "union", "braces", "values", "bind", "select"]
        weights = [38, 14, 10, 12, 5, 7, 4, 5]
        [kind] = draw.choices([*kinds, "graph"], [*weights, 5 if self.graphs else 0])
        match kind:
            case "triples":
                return self._triples()
            case "optional":
                return f"OPTIONAL {self.group(depth - 1)}"
            case "minus":
                return f"MINUS {self.group(depth - 1)}"
            case "union":
                return f"{self.group(depth - 1)} UNION {self.group(depth - 1)}"
            case "values":
                return self._values()
            case "bind":
                return self._bind()
            case "select":
                return self._subselect(depth - 1)
            case "graph":
                return f"GRAPH {draw.choice(['?g', '?g', f'<{BASE}g1>'])} {self.group(depth - 1)}"
        return self.group(depth - 1)

    def group(self, depth: int, sizes: tuple | list = (1, 2, 2, 3)) -> str:
        draw = self.draw
        parts = [self._part(depth) for _ in range(draw.choice(sizes))]
        if draw.random() < 0.37:
            parts.insert(draw.randint(0, len(parts)), f"FILTER({self._condition(depth)})")
        return f"{{ {' '.join(parts)} }}"


def query(seed: int, paths: bool = False) -> tuple[str, str]:
    """The data file and the query of ``seed``, the same at every run. Every
    third reads the named graphs."""
    draw = random.Random(seed)
    graphs = seed % 3 == 0
    pattern = Patterns(draw, graphs, paths).group(draw.choice([2, 3]))
    every = " ".join([*VARIABLES, *["?g"] * graphs])
    heads = [every, every, f"DISTINCT {every}", "(COUNT(*) AS ?n)", "(COUNT(DISTINCT ?b) AS ?n)"]
    head = draw.choice([*heads, "?a (COUNT(*) AS ?n)"])
    tail = " GROUP BY ?a" if head.startswith("?a (") else ""
    return f"patterns.{'nq' if graphs else 'nt'}", f"SELECT {head} WHERE {pattern}{tail}"


def answer(store: ox.Store, text: str) -> tuple[list[str], list[list[str | None]]]:
    """The variables and the rows Oxigraph answers ``text`` with, sorted."""
    solutions = store.query(text)
    assert isinstance(solutions, ox.QuerySolutions)
    names = [variable.value for variable in solutions.variables]

    def spelled(term) -> str | None:
        return "_:" if isinstance(term, ox.BlankNode) else None if term is None else str(term)

    rows = [[spelled(row[name]) for name in names] for row in solutions]
    return names, sorted(rows, key=lambda row: [(term is not None, term) for term in row])


def answered(first: int, count: int, directory: Path, paths: bool) -> Iterator[dict[str, object]]:
    """The queries of ``count`` seeds from ``first`` on with their answers,
    over the data of ``directory`` (:func:`write_data`): each that finds
    something, and every fifth of the others."""
    stores = {}
    for name, kind in (
        ("patterns.nt", ox.RdfFormat.N_TRIPLES),
        ("patterns.nq", ox.RdfFormat.N_QUADS),
    ):
        stores[name] = ox.Store()
        stores[name].load(path=str(directory / name), format=kind)
    for seed in range(first, first + count):
        data, text = query(seed, paths)
        names, rows = answer(stores[data], text)
        if rows not in ([], [[ZERO]]) or seed % 5 == 0:
            yield {"seed": seed, "data": data, "query": text, "variables": names, "rows": rows}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("first", type=int)
    parser.add_argument("count", type=int)
    parser.add_argument("out", type=Path)
    parser.add_argument("--paths", action="store_true")
    args = parser.parse_args(argv)
    write_data(args.out.parent)
    with open(args.out, "w", encoding="utf-8") as file:
        for record in answered(args.first, args.count, args.out.parent, args.paths):
            file.write(json.dumps(record) + "\n")


if __name__ == "__main__":
    main()
