"""XPath's regular expressions (§17.4.3.14, §17.4.3.15): ``REGEX`` and
``REPLACE`` by way of Python's, whose flags, metacharacters and replacement
strings differ."""

import re
from functools import lru_cache

from ..terms import LITERAL, TermView
from .errors import ERROR
from .values import simple_literal, string_like

#: XPath's flags (F&O §5.6.1.1) and the ``re`` flags they set.
_REGEX_FLAGS = {"i": re.IGNORECASE, "s": re.DOTALL, "m": re.MULTILINE, "x": 0, "q": 0}


#: What ``re.compile`` raises for a pattern it cannot compile: a syntax error,
#: a repetition count past its limit, nesting past the recursion limit.
COMPILE_ERRORS = (re.error, OverflowError, RecursionError)


#: XPath escapes Python's ``re`` lacks: Unicode categories and blocks
#: (``\\p{Lu}``) and XML name characters (``\\i``, ``\\c``).
_XPATH_ONLY_ESCAPE = re.compile(r"\\[pPiIcC]")


#: XPath's whitespace, which flag ``x`` removes outside character classes.
_XPATH_SPACE = frozenset("\t\n\r ")


#: How many patterns, and replacement strings, are kept compiled.
_COMPILED = 512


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


@lru_cache(maxsize=_COMPILED)
def compiled(pattern: str, flags: str):
    """A pattern compiled as XPath reads it with ``flags``, or ``ERROR`` for
    a flag XPath lacks or a pattern it rejects, which make every call an
    error. With ``q`` the pattern is matched literally, and only ``i`` still
    applies.

    A pattern XPath accepts but ``re`` cannot compile — an XPath-only escape
    (``\\p{Lu}``), a repetition count past ``re``'s limit, nesting past the
    recursion limit — raises what ``re`` raised (:data:`COMPILE_ERRORS`):
    it cannot be evaluated here."""
    if not all(flag in _REGEX_FLAGS for flag in flags):
        return ERROR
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


#: The flags of a call without any.
NO_FLAGS = TermView(LITERAL, "")


def matches(text: TermView, pattern: TermView, flags: TermView = NO_FLAGS):
    """``REGEX``: whether the string literal ``text`` holds a match of
    ``pattern``, a simple literal as ``flags`` is."""
    if not (string_like(text) and simple_literal(pattern) and simple_literal(flags)):
        return ERROR
    regex = compiled(pattern.lex, flags.lex)
    return ERROR if regex is ERROR else regex.search(text.lex) is not None


def replace(text: TermView, pattern: TermView, replacement: TermView, flags: TermView = NO_FLAGS):
    """``REPLACE``: the string literal ``text``, its language tag kept, with
    each match of ``pattern`` replaced by ``replacement``. XPath refuses a
    pattern that matches the empty string; here it is replaced too, wherever
    it matches."""
    if not (string_like(text) and all(map(simple_literal, (pattern, replacement, flags)))):
        return ERROR
    regex = compiled(pattern.lex, flags.lex)
    if regex is ERROR:
        return ERROR
    template = _template(replacement.lex, regex.groups, "q" in flags.lex)
    if template is ERROR:
        return ERROR
    return TermView(LITERAL, regex.sub(template, text.lex), lang=text.lang)


#: What a replacement string holds besides text (F&O §5.6.4): a variable
#: ``$N``, an escaped ``\\`` or ``$``, and either where it may not stand.
_REPLACEMENT = re.compile(r"\$([0-9]+)|\\([\\$])|[\\$]")


@lru_cache(maxsize=_COMPILED)
def _template(replacement: str, groups: int, literal: bool):
    """An XPath replacement string for a pattern of ``groups`` groups as a
    Python one, or ``ERROR`` for one XPath refuses. ``$0`` is the match and
    ``$N`` the Nth group, nothing where the pattern has no such group or it
    matched nothing; digits that make a number past the last group, and past
    9, are text. ``literal``, flag ``q``, takes all of it as text."""
    if literal:
        return replacement.replace("\\", r"\\")
    out, at = [], 0
    for m in _REPLACEMENT.finditer(replacement):
        out.append(replacement[at : m.start()])
        at = m.end()
        digits, escaped = m.groups()
        if digits is not None:
            number = read = 0
            for digit in map(int, digits):
                if number * 10 + digit > max(groups, 9):
                    break
                number, read = number * 10 + digit, read + 1
            out.append((rf"\g<{number}>" if number <= groups else "") + digits[read:])
        elif escaped is not None:
            out.append(escaped.replace("\\", r"\\"))
        else:
            return ERROR
    return "".join(out) + replacement[at:]
