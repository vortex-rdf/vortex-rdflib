"""Time every form of every question over a store, and compare the forms.

    python -m bench.generic.run wiki 60

makes the graph ``wiki`` at scale 60 (:mod:`.graphs`) and its store, both kept
in ``--data``, and prints the questions whose slowest form takes ``--ratio``
(3) times the fastest or more, the widest first, and every question whose
forms answer differently, which is an error whatever the times. A form is
timed as the best of ``--rounds`` runs, query text to last row, and given up
after ``--limit`` seconds. ``--first N`` asks each query for its first N rows
alone (``LIMIT``): a form whose time stays close to the whole answer's doesn't
stop early. The store is read from its file unless ``--in-memory``, and has
the secondary index ``--index`` names.
"""

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from ..bsbm.execute import QueryTimeout, answer_digest, deadline, run_instance
from . import graphs
from .questions import questions

#: The secondary indexes a store may be built with, by what ``--index`` calls them.
INDEXES = {"none": [], "copy": ["secondary-by-copy"], "reference": ["secondary-by-reference"]}


@dataclass(frozen=True)
class Timing:
    """A form's best time in seconds, or ``None`` where it ran over the
    limit, and its answer: how many rows, and their digest."""

    seconds: float | None
    rows: int | None = None
    digest: str | None = None


def built(directory: Path, graph: str, scale: float, index: str) -> Path:
    """The store of ``graph`` at ``scale`` with ``index``, made unless
    ``directory`` holds it."""
    from vortex_rdf import serialize_rdf

    def made(name: str, make) -> Path:
        path, partial = directory / name, directory / f"partial-{name}"
        if not path.exists():
            make(partial)
            partial.rename(path)
        return path

    directory.mkdir(parents=True, exist_ok=True)
    name = f"{graph}-{scale:g}"
    suffix = "nq" if graph == "prov" else "nt"
    data = made(f"{name}.{suffix}", lambda path: graphs.write(graph, scale, path))
    return made(
        f"{name}-{index}.vortex",
        lambda path: serialize_rdf(
            str(data), str(path), layout="dictionary", indexes=INDEXES[index]
        ),
    )


def timed(graph, text: str, rounds: int, limit: float) -> Timing:
    """The best of ``rounds`` runs of ``text``, fewer where one takes long."""
    best: float | None = None
    rows: list = []
    for _ in range(rounds):
        try:
            with deadline(limit):
                rows, prepare_ns, evaluate_ns = run_instance(graph, text)
        except QueryTimeout:
            return Timing(None)
        seconds = ((prepare_ns or 0) + evaluate_ns) / 1e9
        best = seconds if best is None else min(best, seconds)
        if seconds > limit / 4:
            break
    return Timing(best, len(rows), answer_digest(rows))


def limited(forms: dict[str, str], rows: int) -> dict[str, str]:
    """The forms that take a ``LIMIT`` at their end, each with one of
    ``rows``: not those that have one or end in a VALUES table."""
    return {
        form: f"{text} LIMIT {rows}"
        for form, text in forms.items()
        if not re.search(r"\bLIMIT\b|\}\s*VALUES\b[^}]*\}\s*$", text)
    }


def ratio(forms: dict[str, Timing], limit: float) -> float:
    """The slowest form's time over the fastest's, one over the limit
    counted as the limit."""
    times = [limit if timing.seconds is None else timing.seconds for timing in forms.values()]
    return max(times) / min(times)


def agree(forms: dict[str, Timing]) -> bool:
    """Whether the forms that ended have one answer."""
    return len({timing.digest for timing in forms.values() if timing.digest is not None}) <= 1


def _shown(question: str, forms: dict[str, Timing], limit: float, wrong: bool) -> str:
    def time(timing: Timing) -> str:
        over = timing.seconds is None
        return f"> {limit:g} s" if over else f"{timing.seconds * 1e3:.1f} ms, {timing.rows} rows"

    ordered = sorted(forms, key=lambda form: forms[form].seconds or limit)
    lines = [f"  {form:24s} {time(forms[form])}" for form in ordered]
    note = "   ANSWERS DIFFER" if wrong else ""
    return "\n".join([f"{question}: {ratio(forms, limit):.1f} times{note}", *lines])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    asked = questions()
    parser.add_argument("graph", choices=asked)
    parser.add_argument("scale", type=float)
    parser.add_argument("--data", type=Path, default=Path("bench/generic-data"), metavar="DIR")
    parser.add_argument("--index", choices=INDEXES, default="copy")
    parser.add_argument("--in-memory", action="store_true")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--limit", type=float, default=12.0, metavar="SECONDS")
    parser.add_argument("--first", type=int, metavar="ROWS")
    parser.add_argument("--only", default="", metavar="REGEX", help="the questions to ask")
    parser.add_argument("--ratio", type=float, default=3.0)
    parser.add_argument("--json", metavar="OUT", help="write every timing")
    args = parser.parse_args(argv)

    from rdflib import Dataset, Graph

    from vortex_rdflib import VortexRdflibStore

    path = built(args.data, args.graph, args.scale, args.index)
    store = VortexRdflibStore(str(path), in_memory=args.in_memory)
    graph = Dataset(store=store) if args.graph == "prov" else Graph(store=store)
    found: dict[str, dict[str, Timing]] = {}
    for question, forms in asked[args.graph].items():
        if not re.search(args.only, question):
            continue
        if args.first is not None:
            forms = limited(forms, args.first)
        found[question] = {
            form: timed(graph, text, args.rounds, args.limit) for form, text in forms.items()
        }
    found = {question: forms for question, forms in found.items() if forms}
    if args.json:
        with open(args.json, "w", encoding="utf-8") as file:
            answers = {q: {f: asdict(t) for f, t in forms.items()} for q, forms in found.items()}
            json.dump(answers, file, indent=1)
    # Which rows come first is the engine's choice, so only whole answers compare.
    wrong = [] if args.first is not None else [q for q, forms in found.items() if not agree(forms)]
    wide = [q for q, forms in found.items() if ratio(forms, args.limit) >= args.ratio]
    for question in sorted({*wrong, *wide}, key=lambda q: -ratio(found[q], args.limit)):
        print(_shown(question, found[question], args.limit, question in wrong))
    print(
        f"{len(found)} questions, {len(wide)} of {args.ratio:g} times or more, {len(wrong)} wrong"
    )
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
