"""Where rdflib's evaluator breaks SPARQL 1.1 on a corpus query
(:mod:`tests.corpus`) over the fixture (:data:`RDFLIB_DIVERGES`), and the
specification's answer (:func:`spec_corrected`)."""

from dataclasses import dataclass

from tests.support import row_key, typed

from vortex_rdflib import VortexRdflibStore


@dataclass(frozen=True)
class Divergence:
    """Where rdflib's evaluator breaks SPARQL 1.1 on a corpus query over the
    fixture: the rows the specification drops from rdflib's answer and the
    rows it adds (each a tuple of N-Triples spellings, ``""`` for unbound),
    or the ASK answer; why (docs/pushdown.md, "SPARQL semantics"); and the
    operator rdflib breaks it on, ``of``: a FILTER's value (``"filter"``),
    an OPTIONAL's row (``"optional"``), a group join's row (``"join"``), a
    sub-SELECT's (``"subselect"``) or an aggregate's (``"aggregate"``)."""

    why: str
    drop: tuple = ()
    add: tuple = ()
    answer: bool | None = None
    of: str = "filter"


_ERIN, _DAVE, _GINA, _BOB = (f"<http://ex.org/{name}>" for name in ("erin", "dave", "gina", "bob"))


_ABC = typed("abc", "integer")


_NAN = typed("NaN", "double")


_BYTE7 = typed("7", "byte")


_QUOTE = '"q\\"uote"'


_FRANK, _ALICE, _CAROL = (f"<http://ex.org/{name}>" for name in ("frank", "alice", "carol"))


_INT42, _INT7 = typed("42", "integer"), typed("7", "integer")


_HANK = "<http://ex.org/hank>"


_ONE, _TWO = typed("1", "integer"), typed("2", "integer")


_PER_ROW = (
    "a sub-SELECT is solved on its own and joined on the variables it projects; the "
    "others are private to it (§18.2.1); rdflib solves it once per row of the "
    "enclosing {}, under the row's bindings, so "
)


_KNOWS_COUNTS = (
    _PER_ROW + "each row's ?y narrows the count to itself: alice, dave and hank "
    "know two people each"
)


_VALUES_RECHECK = (
    "an OPTIONAL keeps a left row no right row is compatible with (§18.5, LeftJoin); "
    "rdflib re-checks an unmatched row with only the variables its algebra lists for the "
    "left side, which leave a VALUES table's out, so a right row of another value hides it"
)


_ILL_TYPED = (
    'erin\'s age "abc"^^xsd:integer is ill-typed: it has no value, so comparing it '
    "is a type error (§17.3)"
)


_NAN_ORDER = "gina's score is NaN, less than nothing and greater than nothing (XPath)"


_AS_WRITTEN = (
    'dave\'s age is the term "042"^^xsd:integer as written: not the term 42, and its STR '
    'is "042" (§17.4.1.8, §17.4.2.5); rdflib normalizes the lexical form as it builds the '
    "term, which is also why the row shows 42"
)


#: The corpus queries rdflib answers against the specification, keyed by their
#: text with its whitespace collapsed.
RDFLIB_DIVERGES: dict[str, Divergence] = {
    "SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a >= 42) }": Divergence(
        _ILL_TYPED, drop=((_ERIN, _ABC),)
    ),
    "SELECT ?x ?v WHERE { ?x <http://ex.org/score> ?v FILTER(?v < 100) }": Divergence(
        _NAN_ORDER, drop=((_GINA, _NAN),)
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a IN (42, 7)) }": Divergence(
        'IN compares by value (§17.4.1.9): gina\'s "7"^^xsd:byte is 7',
        add=((_GINA, _BYTE7),),
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a NOT IN (42)) }": Divergence(
        _ILL_TYPED, drop=((_ERIN, _ABC),)
    ),
    "SELECT ?x WHERE { ?x <http://ex.org/age> ?a FILTER(sameTerm(?a, 42)) }": Divergence(
        _AS_WRITTEN, drop=((_DAVE,),)
    ),
    "SELECT ?x WHERE { ?x <http://ex.org/age> ?a FILTER(isNumeric(?a)) }": Divergence(
        "an ill-typed literal is no number (§17.4.2.4)", drop=((_ERIN,),)
    ),
    'SELECT ?x WHERE { ?x <http://ex.org/age> ?a FILTER(str(?a) = "42") }': Divergence(
        _AS_WRITTEN, drop=((_DAVE,),)
    ),
    "SELECT ?a ?b WHERE { ?x <http://ex.org/age> ?a . ?y <http://ex.org/age> ?b "
    "FILTER(?a < ?b) }": Divergence(_ILL_TYPED, drop=((_BYTE7, _ABC),)),
    "SELECT ?x ?n WHERE { ?x <http://ex.org/name> ?n . ?x <http://ex.org/age> ?a "
    "FILTER(?a > 10) }": Divergence(_ILL_TYPED, drop=((_ERIN, _QUOTE),)),
    "SELECT ?x WHERE { ?x <http://ex.org/code> ?c FILTER(?c < 5) }": Divergence(
        'erin\'s code "x"^^<http://ex.org/dt> has an unknown datatype, which does not '
        "order (§17.3)",
        drop=((_ERIN,),),
    ),
    "ASK { ?x <http://ex.org/age> ?a FILTER(?a > 100) }": Divergence(_ILL_TYPED, answer=False),
    "SELECT DISTINCT ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a > 0) }": Divergence(
        _ILL_TYPED, drop=((_ABC,),)
    ),
    "SELECT (COUNT(*) AS ?n) WHERE { ?x <http://ex.org/age> ?a FILTER(?a > 0) }": Divergence(
        _ILL_TYPED, drop=((typed("4", "integer"),),), add=((typed("3", "integer"),),)
    ),
    "SELECT ?x ?n ?a WHERE { ?x <http://ex.org/name> ?n OPTIONAL { ?x <http://ex.org/age> ?a "
    "FILTER(?a > 10) } }": Divergence(
        _ILL_TYPED, drop=((_ERIN, _QUOTE, _ABC),), add=((_ERIN, _QUOTE, ""),)
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/name> ?n OPTIONAL { ?x <http://ex.org/age> ?a } "
    "FILTER(?a > 10) }": Divergence(_ILL_TYPED, drop=((_ERIN, _ABC),)),
    "SELECT ?x WHERE { ?x <http://ex.org/name> ?n OPTIONAL { ?x <http://ex.org/age> ?a } "
    "FILTER(?a > 10 || !bound(?a)) }": Divergence(
        _ILL_TYPED + "; an error || false is an error (§17.2)", drop=((_ERIN,),)
    ),
    "SELECT ?x ?n ?a WHERE { { ?x <http://ex.org/name> ?n } { ?x <http://ex.org/age> ?a "
    "FILTER(?a > 10) } }": Divergence(_ILL_TYPED, drop=((_ERIN, _QUOTE, _ABC),)),
    "SELECT ?x WHERE { ?x <http://ex.org/name> ?n FILTER EXISTS { ?x <http://ex.org/age> ?a "
    "FILTER(?a > 10) } }": Divergence(_ILL_TYPED, drop=((_ERIN,),)),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a > 0) } ORDER BY DESC(?a)": (
        Divergence(_ILL_TYPED, drop=((_ERIN, _ABC),))
    ),
    "SELECT ?x ?a ?s WHERE { { ?x <http://ex.org/score> ?s . ?x <http://ex.org/age> ?a . "
    "?x <http://ex.org/name> ?n } { ?x <http://ex.org/name> ?m } FILTER(?a < ?s) }": Divergence(
        _NAN_ORDER, drop=((_GINA, _BYTE7, _NAN),)
    ),
    "SELECT ?x ?a ?w WHERE { ?x <http://ex.org/score> ?s . ?x <http://ex.org/age> ?a . "
    "?x <http://ex.org/name> ?n OPTIONAL { ?x <http://ex.org/weight> ?w } FILTER(?a < ?s) }": (
        Divergence(_NAN_ORDER, drop=((_GINA, _BYTE7, ""),))
    ),
    "SELECT ?x ?a ?s WHERE { ?x <http://ex.org/age> ?a . ?x <http://ex.org/name> ?n "
    "OPTIONAL { ?x <http://ex.org/score> ?s } FILTER(!bound(?s) || ?a < ?s) }": Divergence(
        _NAN_ORDER, drop=((_GINA, _BYTE7, _NAN),)
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/score> ?s . ?x <http://ex.org/age> ?a . "
    "?x <http://ex.org/name> ?n MINUS { ?x <http://ex.org/weight> ?w } FILTER(?a < ?s) }": (
        Divergence(_NAN_ORDER, drop=((_GINA, _BYTE7),))
    ),
    'SELECT ?x WHERE { ?x <http://ex.org/name> ?n FILTER(contains(?n, "o"@EN)) }': Divergence(
        'language tags compare case-insensitively (RDF 1.1 §3.3): "o"@EN and "Bob"@en '
        "share a tag, so CONTAINS takes them (§17.4.3.1.1)",
        add=((_BOB,), (_GINA,)),
    ),
    'SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(strstarts(str(?a), "4")) }': (
        Divergence(_AS_WRITTEN, drop=((_DAVE, typed("42", "integer")),))
    ),
    'SELECT ?s WHERE { ?s ?p ?o FILTER(regex(str(?s), "^b")) }': Divergence(
        "STR of a blank node is a type error (§17.4.2.5)", drop=(("_:b0",), ("_:b0",))
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?a > 0) } ORDER BY DESC(?a) ?x": (
        Divergence(_ILL_TYPED, drop=((_ERIN, _ABC),))
    ),
    "SELECT ?x ?a WHERE { VALUES ?a { 42 7 } ?x <http://ex.org/name> ?n OPTIONAL { "
    "?x <http://ex.org/age> ?a } }": Divergence(
        "bob's age is 42, not 7, and dave's \"042\", erin's \"abc\", frank's -3 and gina's "
        '"7"^^xsd:byte are neither term (an OPTIONAL joins on terms); ' + _VALUES_RECHECK,
        add=tuple(
            (who, value)
            for who in (_BOB, _DAVE, _ERIN, _FRANK, _GINA)
            for value in (_INT42, _INT7)
            if (who, value) != (_BOB, _INT42)
        ),
        of="optional",
    ),
    "SELECT ?o ?s WHERE { VALUES ?o { <zz> <http://ex.org/carol> } OPTIONAL { "
    "?s <http://ex.org/likes> ?o } }": Divergence(
        "nothing likes <zz>; " + _VALUES_RECHECK, add=(("<zz>", ""),), of="optional"
    ),
    "SELECT ?x ?a WHERE { VALUES ?x { <http://ex.org/bob> <http://ex.org/nobody> } OPTIONAL { "
    "?x <http://ex.org/age> ?a } }": Divergence(
        "nobody has no age; " + _VALUES_RECHECK,
        add=(("<http://ex.org/nobody>", ""),),
        of="optional",
    ),
    "SELECT ?x ?y ?a WHERE { ?x <http://ex.org/name> ?n . { ?x <http://ex.org/knows> ?y "
    "OPTIONAL { ?y <http://ex.org/age> ?a FILTER(?x != ?y) } } }": Divergence(
        "an OPTIONAL's FILTER reads the merged row, its left side's ?x included (§18.5, "
        "LeftJoin), so whoever knows bob or dave takes their age; rdflib solves the group "
        "under the enclosing join's ?x, forgets ?x before the FILTER (an error, so false), "
        "finds the match when it re-checks the unmatched row, and yields neither row",
        add=((_ALICE, _BOB, _INT42), (_CAROL, _DAVE, _INT42), (_DAVE, _BOB, _INT42)),
        of="optional",
    ),
    "SELECT ?x ?n WHERE { ?x <http://ex.org/knows> ?y . { SELECT ?x (COUNT(?y) AS ?n) "
    "WHERE { ?x <http://ex.org/knows> ?y } GROUP BY ?x } }": Divergence(
        _KNOWS_COUNTS.format("lazy join"),
        drop=tuple((who, _ONE) for who in (_ALICE, _DAVE, _HANK) for _ in range(2)),
        add=tuple((who, _TWO) for who in (_ALICE, _DAVE, _HANK) for _ in range(2)),
        of="subselect",
    ),
    "SELECT ?x ?n WHERE { ?x <http://ex.org/name> ?m { SELECT (COUNT(*) AS ?n) "
    "WHERE { ?x <http://ex.org/knows> ?y } } }": Divergence(
        _PER_ROW.format("lazy join")
        + "each row's ?x narrows the count of all nine knows triples to its own",
        drop=tuple(
            zip(
                (_ALICE, _BOB, _CAROL, _DAVE, _ERIN, _FRANK, _GINA, "_:b0"),
                (_TWO, _ONE, _ONE, _TWO, *(typed("0", "integer"),) * 3, _ONE),
                strict=True,
            )
        ),
        add=tuple(
            (who, typed("9", "integer"))
            for who in (_ALICE, _BOB, _CAROL, _DAVE, _ERIN, _FRANK, _GINA, "_:b0")
        ),
        of="subselect",
    ),
    "SELECT ?x ?n WHERE { ?x <http://ex.org/knows> ?y OPTIONAL { SELECT ?x (COUNT(?y) AS ?n) "
    "WHERE { ?x <http://ex.org/knows> ?y } GROUP BY ?x } }": Divergence(
        _KNOWS_COUNTS.format("OPTIONAL"),
        drop=tuple((who, _ONE) for who in (_ALICE, _DAVE, _HANK) for _ in range(2)),
        add=tuple((who, _TWO) for who in (_ALICE, _DAVE, _HANK) for _ in range(2)),
        of="subselect",
    ),
    "SELECT ?x ?a WHERE { ?x <http://ex.org/name> ?n OPTIONAL { SELECT ?x ?a "
    "WHERE { ?x <http://ex.org/age> ?a } ORDER BY ?x LIMIT 1 } }": Divergence(
        _PER_ROW.format("OPTIONAL")
        + "its LIMIT keeps one age per row where the specification keeps bob's alone",
        drop=(
            (_DAVE, _INT42),
            (_ERIN, _ABC),
            (_FRANK, typed("-3", "integer")),
            (_GINA, _BYTE7),
        ),
        add=((_DAVE, ""), (_ERIN, ""), (_FRANK, ""), (_GINA, "")),
        of="subselect",
    ),
    "SELECT ?x ?n WHERE { ?x <http://ex.org/name> ?m { SELECT ?x (COUNT(?y) AS ?n) "
    "WHERE { ?x <http://ex.org/nothing> ?y } GROUP BY ?x } }": Divergence(
        "a GROUP BY makes a group per key its rows have, so none of no rows (§18.5.1); "
        "rdflib makes one solution, which binds nothing and so joins every row",
        drop=tuple(
            (who, "") for who in (_ALICE, _BOB, _CAROL, _DAVE, _ERIN, _FRANK, _GINA, "_:b0")
        ),
        of="aggregate",
    ),
    "SELECT ?x WHERE { { ?x <http://ex.org/age> ?a . { ?x <http://ex.org/name> ?n } } "
    "{ { ?x <http://ex.org/name> ?m } UNION { ?x <http://ex.org/name> ?m } } }": Divergence(
        "a join keeps its sides' duplicates (§18.5), and the UNION holds each name twice; "
        "rdflib puts the right side of a join it does not evaluate lazily in a set",
        add=((_BOB,), (_DAVE,), (_ERIN,), (_FRANK,), (_GINA,)),
        of="join",
    ),
    "SELECT ?x ?n WHERE { { ?x <http://ex.org/rating> ?k . { ?x <http://ex.org/weight> ?w } } "
    "{ SELECT ?k (COUNT(*) AS ?n) WHERE { ?s <http://ex.org/rating> ?r } GROUP BY ?k } }": (
        Divergence(
            "the sub-SELECT's one group leaves ?k unbound, which is compatible with every "
            "rating (§18.5); rdflib carries it as None and its join compares None as a term",
            add=tuple(
                (f"<http://ex.org/{who}>", typed("3", "integer")) for who in ("ivan", "jane", "kim")
            ),
            of="join",
        )
    ),
}


#: Every operator a divergence is about.
EVERY_OPERATOR = frozenset({"filter", "optional", "join", "subselect", "aggregate"})


def spec_corrected(sparql: str, answer, of: frozenset = EVERY_OPERATOR):
    """The SPARQL 1.1 answer to a corpus query over the fixture, from
    rdflib's evaluator's ``answer`` (as :func:`~tests.support.run` or
    :func:`~tests.support.run_ordered` gives it): unchanged unless rdflib
    breaks the specification on the query (:data:`RDFLIB_DIVERGES`) on an
    operator ``of`` names — where a run leaves an operator to rdflib's
    evaluator, rdflib's answer stands. Every row the table drops must be in
    rdflib's answer."""
    divergence = RDFLIB_DIVERGES.get(" ".join(sparql.split()))
    if divergence is None or divergence.of not in of:
        return answer
    if divergence.answer is not None:
        assert answer is (not divergence.answer), sparql
        return divergence.answer
    rows = list(answer)
    for spellings in divergence.drop:
        keys = [row_key(row) for row in rows]
        assert spellings in keys, (sparql, spellings)
        del rows[keys.index(spellings)]
    if divergence.add:
        rows += [
            tuple(None if s == "" else VortexRdflibStore._from_n3_safe(s) for s in spellings)
            for spellings in divergence.add
        ]
        rows.sort(key=row_key)
    return rows
