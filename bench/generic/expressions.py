"""Random expressions over terms of every kind, each asked in several forms
that mean the same.

An expression has one value, whichever clause computes it and wherever its
constant is bound. An engine that answers two forms of one expression
differently is wrong in one of them, and it takes no other engine to tell.

    python -m bench.generic.expressions 1 500

asks vortex-rdflib for the forms of seeds 1 to 500 and prints those whose
answers differ. ``--out expressions.jsonl`` writes them instead, for another
engine to ask: a JSON object a line, ``seed``, ``kept`` and ``value``, each a
set of queries with one answer by the name of the form, and beside the output
the data they read, ``expressions.nt``.
"""

import argparse
import json
import random
import tempfile
from collections import Counter
from pathlib import Path

from .patterns import XSD


def typed(lexical: str, datatype: str) -> str:
    return f'"{lexical}"^^<{XSD}{datatype}>'


#: Terms of every kind and datatype: as written in the data, in another
#: spelling of one value, out of their type's range, ill-typed.
TERMS = [
    '"abc"',
    '"Hello World"@en',
    '""',
    '"\u00df\u0130"',
    '"a b/c?d=e&f"',
    '"\U0001f600x"',
    *(typed(n, "integer") for n in ("7", "-7", "07", "2", "0", "abc")),
    typed("7", "byte"),
    typed("300", "byte"),
    *(typed(n, "decimal") for n in ("2.5", "-2.5", "-0.4", "3.50", "-0.0")),
    *(typed(n, "double") for n in ("2.5", "-2.5", "-0.4", "1e20", "INF", "-INF", "NaN")),
    *(typed(n, "float") for n in ("2.5", "0.1")),
    *(
        typed(at, "dateTime")
        for at in (
            "2020-03-04T05:06:07.89Z",
            "2020-03-04T05:06:07",
            "2020-03-04T05:06:07+05:30",
            "2020-03-04T05:06:07-05:00",
            "2020-03-04T05:06:07+00:00",
            "-0044-03-15T00:00:00Z",
            "2020-02-30T00:00:00Z",
            "2020-12-31T24:00:00",
            "12020-01-01T00:00:00",
        )
    ),
    *(typed(on, "date") for on in ("2020-03-04", "2020-03-04Z", "2020-13-04")),
    typed("05:06:07", "time"),
    typed("2020", "gYear"),
    typed("P1D", "duration"),
    typed("true", "boolean"),
    typed("TRUE", "boolean"),
    "<http://ex.org/a>",
    '"x"^^<http://ex.org/dt>',
    "_:b",
]

#: What an expression is written with besides its variables.
CONSTANTS = [
    "0",
    "1",
    "2",
    "7",
    "1.0",
    "2.5",
    "1e0",
    '""',
    '"a"',
    '"abc"',
    '"b"@en',
    "true",
    "false",
    "<http://ex.org/a>",
    typed("2.5", "float"),
    typed("INF", "double"),
    typed("NaN", "double"),
    typed("abc", "integer"),
    typed("2020-03-04T05:06:07Z", "dateTime"),
    typed("2020-03-04", "date"),
    typed("P1D", "dayTimeDuration"),
]

#: The functions of one operand, and of two.
ONE = """STR LANG DATATYPE IRI isIRI isBLANK isLITERAL isNUMERIC STRLEN UCASE LCASE
ENCODE_FOR_URI MD5 ABS CEIL FLOOR ROUND YEAR MONTH DAY HOURS MINUTES SECONDS TIMEZONE TZ
xsd:integer xsd:decimal xsd:float xsd:double xsd:string xsd:boolean xsd:dateTime""".split()
TWO = """STRSTARTS STRENDS CONTAINS STRBEFORE STRAFTER LANGMATCHES REGEX STRDT STRLANG
CONCAT COALESCE sameTerm""".split()
OPERATORS = "+ - * / = != < > <= >= && ||".split()

PREFIXES = f"PREFIX : <http://ex.org/> PREFIX xsd: <{XSD}> "


def statements() -> list[str]:
    """A subject for each term, its ``:v``, with another as its ``:w``."""
    lines = []
    for i, term in enumerate(TERMS):
        other = TERMS[(7 * i + 3) % len(TERMS)]
        lines.append(f"<http://ex.org/s{i}> <http://ex.org/v> {term} .\n")
        lines.append(f"<http://ex.org/s{i}> <http://ex.org/w> {other} .\n")
    return lines


def expression(draw: random.Random, depth: int, leaves: list[str]) -> str:
    """An expression of ``leaves``, at most ``depth`` operators deep."""
    if not depth or draw.random() < 0.15:
        return draw.choice(leaves)
    a, b, c = (expression(draw, depth - 1, leaves) for _ in range(3))
    shapes = {
        f"{draw.choice(ONE)}({a})": 35,
        f"{draw.choice(TWO)}({a}, {b})": 15,
        f"({a} {draw.choice(OPERATORS)} {b})": 35,
        f"(!({a}))": 5,
        f"IF({a}, {b}, {c})": 4,
        f"({a} IN ({b}, {c}))": 3,
        f"SUBSTR({a}, {b}, 2)": 3,
    }
    return draw.choices([*shapes], [*shapes.values()])[0]


def forms(seed: int) -> tuple[dict[str, str], dict[str, str]]:
    """The queries of ``seed``, the same at every run: those that keep the
    subjects an expression is true for, and those that answer its value for
    each, by the name of the form."""
    draw = random.Random(seed)
    constant, two = draw.choice(CONSTANTS), draw.random() < 0.4
    leaves = ["?v", "?v", "?c", draw.choice(CONSTANTS), *["?w", "?w"] * two]
    apart = ""
    while "?v" not in apart:
        apart = expression(draw, draw.choice([1, 2, 2, 3]), leaves)
    whole = apart.replace("?c", constant)
    rows = f"?s :v ?v{' ; :w ?w' if two else ''} ."
    table = f"VALUES ?c {{ {constant} }}"
    kept = {
        "filter": f"{{ {rows} FILTER({whole}) }}",
        "if": f"{{ {rows} FILTER(IF({whole}, true, false)) }}",
        "bind": f"{{ {rows} BIND({whole} AS ?x) FILTER(?x) }}",
        "exists": f"{{ ?s :v ?any FILTER EXISTS {{ {rows} FILTER({whole}) }} }}",
        "sorted": f"{{ {rows} FILTER({whole}) }} ORDER BY ?s",
        "values": f"{{ {table} {rows} FILTER({apart}) }}",
        "bound": f"{{ {rows} BIND({constant} AS ?c) FILTER({apart}) }}",
        "subselect": f"{{ {{ SELECT ?c {{ {table} }} }} {rows} FILTER({apart}) }}",
    }
    value = {
        "select": f"SELECT ?s ({whole} AS ?x) {{ {rows} }}",
        "distinct": f"SELECT DISTINCT ?s ({whole} AS ?x) {{ {rows} }}",
        "sorted": f"SELECT ?s ({whole} AS ?x) {{ {rows} }} ORDER BY ?s",
        "bind": f"SELECT ?s ?x {{ {rows} BIND({whole} AS ?x) }}",
        "values": f"SELECT ?s ?x {{ {table} {rows} BIND({apart} AS ?x) }}",
    }
    return (
        {form: f"{PREFIXES}SELECT ?s {text}" for form, text in kept.items()},
        {form: PREFIXES + text for form, text in value.items()},
    )


def answer(graph, text: str) -> Counter | str:
    """The solutions of ``text`` over an rdflib graph, each variable's term as
    N-Triples writes it, or the error that ended the query."""
    try:
        solutions = graph.query(text).bindings
    except Exception as error:  # noqa: BLE001 - a form that fails differs from one that does not
        return f"{type(error).__name__}: {error}"
    return Counter(
        tuple(sorted((name, term.n3()) for name, term in row.items())) for row in solutions
    )


def differing(graph, seed: int) -> dict[str, Counter | str]:
    """The answers of the forms of ``seed``, by their queries, where two that
    mean the same answer differently; none otherwise."""
    found: dict[str, Counter | str] = {}
    for texts in forms(seed):
        answers = {text: answer(graph, text) for text in texts.values()}
        first = next(iter(answers.values()))
        if any(other != first for other in answers.values()):
            found |= answers
    return found


def _shown(seed: int, answers: dict[str, Counter | str]) -> str:
    def size(found: Counter | str) -> str:
        return found if isinstance(found, str) else f"{found.total()} rows"

    return "\n".join(
        [f"seed {seed}", *(f"  {size(a)}: {t.removeprefix(PREFIXES)}" for t, a in answers.items())]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("first", type=int)
    parser.add_argument("count", type=int)
    parser.add_argument("--out", type=Path, help="write the queries and ask none")
    args = parser.parse_args(argv)
    seeds = range(args.first, args.first + args.count)
    if args.out:
        (args.out.parent / "expressions.nt").write_text("".join(statements()), encoding="utf-8")
        with open(args.out, "w", encoding="utf-8") as file:
            for seed in seeds:
                kept, value = forms(seed)
                file.write(json.dumps({"seed": seed, "kept": kept, "value": value}) + "\n")
        return 0

    from rdflib import Graph
    from vortex_rdf import serialize_rdf

    from vortex_rdflib import VortexRdflibStore

    with tempfile.TemporaryDirectory() as directory:
        data, path = Path(directory, "expressions.nt"), Path(directory, "expressions.vortex")
        data.write_text("".join(statements()), encoding="utf-8")
        serialize_rdf(str(data), str(path), layout="dictionary")
        graph, wrong = Graph(store=VortexRdflibStore(str(path))), 0
        for seed in seeds:
            if answers := differing(graph, seed):
                wrong += 1
                print(_shown(seed, answers))
    print(f"{args.count} expressions, {wrong} of several answers")
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
