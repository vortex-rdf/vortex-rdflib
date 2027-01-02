"""Seven knowledge graphs that look like neither BSBM nor WatDiv.

A rule or a setting found by profiling a benchmark can fit that benchmark
alone. These graphs differ from both, and from one another, in what a
dictionary, an index and a planner meet; each maker's docstring says how.

    python -m bench.generic.graphs wiki 1 wiki.nt

writes one: the same bytes at every run. Scale 1 is 10,000 to 15,000
statements, for checking answers, and scale 60 is 600,000 to 850,000, for
timing. ``prov`` has named graphs and is written as N-Quads, the others as
N-Triples.
"""

import argparse
import random
from collections.abc import Callable, Iterator
from pathlib import Path

XSD = "http://www.w3.org/2001/XMLSchema#"
SKOS = "http://www.w3.org/2004/02/skos/core#"
WKT = "http://www.opengis.net/ont/geosparql#wktLiteral"
TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
LABEL = "<http://www.w3.org/2000/01/rdf-schema#label>"
SUBCLASS = "<http://www.w3.org/2000/01/rdf-schema#subClassOf>"

WORDS = {
    "en": "river stone amber night falcon garden copper winter maple signal harbor violet cedar "
    "orbit lantern meadow thunder glass ember raven",
    "de": "straße über größe fluß nacht garten",
    "fr": "forêt étoile rivière été château",
    "es": "año niño montaña corazón",
    "ja": "東京 山 川 空 海",
    "nl": "straat water licht tuin",
}

#: A statement's terms as N-Triples spells them: subject, predicate, object
#: and, in a named graph, its name.
type Statement = tuple[str, str, str] | tuple[str, str, str, str]


def typed(value: object, datatype: str) -> str:
    return f'"{value}"^^<{XSD}{datatype}>'


def tagged(text: str, language: str) -> str:
    return f'"{text}"@{language}'


class Draw(random.Random):
    """A graph's random numbers, the same at every run: its name seeds them."""

    def skewed(self, n: int) -> int:
        """A number below ``n``, a low one far more often: half the draws are
        below the square root of ``n``."""
        return int(n ** self.random()) - 1

    def several(self, n: int, least: int, most: int) -> list[int]:
        """``least`` to ``most`` skewed numbers below ``n``, without repeats."""
        return sorted({self.skewed(n) for _ in range(self.randint(least, most))})

    def text(self, words: int, language: str = "en") -> str:
        return " ".join(self.choice(WORDS[language].split()) for _ in range(words))

    def day(self, first: int, last: int) -> str:
        """A date in the years ``first`` to ``last``."""
        return f"{self.randint(first, last)}-{self.randint(1, 12):02d}-{self.randint(1, 28):02d}"

    def moment(self, first: int, last: int) -> str:
        """A time in UTC in the years ``first`` to ``last``."""
        clock = f"{self.randrange(24):02d}:{self.randrange(60):02d}:{self.randrange(60):02d}"
        return f"{self.day(first, last)}T{clock}Z"


def wiki(draw: Draw, scale: float) -> Iterator[Statement]:
    """Opaque ids and 800 predicates; a few classes and items that hold most
    of the links; statement nodes with qualifiers; labels in six languages;
    numbers with a sign and values of a datatype SPARQL doesn't know."""

    def item(number: int) -> str:
        return f"<http://w.example/entity/Q{number}>"

    def prop(number: int, kind: str = "direct/") -> str:
        return f"<http://w.example/prop/{kind}P{number}>"

    # Items start at 300, after the classes and the occupations.
    first, count = 300, int(1000 * scale)
    places = min(200, count)
    for c in range(10, 210):
        parent = draw.randrange(10, max(11, c - 5)) if c > 15 else 10
        yield item(c), prop(279), item(parent)
        yield item(c), LABEL, tagged(f"class {draw.text(1)} {c}", "en")
    for i in range(first, first + count):
        this, human = item(i), draw.random() < 0.4
        yield this, prop(31), item(10 if human else 11 + draw.skewed(199))
        yield this, LABEL, tagged(f"{draw.text(2)} {i}", "en")
        for language, share in (("de", 0.6), ("fr", 0.5), ("es", 0.3), ("ja", 0.1), ("nl", 0.2)):
            if draw.random() < share:
                yield this, LABEL, tagged(f"{draw.text(2, language)} {i}", language)
        for _ in range(draw.skewed(4)):
            yield this, f"<{SKOS}altLabel>", tagged(draw.text(2), "en")
        if human:
            born = draw.randint(1700, 2005)
            yield this, prop(569), typed(f"{draw.day(born, born)}T00:00:00Z", "dateTime")
            yield this, prop(27), item(first + draw.skewed(places))
            if born < 1930 or draw.random() < 0.1:
                died = min(2024, born + draw.randint(20, 95))
                yield this, prop(570), typed(f"{draw.day(died, died)}T00:00:00Z", "dateTime")
            for occupation in draw.several(150, 1, 3):
                yield this, prop(106), item(20 + occupation)
            yield this, prop(21), item(draw.choice([11, 12]))
            if draw.random() < 0.3:
                yield this, prop(2048), typed(f"+{draw.randint(140, 210)}", "decimal")
        elif draw.random() < 0.3:
            yield this, prop(17), item(first + draw.skewed(places))
            point = f"Point({draw.uniform(-180, 180):.4f} {draw.uniform(-90, 90):.4f})"
            yield this, prop(625), f'"{point}"^^<{WKT}>'
            for k in range(draw.randint(1, 4)):
                statement = f"<http://w.example/statement/Q{i}-{k}>"
                people = typed(f"+{int(10 ** draw.uniform(2, 7))}", "decimal")
                rank = draw.choice(["normal", "normal", "preferred", "deprecated"])
                year = typed(f"{draw.randint(1950, 2024)}-01-01T00:00:00Z", "dateTime")
                yield this, prop(1082, ""), statement
                yield statement, prop(1082, "statement/"), people
                yield statement, prop(585, "qualifier/"), year
                yield statement, "<http://w.example/rank>", f"<http://w.example/rank/{rank}>"
        for p in draw.several(800, 2, 9):
            # A predicate's values are of one kind: 7 of 10 link items.
            match p * 7919 % 10:
                case 7:
                    value = f'"ID{draw.randrange(10**7)}"'
                case 8:
                    value = typed(f"{draw.uniform(-1e4, 1e4):.2f}", "decimal")
                case 9:
                    value = typed(draw.moment(1990, 2024), "dateTime")
                case _:
                    value = item(first + draw.skewed(count))
            yield this, prop(3000 + p), value


def uni(draw: Draw, scale: float) -> Iterator[Statement]:
    """A hierarchy of classes, departments of one size, and joins that close
    a cycle: a student who takes a course of their advisor."""

    def term(name: str) -> str:
        return f"<http://uni.example/onto#{name}>"

    def node(name: str) -> str:
        return f"<http://uni.example/{name}>"

    ranks = (
        ("FullProfessor", 8),
        ("AssociateProfessor", 12),
        ("AssistantProfessor", 9),
        ("Lecturer", 6),
    )
    for rank, _ in ranks:
        yield term(rank), SUBCLASS, term("Faculty" if rank == "Lecturer" else "Professor")
    for name, parent in (
        ("Professor", "Faculty"),
        ("Faculty", "Person"),
        ("Student", "Person"),
        ("Undergraduate", "Student"),
        ("Graduate", "Student"),
    ):
        yield term(name), SUBCLASS, term(parent)
    departments = max(2, int(3 * scale))
    universities = departments // 15 + 1
    for d in range(departments):
        department = node(f"d{d}")
        yield department, TYPE, term("Department")
        yield department, term("subOrganizationOf"), node(f"u{d % universities}")
        yield department, term("name"), f'"Department {d}"'
        staff = [(rank, f"f{k}-{j}") for k, (rank, many) in enumerate(ranks) for j in range(many)]
        for rank, name in staff:
            person = node(f"d{d}/{name}")
            yield person, TYPE, term(rank)
            yield person, term("worksFor"), department
            yield person, term("name"), f'"{draw.text(2).title()}"'
            yield person, term("email"), f'"{name}@d{d}.uni.example"'
            yield person, term("degreeFrom"), node(f"u{draw.randrange(universities)}")
            yield person, term("salary"), typed(draw.randint(30000, 160000), "integer")
        people = [node(f"d{d}/{name}") for _, name in staff]
        yield people[0], term("headOf"), department
        courses = [node(f"d{d}/c{j}") for j in range(50)]
        for course in courses:
            yield course, TYPE, term("Course")
            yield course, term("credits"), typed(draw.choice([2, 4, 6]), "integer")
            yield draw.choice(people), term("teacherOf"), course
        for j in range(330):
            student, graduate = node(f"d{d}/s{j}"), j % 4 == 0
            yield student, TYPE, term("Graduate" if graduate else "Undergraduate")
            yield student, term("memberOf"), department
            yield student, term("name"), f'"{draw.text(2).title()}"'
            for course in draw.sample(courses, draw.randint(2, 4)):
                yield student, term("takesCourse"), course
            if graduate or draw.random() < 0.2:
                yield student, term("advisor"), draw.choice(people)
            yield student, term("gpa"), typed(f"{draw.uniform(1, 4):.1f}", "double")
        for j in range(120):
            publication = node(f"d{d}/p{j}")
            yield publication, TYPE, term("Publication")
            yield publication, term("year"), typed(draw.randint(1985, 2025), "gYear")
            for author in draw.sample(people, draw.randint(1, 3)):
                yield publication, term("author"), author


def docs(draw: Draw, scale: float) -> Iterator[Statement]:
    """Blank nodes for people, a few of whom write most documents; citations,
    which only point back; years as integers; an abstract that one document in
    a hundred has."""

    def term(name: str) -> str:
        return f"<http://docs.example/terms/{name}>"

    def document(number: int) -> str:
        return f"<http://docs.example/doc/{number}>"

    def journal(number: int) -> str:
        return f"<http://docs.example/journal/{number}>"

    count, people = int(1100 * scale), max(20, int(450 * scale))
    journals = max(3, count // 80)
    for p in range(people):
        yield f"_:p{p}", TYPE, term("Person")
        yield f"_:p{p}", term("name"), f'"{draw.text(1).title()} {draw.text(1).title()} {p}"'
    for j in range(journals):
        yield journal(j), TYPE, term("Journal")
        yield journal(j), term("title"), f'"Journal {j} (1940)"'
        yield journal(j), term("issued"), typed(1940 + j % 85, "integer")
    for i in range(count):
        this = document(i)
        kind = draw.choices(["Article", "Inproceedings", "Thesis"], [5, 4, 1])[0]
        yield this, TYPE, term(kind)
        yield this, term("title"), f'"{draw.text(6).capitalize()}"'
        # More documents in later years.
        yield this, term("issued"), typed(1940 + int(85 * draw.random() ** 0.4), "integer")
        for p in draw.several(people, 1, 4):
            yield this, term("creator"), f"_:p{p}"
        if kind == "Article":
            yield this, term("journal"), journal(draw.randrange(journals))
        if draw.random() < 0.8:
            yield this, term("pages"), typed(draw.randint(1, 40), "integer")
        if draw.random() < 0.01:
            yield this, term("abstract"), f'"{draw.text(150)}"'
        cited = draw.skewed(12)
        if i:
            for c in draw.several(i, cited, cited):
                yield this, term("cites"), document(c)
        if draw.random() < 0.3:
            yield this, term("seeAlso"), f"<http://elsewhere.example/{i}.html>"


def sensors(draw: Draw, scale: float) -> Iterator[Statement]:
    """Few predicates and nearly every literal used once: times in the order
    of the data, and doubles; sensors with hundreds of readings each."""

    def term(name: str) -> str:
        return f"<http://iot.example/{name}>"

    properties = ["temperature", "humidity", "pressure", "co2"]
    readings, devices = int(2900 * scale), max(8, int(10 * scale**0.5))
    rooms = max(3, devices // 4)
    for s in range(devices):
        sensor = term(f"sensor/{s}")
        yield sensor, TYPE, term("Sensor")
        yield sensor, term("locatedIn"), f"_:room{s % rooms}"
        yield sensor, term("observes"), term(properties[s % 4])
        yield sensor, term("serial"), f'"SN-{s:05d}"'
    for r in range(rooms):
        yield f"_:room{r}", term("floor"), typed(r % 7, "integer")
        yield f"_:room{r}", LABEL, tagged(f"Room {r}", "en")
    for i in range(readings):
        this, sensor = term(f"obs/{i}"), draw.randrange(devices)
        # Evenly over 336 days, 12 months of 28.
        second = i * 336 * 86400 // readings
        day, clock = divmod(second, 86400)
        date = f"2026-{day // 28 + 1:02d}-{day % 28 + 1:02d}"
        time = f"{clock // 3600:02d}:{clock // 60 % 60:02d}:{clock % 60:02d}"
        yield this, TYPE, term("Observation")
        yield this, term("madeBy"), term(f"sensor/{sensor}")
        yield this, term("time"), typed(f"{date}T{time}Z", "dateTime")
        yield this, term("value"), typed(f"{draw.gauss(20 + sensor % 4 * 100, 5):.3f}", "double")
        if draw.random() < 0.02:
            yield this, term("flag"), typed(draw.choice(["true", "false"]), "boolean")
        if draw.random() < 0.1:
            yield this, term("note"), tagged(draw.text(3), draw.choice(["en", "en-GB"]))


def prov(draw: Draw, scale: float) -> Iterator[Statement]:
    """Many named graphs, 60 a unit of scale, that say the same of the same
    people; the default graph holds what is known of each graph."""

    def term(name: str) -> str:
        return f"<http://prov.example/{name}>"

    people = max(30, int(400 * scale))
    for g in range(max(5, int(60 * scale))):
        graph = term(f"graph/{g}")
        yield graph, term("issued"), typed(draw.moment(2015, 2026), "dateTime")
        yield graph, term("source"), term(f"source/{draw.skewed(20)}")
        yield graph, term("confidence"), typed(f"{draw.random():.3f}", "double")
        for _ in range(draw.randint(10, 100)):
            p = draw.randrange(people)
            person = term(f"person/{p}")
            yield person, TYPE, term("Person"), graph
            yield person, term("name"), f'"Person {p}"', graph
            yield person, term("knows"), term(f"person/{draw.skewed(people)}"), graph
            if draw.random() < 0.5:
                yield person, term("age"), typed(20 + p % 60, "integer"), graph


def thesaurus(draw: Draw, scale: float) -> Iterator[Statement]:
    """A deep hierarchy, labels in five languages, long texts, and blank nodes
    for notes."""

    def concept(number: int) -> str:
        return f"<http://thes.example/concept/{number}>"

    def skos(name: str) -> str:
        return f"<{SKOS}{name}>"

    count = int(1500 * scale)
    for i in range(count):
        this = concept(i)
        yield this, TYPE, skos("Concept")
        yield this, skos("notation"), f'"{i // 1000}.{i % 1000:03d}"'
        if i:
            near = draw.random() < 0.6
            broader = draw.randrange(max(0, i - 40), i) if near else draw.skewed(i)
            yield this, skos("broader"), concept(broader)
        for language, share in (("en", 1.0), ("de", 0.9), ("fr", 0.8), ("es", 0.4), ("ja", 0.2)):
            if draw.random() < share:
                label = f"{draw.text(1 + i % 3, language)} {i}"
                yield this, skos("prefLabel"), tagged(label, language)
            if draw.random() < share / 3:
                yield this, skos("altLabel"), tagged(draw.text(2, language), language)
        if draw.random() < 0.4:
            yield this, skos("definition"), tagged(draw.text(60), "en")
        if draw.random() < 0.2:
            yield this, skos("related"), concept(draw.randrange(count))
        if draw.random() < 0.15:
            yield this, skos("exactMatch"), f"<http://other.example/{draw.choice('abc')}/{i}>"
        if draw.random() < 0.1:
            note = f"_:n{i}"
            yield this, skos("changeNote"), note
            yield note, "<http://purl.org/dc/terms/modified>", typed(draw.day(2001, 2026), "date")
            yield note, "<http://purl.org/dc/terms/creator>", f'"{draw.text(1).title()}"'


def roads(draw: Draw, scale: float) -> Iterator[Statement]:
    """One kind of node in a dense network, a grid with shortcuts, most links
    both ways and a few to the node itself; floats and short strings."""

    def term(name: str) -> str:
        return f"<http://roads.example/{name}>"

    def node(number: int) -> str:
        return term(f"node/{number}")

    side = max(5, int((1700 * scale) ** 0.5))
    count = side * side
    for i in range(count):
        this, (y, x) = node(i), divmod(i, side)
        yield this, term("x"), typed(f"{x * 1.5:.1f}", "float")
        yield this, term("y"), typed(f"{y * 1.5:.1f}", "float")
        yield this, term("kind"), f'"{draw.choice(["crossing", "roundabout", "signal"])}"'
        ends = [i + 1] * (x + 1 < side) + [i + side] * (y + 1 < side)
        ends += [draw.randrange(count)] * (draw.random() < 0.15) + [i] * (draw.random() < 0.01)
        for end in ends:
            yield this, term("linksTo"), node(end)
            if draw.random() < 0.7:
                yield node(end), term("linksTo"), this
        if draw.random() < 0.5:
            yield this, term("elevation"), typed(f"{draw.uniform(-5, 900):.1f}", "float")
        if draw.random() < 0.2:
            yield this, term("speedLimit"), typed(draw.choice([30, 50, 70, 100, 120]), "int")


#: Each graph's maker, by name.
GRAPHS: dict[str, Callable[[Draw, float], Iterator[Statement]]] = {
    maker.__name__: maker for maker in (wiki, uni, docs, sensors, prov, thesaurus, roads)
}


def statements(name: str, scale: float) -> Iterator[Statement]:
    """The statements of the graph ``name`` at ``scale``; a few occur twice."""
    return GRAPHS[name](Draw(name), scale)


def write(name: str, scale: float, path: str | Path) -> None:
    with open(path, "w", encoding="utf-8") as file:
        file.writelines(" ".join(statement) + " .\n" for statement in statements(name, scale))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("graph", choices=GRAPHS)
    parser.add_argument("scale", type=float)
    parser.add_argument("out")
    args = parser.parse_args(argv)
    write(args.graph, args.scale, args.out)


if __name__ == "__main__":
    main()
