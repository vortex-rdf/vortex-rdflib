"""N-Triples term spellings as the store's dictionary holds them, and the
rdflib terms they stand for.

The dictionary stores every term in its canonical N-Triples spelling: IRIs
as ``<iri>``, blank nodes as ``_:label``, literals as ``"lexical"``,
``"lexical"@tag`` (tag lowercased) or ``"lexical"^^<datatype>``
(``^^xsd:string`` dropped), with the minimal escape set
``\\" \\\\ \\n \\r \\t \\b \\f`` plus ``\\uXXXX`` for control characters.
Codes are the terms' positions in byte order, so the empty graph name ``""``
(if present) comes first, then every literal (``"`` is 0x22), then every IRI
(``<`` is 0x3C), then every blank node (``_`` is 0x5F) — which is what makes
a term's kind a range test on its code.
"""

import re
from collections.abc import Callable, Sequence

import rdflib.term
from rdflib.term import BNode, Literal, Node, URIRef

from .nodes import TERM_CLASSES, term_class

#: The term classes, told apart by a node's exact class without a call; a
#: node of any other class is looked up (:func:`~vortex_rdflib.nodes.term_class`).
_EXACT_TERMS = frozenset(TERM_CLASSES)

#: XML Schema's namespace, and its datatype of a literal without one.
XSD = "http://www.w3.org/2001/XMLSchema#"
XSD_STRING = XSD + "string"

LITERAL = "literal"
IRI = "iri"
BLANK = "blank"

_ESCAPES = {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f", '"': '"', "'": "'", "\\": "\\"}
_ESCAPE_RE = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|[tbnrf\"'\\])")


def _unescape_match(match: re.Match) -> str:
    body = match.group(1)
    if body[0] in "uU":
        return chr(int(body[1:], 16))
    return _ESCAPES[body]


def unescape(raw: str) -> str:
    """The lexical form of an N-Triples string body."""
    if "\\" not in raw:
        return raw
    return _ESCAPE_RE.sub(_unescape_match, raw)


class _Unread:
    """The marker of a view's number before anything has read it."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNREAD"

    def __reduce__(self) -> str:
        return "UNREAD"  # pickled by name: a copied view keeps the one marker


#: A view's number, or the value it compares as, before anything has read
#: it (``TermView.operand``, ``TermView.compared``).
UNREAD = _Unread()


class TermView:
    """A parsed spelling.

    ``kind`` is one of ``LITERAL``, ``IRI``, ``BLANK`` — or ``""`` for no
    term, in the views a test of a term's kind alone is asked about. For a
    literal ``lex`` is the unescaped lexical form, ``dt`` the datatype IRI
    (``None`` for plain and language-tagged literals) and ``lang`` the
    language tag; for an IRI ``lex`` is the IRI, for a blank node the label.
    ``operand`` is the number the view reads as, kept by the first read
    (``filters.numeric.numeric_operand``), and ``compared`` the value it
    compares as, a date's or a dateTime's among them
    (``filters.values.literal_value``); each is :data:`UNREAD` until
    then: a view compared on many rows is parsed once.
    """

    __slots__ = ("kind", "lex", "dt", "lang", "operand", "compared")

    def __init__(self, kind: str, lex: str, dt: str | None = None, lang: str | None = None):
        self.kind = kind
        self.lex = lex
        self.dt = dt
        self.lang = lang
        self.operand: tuple | _Unread | None = UNREAD
        self.compared: tuple | _Unread | None = UNREAD

    def __repr__(self) -> str:
        return f"TermView({self.kind}, {self.lex!r}, dt={self.dt!r}, lang={self.lang!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, TermView) and (self.kind, self.lex, self.dt, self.lang) == (
            other.kind,
            other.lex,
            other.dt,
            other.lang,
        )

    def __hash__(self) -> int:
        return hash((self.kind, self.lex, self.dt, self.lang))


def parse_spelling(spelling: str) -> TermView:
    """Parse a canonical N-Triples spelling into a ``TermView``.

    A literal's closing quote is its last ``"`` — a quote inside the lexical
    form is escaped, and neither a tag nor a datatype IRI holds one — and
    what follows it is nothing, ``@tag`` or ``^^<iri>``: the split every
    reader of a spelling makes (:func:`_term_by_constructors`).
    """
    if spelling.startswith('"'):
        end = spelling.rfind('"')
        suffix = spelling[end + 1 :]
        if end > 0:
            if not suffix:
                return TermView(LITERAL, unescape(spelling[1:end]))
            if suffix.startswith("^^<") and suffix.endswith(">"):
                return TermView(LITERAL, unescape(spelling[1:end]), dt=suffix[3:-1])
            if suffix.startswith("@") and len(suffix) > 1:
                return TermView(LITERAL, unescape(spelling[1:end]), lang=suffix[1:])
        raise ValueError(f"malformed literal spelling: {spelling!r}")
    if spelling.startswith("<") and spelling.endswith(">"):
        return TermView(IRI, spelling[1:-1])
    if spelling.startswith("_:"):
        return TermView(BLANK, spelling[2:])
    raise ValueError(f"unrecognized term spelling: {spelling!r}")


_ESCAPE_TABLE = {
    "\\": "\\\\",
    '"': '\\"',
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\b": "\\b",
    "\f": "\\f",
}


def escape(text: str) -> str:
    """The N-Triples string body the store spells ``text`` with: the minimal
    escape set plus ``\\uXXXX`` for control characters."""
    out = []
    for char in text:
        escaped = _ESCAPE_TABLE.get(char)
        if escaped is not None:
            out.append(escaped)
        elif char < " " or char == "\x7f" or char in "\ufffe\uffff":
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    return "".join(out)


def spelling_of(view: TermView) -> str:
    """The spelling the dictionary holds the term of ``view`` by, the inverse
    of :func:`parse_spelling`: no ``^^xsd:string``, the store's escapes."""
    if view.kind == IRI:
        return f"<{view.lex}>"
    if view.kind == BLANK:
        return f"_:{view.lex}"
    body = f'"{escape(view.lex)}"'
    if view.lang:
        return f"{body}@{view.lang}"
    return body if view.dt is None or view.dt == XSD_STRING else f"{body}^^<{view.dt}>"


def canonical_spelling(node) -> str:
    """The spelling the dictionary would hold for an rdflib term."""
    return spelling_of(view_of(node))


def view_of(node) -> TermView:
    """An rdflib term as the term view its stored spelling parses to
    (``parse_spelling(canonical_spelling(node))``, built directly): a
    literal's lexical form as rdflib left it, well-typed or not, its
    language tag lowercased, ``xsd:string`` dropped."""
    cls = type(node)
    if cls not in _EXACT_TERMS:
        cls = term_class(node)
    if cls is URIRef:
        return TermView(IRI, str(node))
    if cls is BNode:
        return TermView(BLANK, str(node))
    if cls is Literal:
        if node.language:
            return TermView(LITERAL, str(node), lang=node.language.lower())
        datatype = node.datatype
        if datatype is None or str(datatype) == XSD_STRING:
            return TermView(LITERAL, str(node))
        return TermView(LITERAL, str(node), dt=str(datatype))
    raise TypeError(f"not an RDF term: {node!r}")


#: The form of every IRI vortex-rdf parses: a scheme, then none of the
#: characters no IRI holds.
_IRI_FORM = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\x00-\x20<>"{}|^`\\]*')


def parseable_iri(iri: str) -> bool:
    """Whether ``iri`` has the form of every IRI vortex-rdf parses. One
    without it — a relative one (no BASE), say — is no term of a file, and
    the native parser rejects its spelling."""
    return _IRI_FORM.fullmatch(iri) is not None


#: The characters of an ASCII IRI (RFC 3986) besides its delimiters: the
#: unreserved, the sub-delims and "%" (whose escapes are checked apart).
_IRI_CHARS = r"A-Za-z0-9\-._~!$&'()*+,;=%"
#: RFC 3987's ``ucschar``, the characters an IRI's path, query and fragment
#: take beyond ASCII. The bidirectional formatting characters RFC 3987 bars
#: (U+200E, U+200F, U+202A-U+202E) are left out.
_UCS_CHARS = (
    r"\u00a0-\u200d\u2010-\u2029\u202f-\ud7ff\uf900-\ufdcf\ufdf0-\uffef"
    r"\U00010000-\U0001fffd\U00020000-\U0002fffd\U00030000-\U0003fffd"
    r"\U00040000-\U0004fffd\U00050000-\U0005fffd\U00060000-\U0006fffd"
    r"\U00070000-\U0007fffd\U00080000-\U0008fffd\U00090000-\U0009fffd"
    r"\U000a0000-\U000afffd\U000b0000-\U000bfffd\U000c0000-\U000cfffd"
    r"\U000d0000-\U000dfffd\U000e1000-\U000efffd"
)


def _safe_iri_form(beyond_ascii: str) -> str:
    """An absolute IRI vortex-rdf always parses, its path, query and
    fragment taking the characters ``beyond_ascii`` as well: a scheme, then
    an ASCII authority (user info, a host that is no IP literal, a port of
    digits) and its path, or a path that does not start with "//"; a query;
    at most one "#". Character classes, not alternations per character, keep
    it a scan, and a path is one run of its characters and "/", which
    matches what its segments and the slashes between them would."""
    path = rf"[{_IRI_CHARS}{beyond_ascii}:@/]*"
    tail = rf"[{_IRI_CHARS}{beyond_ascii}:@/?]*"
    return (
        rf"<[A-Za-z][A-Za-z0-9+.\-]*:"
        rf"(?://(?:[{_IRI_CHARS}:]*@)?[{_IRI_CHARS}]*(?::[0-9]+)?(?:/{path})?"
        rf"|(?!//){path})"
        rf"(?:\?{tail})?(?:#{tail})?>"
    )


#: A BCP 47 language tag as ``canonical_spelling`` spells it (lower case): a
#: language of two or three letters, then an optional script, region and
#: variant, and private-use subtags.
_SAFE_TAG = (
    r"[a-z]{2,3}(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?"
    r"(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))?(?:-x(?:-[a-z0-9]{1,8})+)?"
)


def _safe_literal_form(iri_form: str) -> str:
    """A literal as ``canonical_spelling`` spells it, with no suffix, such a
    language tag or a datatype of ``iri_form``."""
    return rf'"[^"\\]*(?:\\.[^"\\]*)*"(?:@{_SAFE_TAG}|\^\^{iri_form})?'


_SAFE_IRI = re.compile(_safe_iri_form(_UCS_CHARS))
_SAFE_LITERAL = re.compile(_safe_literal_form(_safe_iri_form(_UCS_CHARS)))
#: The forms an ASCII spelling — a pattern's constant, as a rule — is
#: checked against: the full forms less the characters beyond ASCII, which
#: such a spelling cannot hold, so they decide it alike. Their classes are
#: tables the regex engine tests a character against in one step, where it
#: walks the full forms' ranges beyond ASCII one by one.
_SAFE_ASCII_IRI = re.compile(_safe_iri_form(""))
_SAFE_ASCII_LITERAL = re.compile(_safe_literal_form(_safe_iri_form("")))
_SAFE_BLANK = re.compile(r"_:[A-Za-z0-9]+")
#: A "%" that does not start an escape of two hexadecimal digits.
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def spelling_verdict(spelling: str) -> bool | None:
    """Whether vortex-rdf's parser refuses the N-Triples ``spelling`` of a
    pattern term (as ``canonical_spelling`` makes it), where that is decided
    here: ``True`` refused — a surrogate, or an IRI (a literal's datatype
    included) without the form every IRI it parses has — ``False`` accepted —
    the default graph's name ``""``, or a spelling of a shape it always parses
    — and ``None`` for vortex-rdf to decide
    (:func:`vortex_rdflib.boundary.refused`). ``tests/test_refused_terms.py``
    checks the local verdicts against vortex-rdf."""
    if not spelling:
        return False
    if spelling.isascii():
        safe_iri, safe_literal = _SAFE_ASCII_IRI, _SAFE_ASCII_LITERAL
    else:
        try:
            spelling.encode()
        except UnicodeEncodeError:
            return True  # a surrogate: it cannot reach vortex-rdf at all
        safe_iri, safe_literal = _SAFE_IRI, _SAFE_LITERAL
    first = spelling[0]
    if first == "<":
        if safe_iri.fullmatch(spelling) and (
            "%" not in spelling or _BAD_ESCAPE.search(spelling) is None
        ):
            return False
        return True if _IRI_FORM.fullmatch(spelling, 1, len(spelling) - 1) is None else None
    if first == '"':
        close = spelling.rfind('"')
        if safe_literal.fullmatch(spelling) and (
            "%" not in spelling or _BAD_ESCAPE.search(spelling, close) is None
        ):
            return False
        datatype = close + 4  # past '"^^<'
        if (
            spelling.startswith("^^<", close + 1)
            and _IRI_FORM.fullmatch(spelling, datatype, len(spelling) - 1) is None
        ):
            return True
        return None
    if first == "_" and _SAFE_BLANK.fullmatch(spelling):
        return False
    return None


class KindRanges:
    """Each term kind's half-open code range in one dictionary: codes rank
    spellings in byte order and every spelling of a kind starts alike, so a
    kind is one range (``TermDict.prefix_range`` of ``"``, ``<`` and ``_:``)
    — the keep a kind test pushes into a match — and a code's kind is the
    range it falls in. A file's are read once (``Codes.kind_ranges``)."""

    __slots__ = (
        "_ranges",
        "_literal_lo",
        "_literal_hi",
        "_iri_lo",
        "_iri_hi",
        "_blank_lo",
        "_blank_hi",
    )

    def __init__(self, literal: tuple[int, int], iri: tuple[int, int], blank: tuple[int, int]):
        self._ranges = {LITERAL: literal, IRI: iri, BLANK: blank}
        self._literal_lo, self._literal_hi = literal
        self._iri_lo, self._iri_hi = iri
        self._blank_lo, self._blank_hi = blank

    @classmethod
    def from_dictionary(cls, term_dict) -> "KindRanges":
        """The ranges of ``term_dict``: three native prefix searches."""
        return cls(
            tuple(term_dict.prefix_range('"')),
            tuple(term_dict.prefix_range("<")),
            tuple(term_dict.prefix_range("_:")),
        )

    def range(self, kind: str) -> tuple[int, int]:
        """The half-open code range of ``kind``: ``LITERAL``, ``IRI`` or
        ``BLANK``."""
        return self._ranges[kind]

    def standing_at(self, positions: Sequence[int]) -> tuple[int, int]:
        """The half-open code range of the terms that can stand at every one
        of a quad's ``positions``: a predicate (1) is an IRI, and only an
        object (2) can be a literal. The kinds' ranges are adjacent, so it is
        one range, without the default graph's empty name."""
        low = self._literal_lo if all(position == 2 for position in positions) else self._iri_lo
        return low, self._iri_hi if 1 in positions else self._blank_hi

    def kind_of(self, code: int) -> str:
        """The kind of the term ``code`` stands for, without decoding it;
        ``""`` for a code in no kind's range: the default graph's empty name,
        a code past the dictionary's end, a negative one."""
        if self._literal_lo <= code < self._literal_hi:
            return LITERAL
        if self._iri_lo <= code < self._iri_hi:
            return IRI
        if self._blank_lo <= code < self._blank_hi:
            return BLANK
        return ""


#: xsd:integer, and its suffix after a literal's closing quote.
XSD_INTEGER = URIRef(XSD + "integer")
INTEGER_SUFFIX = f"^^<{XSD_INTEGER}>"


def _term_by_constructors(value: str) -> Node:
    """The rdflib term for a stored N-Triples spelling, built by rdflib's
    constructors: an IRI, a blank node, or a literal whose lexical form is
    unescaped by the N-Triples rules (:func:`unescape`), so an escaped
    backslash before ``x41`` decodes to a backslash and ``x41``. A literal
    is split as :func:`parse_spelling` splits it, and keeps its lexical form
    (:func:`_as_written`): ``canonical_spelling`` of the term is ``value``."""
    if len(value) >= 2 and value[0] == "<" and value[-1] == ">":
        return URIRef(value[1:-1])
    if value.startswith("_:"):
        return BNode(value[2:])
    end = value.rfind('"')
    if not value.startswith('"') or end <= 0:
        raise ValueError(f"Could not parse returned RDF term as N-Triples: {value!r}")
    return _literal_by_constructors(unescape(value[1:end]), value[end + 1 :], value)


def _literal_by_constructors(lexical: str, suffix: str, value: str) -> Literal:
    """The literal of an unescaped lexical form and the suffix its spelling
    ``value`` has after the closing quote, built by rdflib's constructors; a
    suffix no literal has raises ``ValueError``."""
    if not suffix:
        return Literal(lexical)
    if suffix.startswith("@") and len(suffix) > 1:
        return Literal(lexical, lang=suffix[1:])
    if suffix.startswith("^^<") and suffix.endswith(">"):
        return _as_written(lexical, URIRef(suffix[3:-1]))
    raise ValueError(f"Could not parse returned RDF term as N-Triples: {value!r}")


_new_str = str.__new__


def _as_written(lexical: str, datatype: URIRef) -> Literal:
    """rdflib's literal of the datatype ``datatype`` whose lexical form is
    ``lexical``. Two literals are one term only when their lexical forms are
    equal (RDF 1.1 Concepts, §3.3), and the dictionary holds the one the file
    writes: rdflib is kept from rewriting it (``"01"^^xsd:integer`` as
    ``"1"``, ``"…T00:00:00Z"^^xsd:dateTime`` as ``"…T00:00:00+00:00"``), and
    the whitespace it collapses in an ``xsd:token`` all the same is put
    back."""
    literal = Literal(lexical, datatype=datatype, normalize=False)
    if str.__eq__(literal, lexical):
        return literal
    written = _new_str(Literal, lexical)
    for slot in Literal.__slots__:
        setattr(written, slot, getattr(literal, slot))
    return written


def term_of(view: TermView) -> URIRef | BNode | Literal:
    """The rdflib term of a term view, the inverse of :func:`view_of`: a
    literal with the view's lexical form (:func:`_as_written`)."""
    if view.kind == IRI:
        return URIRef(view.lex)
    if view.kind == BLANK:
        return BNode(view.lex)
    if view.lang:
        return Literal(view.lex, lang=view.lang)
    return Literal(view.lex) if view.dt is None else _as_written(view.lex, URIRef(view.dt))


#: rdflib's own language-tag check, which ``Literal`` applies; ``None`` in an
#: rdflib release without it, and then the constructors build every term.
_is_valid_langtag = getattr(rdflib.term, "_is_valid_langtag", None)


def _term_built_directly(value: str) -> Node:
    """`_term_by_constructors`, except for the terms whose every attribute
    the spelling gives, made directly with ``str.__new__`` and the slots
    ``Literal.__new__`` sets: an IRI (``URIRef`` only adds a warning about
    characters vortex-rdf's parser never lets into an IRI), a blank node
    (``BNode`` adds nothing to a label), a plain or language-tagged literal
    without escapes, and an xsd:integer literal without escapes that
    ``int()`` reads (``Literal`` takes that int as its value).
    Every other spelling goes to the constructors split once, so no kind
    builds slower than through `_term_by_constructors` but an ill-typed
    xsd:integer, which first fails ``int()``. Assumes rdflib's own
    xsd:integer binding (``int``), as the native filters do."""
    first = value[:1]
    if first == "<" and value[-1:] == ">":
        return _new_str(URIRef, value[1:-1])
    end = value.rfind('"') if first == '"' else 0
    if end <= 0:
        if first == "_" and value[1:2] == ":":
            return _new_str(BNode, value[2:])
        return _term_by_constructors(value)  # no term spelling: its error
    lexical, suffix = value[1:end], value[end + 1 :]
    if "\\" in lexical:
        lexical = _ESCAPE_RE.sub(_unescape_match, lexical)
    elif not suffix:
        term = _new_str(Literal, lexical)
        term._language = None
        term._datatype = None
        term._value = lexical
        term._ill_typed = None
        return term
    elif suffix[0] == "@":
        language = suffix[1:]
        # `_term_builder` picks this builder only when rdflib has the check.
        check = _is_valid_langtag
        if check is not None and check(language):
            term = _new_str(Literal, lexical)
            term._language = language
            term._datatype = None
            term._value = lexical
            term._ill_typed = None
            return term
    elif suffix == INTEGER_SUFFIX:
        try:
            number = int(lexical)
        except ValueError:
            number = None
        if number is not None:
            term = _new_str(Literal, lexical)
            term._language = None
            term._datatype = XSD_INTEGER
            term._value = number
            term._ill_typed = False
            return term
        # Ill-typed: built below, outside the handler, so the warning rdflib
        # logs chains nothing.
    return _literal_by_constructors(lexical, suffix, value)


#: Spellings `_term_builder` builds both ways: each kind
#: `_term_built_directly` makes itself, and kinds next to them it leaves to
#: rdflib's constructors.
_SELF_CHECK = (
    "<http://ex.org/a>",
    "<http://ex.org/été#日>",
    '"plain"',
    '""',
    '"café \U0001f600"',
    '"x"@en',
    '"x"@en-us',
    f'"0"{INTEGER_SUFFIX}',
    f'"42"{INTEGER_SUFFIX}',
    f'"-7"{INTEGER_SUFFIX}',
    f'"12345678901234567890123"{INTEGER_SUFFIX}',
    f'"042"{INTEGER_SUFFIX}',
    f'"-0"{INTEGER_SUFFIX}',
    f'" 7"{INTEGER_SUFFIX}',
    f'"+5"{INTEGER_SUFFIX}',
    f'"1_0"{INTEGER_SUFFIX}',
    f'"٤٢"{INTEGER_SUFFIX}',
    f'" 7"{INTEGER_SUFFIX}',
    f'"1\\u0032"{INTEGER_SUFFIX}',
    '"1e2"^^<http://www.w3.org/2001/XMLSchema#double>',
    '"x"^^<http://ex.org/dt>',
    '"q\\"uote"',
    '"tab\\there"@en',
    "_:b0",
)
_UNSET = object()


def _same_term(a: Node, b: Node) -> bool:
    """Whether two terms are alike in all rdflib exposes: type, string,
    equality, hash and ``n3()``; a literal's value, datatype, language and
    ill-typedness; every slot their classes declare, by value and type."""
    if type(a) is not type(b) or str(a) != str(b) or a != b or hash(a) != hash(b):
        return False
    if a.n3() != b.n3():
        return False
    if isinstance(a, Literal) and isinstance(b, Literal):
        for x, y in (
            (a.value, b.value),
            (a.datatype, b.datatype),
            (a.language, b.language),
            (a.ill_typed, b.ill_typed),
        ):
            if type(x) is not type(y) or x != y:
                return False
    for cls in type(a).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        for name in (slots,) if isinstance(slots, str) else slots:
            x, y = getattr(a, name, _UNSET), getattr(b, name, _UNSET)
            if type(x) is not type(y) or x != y:
                return False
    return getattr(a, "__dict__", None) == getattr(b, "__dict__", None)


def _term_builder() -> Callable[[str], Node]:
    """`_term_built_directly` if it builds every spelling of `_SELF_CHECK`
    as rdflib's constructors do, else `_term_by_constructors` for every term
    — as after an rdflib release that changes what ``Literal`` sets."""
    if _is_valid_langtag is None:
        return _term_by_constructors
    for spelling in _SELF_CHECK:
        try:
            same = _same_term(_term_built_directly(spelling), _term_by_constructors(spelling))
        except Exception:
            same = False
        if not same:
            return _term_by_constructors
    return _term_built_directly
