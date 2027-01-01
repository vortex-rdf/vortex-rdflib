"""The fast route: a whitelist of expression shapes compiled to a predicate
over the term views of a conjunct's variables (:func:`compile_fast`). Every
leaf answers as SPARQL 1.1 does (:mod:`.values`); a comparison the
specification leaves to the implementation (values of an XML Schema type it
names no operator for) is left ``UNKNOWN`` for rdflib's evaluator.
"""

from collections.abc import Callable
from functools import partial
from typing import Any, NamedTuple

from rdflib.plugins.sparql import operators as sparql_operators
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.term import Literal, URIRef

from ..nodes import field, term_class, var_like
from ..terms import BLANK, IRI, LITERAL, TermView, view_of
from . import columns, exprs, values
from .values import (
    ERROR,
    FALSE,
    RDF_LANGSTRING,
    RDF_NIL,
    TRUE,
    UNKNOWN,
    XSD_STRING,
)

_KIND_LEAVES = frozenset({*exprs.KIND_BUILTINS, "Builtin_BOUND"})


class _NotFast(Exception):
    """The expression is outside the whitelist; the conjunct takes the
    generic route for every value."""


class Derived(NamedTuple):
    """An operand of a conjunct compiled apart (:func:`compile_fast`): a
    largest subexpression that reads one of the conjunct's variables and no
    other variable. ``index`` is that variable's place in the env, ``key``
    the subexpression's :func:`~.exprs.value_key`, ``value`` its value for
    the one-tuple of that variable's view (``(view,) -> value``, as
    :func:`compile_value` answers: a term view, ``ERROR`` or ``UNKNOWN``),
    and ``viewed`` whether the predicate reads the view elsewhere too: where
    no operand does, an env that carries the operands' values needs no view
    at ``index``. ``spelled`` is the subexpression's value at a term's
    spelling, without its view, where :func:`spelled_value` reads it, else
    ``None``, and ``read`` how the dictionary's value columns hold it, where
    :func:`number_read` reads it there, else ``None``."""

    index: int
    key: tuple
    value: Callable
    viewed: bool = True
    spelled: Callable[[str], Any] | None = None
    read: columns.NumberRead | None = None


class _Slots(dict):
    """The env index of each variable of a conjunct (the dict) and, while its
    operands of one variable are compiled apart, their list (``derived``),
    the number of variables (``width``), past which the env carries their
    values, and the indexes of the variables read otherwise (``viewed``)."""

    __slots__ = ("derived", "width", "viewed")


def _const(value):
    return lambda env: value


def _as_term(value):
    """An operand as a function reads it — the operand protocol: an unbound
    operand or an error is ``ERROR``, a comparison's bool the
    ``xsd:boolean`` term it is, and a term view or ``UNKNOWN`` itself."""
    if value is None or value is ERROR:
        return ERROR
    if value is True:
        return TRUE
    if value is False:
        return FALSE
    return value


def _strict(fn, arg):
    """``fn``, a function of one term view, over the operand ``arg``
    computes (:func:`_as_term`): an error is an error, and an operand this
    route cannot evaluate leaves the call to rdflib's evaluator."""

    def apply(env):
        a = _as_term(arg(env))
        return a if a is ERROR or a is UNKNOWN else fn(a)

    return apply


def _strict2(fn, left, right):
    """``fn``, a function of two term views, over two operands: an error in
    either is an error (a function of an error is one, §17.3), else an
    operand this route cannot evaluate leaves the call to rdflib's
    evaluator."""

    def apply(env):
        a, b = left(env), right(env)
        if a is None or a is ERROR or b is None or b is ERROR:
            return ERROR
        if a is UNKNOWN or b is UNKNOWN:
            return UNKNOWN
        return fn(_as_term(a), _as_term(b))

    return apply


def _view(term):
    """A context-bound term's view; a value no view holds leaves the
    conjunct to rdflib's evaluator."""
    try:
        return view_of(term)
    except TypeError as error:
        raise _NotFast from error


def _folded(node, consts: dict):
    """A subexpression without block variables the whitelist leaves
    undecided, evaluated once by rdflib (:func:`values.fold`); one rdflib
    cannot evaluate leaves the conjunct to its evaluator."""
    value = values.fold(node, consts)
    if value is None:
        raise _NotFast
    return value if value is ERROR else view_of(value)


def _compile(node, slots: dict, consts: dict):
    """Compile an expression node to ``env -> value`` where ``env`` is the
    tuple of term views of the conjunct's block variables (``None`` for an
    unbound variable) and the value is a term view, a bool, ``None``
    (unbound), ``ERROR`` or ``UNKNOWN``. ``consts`` maps the context-bound
    variables to rdflib terms. A subexpression that reads no block variable
    is evaluated once, here: by the whitelist, else by rdflib."""
    if var_like(node):
        if node in slots:
            index = slots[node]
            if type(slots) is _Slots:
                slots.viewed.add(index)
            return lambda env: env[index]
        term = consts.get(node)
        return _const(None if term is None else _view(term))
    if term_class(node) in (Literal, URIRef):
        return _const(view_of(node))
    if not isinstance(node, CompValue):
        raise _NotFast
    names = exprs.expr_vars(node)
    if not any(v in slots for v in names):
        try:
            value = _compile_node(node, slots, consts)(())
        except _NotFast:
            value = UNKNOWN
        return _const(_folded(node, consts) if value is UNKNOWN else value)
    if type(slots) is _Slots and len(names) == 1 and not exprs.is_impure(node):
        return _derive(node, names[0], slots, consts)
    return _compile_node(node, slots, consts)


def _derive(node, var, slots: _Slots, consts: dict):
    """``node``, an operand of the one variable ``var``, compiled apart
    (:class:`Derived`): its value is read from the env past the variables'
    views where the caller puts it there, and computed otherwise. Two
    operands of one key and one variable share one place. One whose key
    does not hash, which no table can be keyed by, is compiled in place."""
    index, key = slots[var], exprs.value_key(node, var)
    try:
        hash(key)
    except TypeError:
        return _compile_node(node, slots, consts)
    derived = slots.derived
    at = next(
        (slots.width + k for k, d in enumerate(derived) if d.index == index and d.key == key),
        None,
    )
    if at is None:
        # Over the variable's view alone, a plain dict: nothing inside it is
        # compiled apart.
        inner = _compile_node(node, {var: 0}, consts)

        def value(alone):
            return _as_term(inner(alone))

        at = slots.width + len(derived)
        spelled, read = spelled_value(node, var), number_read(node, var)
        derived.append(Derived(index, key, value, spelled=spelled, read=read))
    else:
        value = derived[at - slots.width].value
    return lambda env: env[at] if len(env) > at else value((env[index],))


def _compile_node(node, slots: dict, consts: dict):
    name = node.name
    if name == "RelationalExpression":
        return _compile_relational(node, slots, consts)
    if name in _ARITHMETIC:
        return _compile_arithmetic(node, slots, consts)
    if name in ("ConditionalAndExpression", "ConditionalOrExpression"):
        other = field(node, "other")
        if other is None:
            raise _NotFast
        parts = [_compile(x, slots, consts) for x in [field(node, "expr"), *other]]
        return _and(parts) if name == "ConditionalAndExpression" else _or(parts)
    if name == "UnaryNot":
        inner = _compile(field(node, "expr"), slots, consts)
        return lambda env: values.logical_not(values.truth(inner(env)))
    if name == "Builtin_BOUND":
        target = field(node, "arg")
        if not var_like(target):
            raise _NotFast
        arg = _compile(target, slots, consts)
        return lambda env: _bound(arg(env))
    one_arg = _ONE_ARG.get(name)
    if one_arg is not None:
        return _strict(one_arg, _compile(field(node, "arg"), slots, consts))
    two_args = _TWO_ARGS.get(name)
    if two_args is not None:
        a = _compile(field(node, "arg1"), slots, consts)
        b = _compile(field(node, "arg2"), slots, consts)
        return _strict2(two_args, a, b)
    if name == "Builtin_REGEX":
        return _compile_regex(node, slots, consts)
    if name == "Function":
        return _compile_cast(node, slots, consts)
    raise _NotFast


def _and(parts):
    """``&&`` (§17.2): false when any operand is false, else an error when
    any errs, else true."""

    def fn(env):
        pending = None
        for part in parts:
            r = values.truth(part(env))
            if r is False:
                return False
            if r is not True and pending is not UNKNOWN:
                pending = r
        return True if pending is None else pending

    return fn


def _or(parts):
    """``||`` (§17.2): true when any operand is true, else an error when any
    errs, else false."""

    def fn(env):
        pending = None
        for part in parts:
            r = values.truth(part(env))
            if r is True:
                return True
            if r is not False and pending is not UNKNOWN:
                pending = r
        return False if pending is None else pending

    return fn


#: The operators of an add-expr and of a mul-expr (§17.3), each XPath's
#: function of two numbers (:func:`values.add`, :func:`values.multiply`,
#: :func:`values.divide`); a division of decimals by zero is ``ERROR``.
_ARITHMETIC = {
    "AdditiveExpression": {
        "+": lambda a, b: values.add(a, b, False),
        "-": lambda a, b: values.add(a, b, True),
    },
    "MultiplicativeExpression": {"*": values.multiply, "/": values.divide},
}


def _compile_arithmetic(node, slots, consts):
    """Compile ``+`` and ``-``, or ``*`` and ``/``, left to right (§17.3):
    numbers promoted to the wider of their types (:data:`_ARITHMETIC`),
    anything else a type error."""
    others, first_operand = field(node, "other"), field(node, "expr")
    if others is None:
        # The add-expr and mul-expr productions wrap a bare operand; rdflib's
        # own evaluator returns `expr` unchanged, so compile straight through.
        return _compile(first_operand, slots, consts)
    others = others if isinstance(others, list) else [others]
    operators = field(node, "op")
    operators = operators if isinstance(operators, list) else [operators]
    functions = _ARITHMETIC[node.name]
    if len(others) != len(operators) or any(op not in functions for op in operators):
        raise _NotFast
    first = _compile(first_operand, slots, consts)
    steps = [
        (functions[op], _compile(part, slots, consts))
        for op, part in zip(operators, others, strict=True)
    ]

    def fn(env):
        total = _number(first(env))
        if total is ERROR or total is UNKNOWN:
            return total
        for operation, operand in steps:
            value = _number(operand(env))
            if value is ERROR or value is UNKNOWN:
                return value
            total = operation(total, value)
            if total is ERROR:
                return total
        return values.number_term(total)

    return fn


def _compile_relational(node, slots, consts):
    op, other = field(node, "op"), field(node, "other")
    if other is None:
        raise _NotFast
    left = _compile(field(node, "expr"), slots, consts)
    if op in ("IN", "NOT IN"):
        others = other
        if not isinstance(others, list):
            others = [] if others == RDF_NIL else [others]
        items = [_compile(x, slots, consts) for x in others]
        negate = op == "NOT IN"

        def fn_in(env):
            # A IN (B, ...) is A = B || ...: true when one comparison holds,
            # an error when none does and one errs (§17.4.1.9); NOT IN is its
            # negation, an error included.
            a = _as_term(left(env))
            if a is ERROR or a is UNKNOWN:
                return a
            pending = None
            for item in items:
                b = _as_term(item(env))
                r = b if b is ERROR or b is UNKNOWN else values.value_eq(a, b)
                if r is True:
                    return not negate
                if r is not False and pending is not UNKNOWN:
                    pending = r
            return negate if pending is None else pending

        return fn_in
    if op not in ("=", "!=", "<", ">", "<=", ">="):
        raise _NotFast
    right = _compile(other, slots, consts)
    return _strict2(partial(values.compare, op), left, right)


def _is_kind(kind: str):
    return lambda a: a.kind == kind


def _is_numeric(a):
    return values.numeric_value(a) is not None


def _bound(a):
    """``BOUND``, the one function of an unbound operand."""
    if a is UNKNOWN:
        return UNKNOWN
    return a is not None


def _datatype(a):
    if a.kind != LITERAL:
        return ERROR
    if a.lang:
        return TermView(IRI, RDF_LANGSTRING)
    return TermView(IRI, a.dt or XSD_STRING)


def _lang(a):
    if a.kind != LITERAL:
        return ERROR
    return TermView(LITERAL, a.lang or "")


def _str(a):
    """``STR``: an IRI's string or a literal's lexical form as written; a
    blank node has none (§17.4.2.5)."""
    if a.kind == BLANK:
        return ERROR
    return TermView(LITERAL, a.lex)


def _number(value):
    """An operand of arithmetic as the ``(rank, value)`` it contributes:
    only a well-typed numeric literal is a number (§17.3), so any other
    value — unbound, an error, a comparison's bool — is ``ERROR``; one this
    route cannot evaluate stays ``UNKNOWN``."""
    if value is UNKNOWN:
        return UNKNOWN
    operand = values.numeric_operand(value) if isinstance(value, TermView) else None
    return ERROR if operand is None else operand


def _lang_matches(tag, range_):
    """``langMatches``: RFC 4647 basic filtering (§17.4.3.13), over two
    simple literals. ``*`` matches any non-empty tag; another range matches a
    tag equal to it or starting with it and a hyphen, case-insensitively."""
    if not (values.simple_literal(tag) and values.simple_literal(range_)):
        return ERROR
    text, wanted = tag.lex.lower(), range_.lex.lower()
    if text == "":
        return False
    if wanted == "*":
        return True
    return text == wanted or text.startswith(wanted + "-")


def _str_op(op: Callable[[str, str], bool]):
    """A string function of two string literals (§17.4.3), the second's
    language tag, if any, the first's (argument compatibility,
    §17.4.3.1.2)."""

    def fn(a, b):
        if not (values.string_like(a) and values.string_like(b)):
            return ERROR
        if b.lang and a.lang != b.lang:
            return ERROR
        return op(a.lex, b.lex)

    return fn


_ONE_ARG = {
    **{name: _is_kind(kind) for name, kind in exprs.KIND_BUILTINS.items()},
    "Builtin_isNUMERIC": _is_numeric,
    "Builtin_DATATYPE": _datatype,
    "Builtin_LANG": _lang,
    "Builtin_STR": _str,
}


_TWO_ARGS = {
    "Builtin_LANGMATCHES": _lang_matches,
    "Builtin_STRSTARTS": _str_op(str.startswith),
    "Builtin_STRENDS": _str_op(str.endswith),
    "Builtin_CONTAINS": _str_op(lambda a, b: b in a),
    "Builtin_sameTerm": values.same_term,
}


def _compile_regex(node, slots, consts):
    """``REGEX`` with a pattern and flags that read no block variable, read
    as XPath's ``fn:matches`` (:func:`.values.regex_spec`): a pattern or
    flags every call errs on make it an error; a pattern ``re`` cannot
    compile, or one read per row, leaves the conjunct to rdflib's
    evaluator."""
    spec = values.regex_spec(node, consts)
    if spec is None:
        raise _NotFast
    if spec is ERROR:
        return _const(ERROR)
    text = _compile(field(node, "text"), slots, consts)
    search = spec.regex.search

    def fn(env):
        # Only a string literal has a text (§17.4.3.14): any other value —
        # unbound, an error, a comparison's bool — is an error.
        a = text(env)
        if a is UNKNOWN:
            return UNKNOWN
        return search(a.lex) is not None if values.string_like(a) else ERROR

    return fn


def _compile_cast(node, slots, consts):
    """An XSD cast of one operand (§17.5, :func:`.values.cast`), while the
    function rdflib's evaluator calls for its IRI is rdflib's own cast
    (:func:`_cast_target`); any other call is left to rdflib's evaluator."""
    target = _cast_target(node)
    if target is None:
        raise _NotFast
    return _strict(partial(values.cast, target), _compile(field(node, "expr")[0], slots, consts))


def _cast_target(node) -> str | None:
    """The type a ``Function`` node casts its one operand to, where the
    function rdflib's evaluator calls for its IRI is rdflib's own cast to
    one of :data:`.values.CAST_TYPES`; ``None`` for a function an
    application registered under that IRI, any other function, and a call
    of another arity."""
    if getattr(node, "name", None) != "Function":
        return None
    iri, args = field(node, "iri"), field(node, "expr")
    # rdflib keeps its registry and its cast private; without them, every
    # call is rdflib's.
    registered = getattr(sparql_operators, "_CUSTOM_FUNCTIONS", {}).get(iri)
    own = getattr(sparql_operators, "default_cast", None)
    if (
        str(iri) not in values.CAST_TYPES
        or own is None
        or registered is None
        or registered[0] is not own
        or field(node, "distinct")
        or not isinstance(args, list)
        or len(args) != 1
    ):
        return None
    return str(iri)


def _variable_cast(node, var) -> tuple[str, bool] | None:
    """``(target, of_string)`` where ``node`` casts the variable ``var`` to
    the type ``target``, any of :data:`.values.CAST_TYPES` but xsd:string, or
    casts its string, ``STR(var)`` or ``xsd:string(var)`` (``of_string``);
    ``None`` for any other expression. Each cast is rdflib's own
    (:func:`_cast_target`), as the compiled expression reads it."""
    target = _cast_target(node)
    if target is None or target == values.XSD_STRING:
        return None
    (of,) = field(node, "expr")
    of_string = True
    if getattr(of, "name", None) == "Builtin_STR":
        of = field(of, "arg")
    elif _cast_target(of) == values.XSD_STRING:
        (of,) = field(of, "expr")
    else:
        of_string = False
    return (target, of_string) if var_like(of) and of == var else None


def spelled_value(node, var) -> Callable[[str], Any] | None:
    """The value of ``node``, an expression of the variable ``var``, at a term
    of ``var``'s, read from the term's spelling without its view
    (vortex-rdflib#94), where ``node`` casts ``var``'s string
    (:func:`_variable_cast`): ``T(xsd:string(var))`` or ``T(STR(var))``
    (:func:`.values.spelled_cast`), as BSBM BI Q5 and Q8 read a price;
    ``None`` for any other expression."""
    found = _variable_cast(node, var)
    if found is None:
        return None
    target, of_string = found
    return values.spelled_cast(target) if of_string else None


def number_read(node, var) -> columns.NumberRead | None:
    """How the dictionary's value columns answer ``node``, an expression of
    the variable ``var`` read as a number (:func:`.columns.column_numbers`,
    vortex-rdflib#69): ``var`` itself, or a cast to xsd:float or xsd:double
    of it or of its string (:func:`_variable_cast`); ``None`` for any other
    expression, which is computed from the term."""
    if var_like(node):
        return columns.NumberRead() if node == var else None
    found = _variable_cast(node, var)
    if found is None:
        return None
    target, of_string = found
    rank = values.binary_rank(target)
    return None if rank is None else columns.NumberRead(rank, of_string)


def compile_fast(
    expr, variables: tuple, consts: dict, derived: list | None = None
) -> Callable | None:
    """Compile ``expr`` into a predicate ``env -> True | False | UNKNOWN``
    over the term views of ``variables`` (in order), or ``None`` when the
    expression is outside the whitelist. ``consts`` maps the visible
    ctx-bound variables to their rdflib terms; every other variable is
    unbound.

    With ``derived``, a list, an expression of two of ``variables`` or more
    has each of its operands of one variable compiled apart, appended to
    ``derived`` (:class:`Derived`): the predicate reads that operand's
    value from the env past the variables' views, where the caller puts it
    — once per term, as ``filters`` does per code — and computes it where
    the env stops at the views. A variable only such operands read needs no
    view in an env that carries their values."""
    slots: dict = {v: i for i, v in enumerate(variables)}
    if derived is not None and sum(v in slots for v in exprs.expr_vars(expr)) > 1:
        slots = _Slots(slots)
        slots.derived, slots.width, slots.viewed = [], len(variables), set()
    try:
        node = _compile(expr, slots, consts)
    except _NotFast:
        return None
    if type(slots) is _Slots and derived is not None:
        derived.extend(d._replace(viewed=d.index in slots.viewed) for d in slots.derived)

    def predicate(env):
        r = values.truth(node(env))
        return False if r is ERROR else r

    return predicate


def compile_value(expr, variables: tuple, consts: dict) -> Callable | None:
    """Compile ``expr`` into ``env -> value`` over the term views of
    ``variables`` (in order), as :func:`compile_fast` does: the value is the
    term view the expression evaluates to (a comparison's the
    ``xsd:boolean`` it is), ``ERROR`` for an error or an unbound result, or
    ``UNKNOWN`` where rdflib's evaluator decides. ``None`` when the
    expression is outside the whitelist."""
    slots = {v: i for i, v in enumerate(variables)}
    try:
        node = _compile(expr, slots, consts)
    except _NotFast:
        return None
    return lambda env: _as_term(node(env))


class Operand(NamedTuple):
    """An operand of a :class:`Compared`: ``index`` is the place of the one
    variable it reads among the conjunct's, and ``derived`` the operand
    compiled apart (:class:`Derived`) where it computes a value from that
    variable, ``None`` where it is the variable itself."""

    index: int
    derived: Derived | None = None


class Compared(NamedTuple):
    """A conjunct that is one comparison, ``op`` (``= != < > <= >=``), of two
    operands, ``left`` and ``right``, each reading one of the conjunct's two
    variables (:class:`Operand`)."""

    op: str
    left: Operand
    right: Operand


def compared(expr, variables: tuple, derived: list) -> Compared | None:
    """``expr``, a conjunct of ``variables`` whose operands of one variable
    :func:`compile_fast` compiled apart into ``derived``, as a
    :class:`Compared`, or ``None``: anything but one comparison, or one
    whose operands do not read one of two variables each, the variable
    itself or an operand of it compiled apart."""
    if len(variables) != 2 or getattr(expr, "name", None) != "RelationalExpression":
        return None
    op, other = field(expr, "op"), field(expr, "other")
    if op not in ("=", "!=", "<", ">", "<=", ">=") or other is None:
        return None
    left = _operand(field(expr, "expr"), variables, derived)
    right = _operand(other, variables, derived)
    if left is None or right is None or left.index == right.index:
        return None
    return Compared(op, left, right)


def _operand(node, variables: tuple, derived: list) -> Operand | None:
    """``node`` as an :class:`Operand` of ``variables``: a variable of
    theirs, or an expression of one of them alone that is among the
    ``derived``; ``None`` for anything else."""
    if var_like(node):
        return Operand(variables.index(node)) if node in variables else None
    if not isinstance(node, CompValue):
        return None
    names = exprs.expr_vars(node)
    if len(names) != 1 or names[0] not in variables:
        return None
    index, key = variables.index(names[0]), exprs.value_key(node, names[0])
    return next((Operand(index, d) for d in derived if d.index == index and d.key == key), None)


def is_kind_only(expr) -> bool:
    """Whether the fast predicate only needs each variable's term kind."""
    if var_like(expr):
        return False  # a bare variable is evaluated as a term
    if not isinstance(expr, CompValue):
        return True
    name = expr.name
    if name in _KIND_LEAVES:
        return var_like(field(expr, "arg"))
    if name in ("ConditionalAndExpression", "ConditionalOrExpression"):
        other = field(expr, "other")
        return other is not None and all(is_kind_only(x) for x in [field(expr, "expr"), *other])
    if name == "UnaryNot":
        return is_kind_only(field(expr, "expr"))
    return False
