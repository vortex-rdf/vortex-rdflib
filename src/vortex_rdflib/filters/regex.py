"""XPath's regular expressions, as ``REGEX`` reads them: the flags and the
metacharacters that differ from Python's."""

import re
from typing import NamedTuple

from rdflib.term import Literal

from ..nodes import field
from ..terms import view_of
from .errors import ERROR
from .values import fold, simple_literal

#: XPath's REGEX flags (F&O §5.6.1.1) and the ``re`` flags they set.
_REGEX_FLAGS = {"i": re.IGNORECASE, "s": re.DOTALL, "m": re.MULTILINE, "x": 0, "q": 0}


#: What ``re.compile`` raises for a pattern it cannot compile: a syntax error,
#: a repetition count past its limit, nesting past the recursion limit.
_COMPILE_ERRORS = (re.error, OverflowError, RecursionError)


#: XPath escapes Python's ``re`` lacks: Unicode categories and blocks
#: (``\p{Lu}``) and XML name characters (``\i``, ``\c``).
_XPATH_ONLY_ESCAPE = re.compile(r"\\[pPiIcC]")


#: XPath's whitespace, which flag ``x`` removes outside character classes.
_XPATH_SPACE = frozenset("\t\n\r ")


class RegexSpec(NamedTuple):
    """A REGEX's pattern and flags once checked, and the pattern compiled
    (:func:`regex_spec`)."""

    pattern: str
    flags: str
    regex: re.Pattern


def regex_spec(node, consts: dict):
    """A REGEX node's pattern and flags, when neither reads a block variable
    (:func:`fold`, with ``consts``), as XPath's ``fn:matches`` reads them
    (§17.4.3.14): a :class:`RegexSpec`; ``ERROR`` when they make every call
    an error — the pattern or the flags no simple literal, a flag not
    XPath's, a pattern XPath rejects; ``None`` for a pattern or flags read
    per row, or a pattern XPath accepts and ``re`` cannot compile
    (:data:`_COMPILE_ERRORS`), which only rdflib's evaluator can try. The
    fast route and the native recognizer read a REGEX through it."""
    given = field(node, "flags")
    pattern = fold(field(node, "pattern"), consts)
    flags = None if given is None else fold(given, consts)
    if pattern is None or (given is not None and flags is None):
        return None
    operands = (pattern,) if flags is None else (pattern, flags)
    if not all(isinstance(term, Literal) and simple_literal(view_of(term)) for term in operands):
        return ERROR
    flags = "" if flags is None else str(flags)
    if not all(flag in _REGEX_FLAGS for flag in flags):
        return ERROR
    try:
        regex = _compile(str(pattern), flags)
    except _COMPILE_ERRORS:
        return None
    if regex is ERROR:
        return ERROR
    return RegexSpec(str(pattern), flags, regex)


def _xpath_pattern(pattern: str, flags: str) -> str:
    """An XPath regular expression (``fn:matches``) as a Python one: ``x``
    drops whitespace outside character classes, and ``$`` matches only at the
    very end unless ``m`` (Python's also matches before a final newline)."""
    out = []
    depth = 0
    chars = iter(pattern)
    for char in chars:
        if char == "\\":
            out.append(char + next(chars, ""))
            continue
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif depth == 0:
            if "x" in flags and char in _XPATH_SPACE:
                continue
            if char == "$" and "m" not in flags:
                char = r"\Z"
        out.append(char)
    return "".join(out)


def _compile(pattern: str, flags: str):
    """A REGEX pattern compiled as XPath reads it with ``flags`` (XPath's,
    checked), or ``ERROR`` for a pattern XPath rejects too (§17.4.3.14: an
    invalid pattern is an error). With ``q`` the pattern is matched
    literally, and only ``i`` still applies.

    A pattern XPath accepts but ``re`` cannot compile — an XPath-only escape
    (``\\p{Lu}``), a repetition count past ``re``'s limit, nesting past the
    recursion limit — raises what ``re`` raised (:data:`_COMPILE_ERRORS`):
    it cannot be evaluated here."""
    compile_flags = 0
    if "q" in flags:
        source = re.escape(pattern)
        if "i" in flags:
            compile_flags = re.IGNORECASE
    else:
        source = _xpath_pattern(pattern, flags)
        for flag in flags:
            compile_flags |= _REGEX_FLAGS[flag]
    try:
        return re.compile(source, compile_flags)
    except re.error:
        if _XPATH_ONLY_ESCAPE.search(pattern):
            raise
        return ERROR
