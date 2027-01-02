"""Questions over the graphs of :mod:`.graphs`, each asked in several forms.

A query can be written in many ways that mean the same: another order of the
patterns, a FILTER or a constant, NOT EXISTS or MINUS, a path or its steps, a
sub-SELECT or none. ``questions.toml`` holds such forms side by side. Their
answers must be equal, which needs no reference to check, and their times
should be close: the slowest over the fastest tells how much of an engine's
speed depends on how a query is written.

    python -m bench.generic.questions questions.json

writes them for another engine, prefixes included, as
``{graph: {question: {form: query}}}``.
"""

import json
import sys
import tomllib
from pathlib import Path

#: The queries by graph, question and form.
type Questions = dict[str, dict[str, dict[str, str]]]


def questions() -> Questions:
    with open(Path(__file__).with_name("questions.toml"), "rb") as file:
        graphs = tomllib.load(file)
    return {
        graph: {
            question: {form: table["prefixes"] + query for form, query in forms.items()}
            for question, forms in table["questions"].items()
        }
        for graph, table in graphs.items()
    }


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(questions(), indent=1), encoding="utf-8")
