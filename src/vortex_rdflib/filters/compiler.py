"""SPARQL expressions compiled to functions of their variables' term views.

Every expression has one evaluation here, whatever clause it stands in: a
FILTER's conjunct (:func:`compile_fast`), a BIND, a SELECT expression, an ORDER
BY or an aggregate's argument (:func:`compile_value`) and an operand that reads
none of a block's variables (:func:`constant`) are compiled alike. The leaves
answer as SPARQL 1.1 does (:mod:`.values`, :mod:`.functions`).

What is not compiled is rdflib's to evaluate: ``EXISTS``, the calls that make a
new value each time (``RAND``, ``UUID``, ``STRUUID``, ``BNODE``), an
application's function that takes the expression unevaluated (``raw``), and a
variable an application bound to something that is no RDF term.
"""

from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, NamedTuple

from rdflib.plugins.sparql import operators as sparql_operators
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import SPARQLError
from rdflib.term import Literal, URIRef

from ..nodes import field, term_class, var_like
from ..terms import XSD_STRING, TermView, term_of, view_of
from . import columns, exprs, extensions, functions, numeric, values
from .errors import ERROR
from .values import FALSE, TRUE

_KIND_LEAVES = frozenset({*exprs.KIND_BUILTINS, "Builtin_BOUND"})

#: The functions registered with rdflib by IRI, its own casts among them, and
#: its cast. rdflib keeps the registry private: without it every call of a
#: function by its IRI is rdflib's.
_REGISTERED = getattr(sparql_operators, "_CUSTOM_FUNCTIONS", None)
_CAST = getattr(sparql_operators, "default_cast", None)


class _NotFast(Exception):
    """The expression is rdflib's to evaluate."""


class Derived(NamedTuple):
    """An operand of a conjunct compiled apart (:func:`compile_fast`): a
    largest subexpression that reads one of the conjunct's variables and no
    other variable. ``index`` is that variable's place in the env, ``key``
    the subexpression's :func:`~.exprs.value_key`, ``value`` its value for
    the one-tuple of that variable's view (``(view,) -> value``, as
    :func:`compile_value` answers: a term view or ``ERROR``),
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


def _const(value):
    return lambda env: value


def _as_term(value):
    """An operand as a function reads it: an unbound operand or an error is
    ``ERROR``, a comparison's bool the ``xsd:boolean`` term it is, and a term
    view itself."""
    if value is None or value is ERROR:
        return ERROR
    if value is True:
        return TRUE
    if value is False:
        return FALSE
    return value


def _strict(fn, operands: list):
    """``fn``, a function of term views, over the values ``operands``
    compute: an unbound operand or an error in any is an error (§17.2)."""
    if len(operands) == 1:
        (one,) = operands

        def unary(env):
            a = _as_term(one(env))
            return a if a is ERROR else fn(a)

        return unary
    if len(operands) == 2:
        left, right = operands

        def binary(env):
            a, b = _as_term(left(env)), _as_term(right(env))
            return ERROR if a is ERROR or b is ERROR else fn(a, b)

        return binary

    def call(env):
        read = [_as_term(operand(env)) for operand in operands]
        return ERROR if any(value is ERROR for value in read) else fn(*read)

    return call


def _and(parts):
    """``&&`` (§17.2): false when any operand is false, else an error when
    any errs, else true."""

    def fn(env):
        answer = True
        for part in parts:
            r = values.truth(part(env))
            if r is False:
                return False
            if r is ERROR:
                answer = ERROR
        return answer

    return fn


def _or(parts):
    """``||`` (§17.2): true when any operand is true, else an error when any
    errs, else false."""

    def fn(env):
        answer = False
        for part in parts:
            r = values.truth(part(env))
            if r is True:
                return True
            if r is ERROR:
                answer = ERROR
        return answer

    return fn


def _is_in(negate: bool, left, items: list):
    """``A IN (B, ...)``, which is ``A = B || ...``: true when one comparison
    holds, an error when none does and one errs (§17.4.1.9); ``NOT IN`` is its
    negation, an error included."""

    def fn(env):
        a = _as_term(left(env))
        if a is ERROR:
            return ERROR
        answer = negate
        for item in items:
            b = _as_term(item(env))
            r = ERROR if b is ERROR else values.value_eq(a, b)
            if r is True:
                return not negate
            if r is ERROR:
                answer = ERROR
        return answer

    return fn


#: The operators of an add-expr and of a mul-expr (§17.3), each XPath's
#: function of two numbers; a division of decimals by zero is ``ERROR``.
_ARITHMETIC = {
    "+": lambda a, b: numeric.add(a, b, False),
    "-": lambda a, b: numeric.add(a, b, True),
    "*": numeric.multiply,
    "/": numeric.divide,
}


def _number(value):
    """An operand of arithmetic as the ``(rank, value)`` it contributes,
    where it is a well-typed number, else the term it is or ``ERROR``."""
    value = _as_term(value)
    if value is ERROR:
        return ERROR
    return numeric.numeric_operand(value) or value


def _arithmetic(first, steps: list):
    """``+`` and ``-``, or ``*`` and ``/``, left to right (§17.3): numbers
    promoted to the wider of their types (:data:`_ARITHMETIC`), which stay
    values from one step to the next, or a date, a time or a duration and
    another (:func:`.extensions.add`); anything else is a type error."""

    def fn(env):
        total = _number(first(env))
        for op, of_numbers, operand in steps:
            value = _number(operand(env))
            if total is ERROR or value is ERROR:
                return ERROR
            if type(total) is tuple and type(value) is tuple:
                total = of_numbers(total, value)
            elif type(total) is tuple or type(value) is tuple:
                return ERROR
            else:
                total = extensions.add(op, total, value)
        return numeric.number_term(total) if type(total) is tuple else total

    return fn


def _applied(function: Callable, *operands: TermView):
    """An application's ``function`` of its operands' terms, as rdflib calls
    it: an ``SPARQLError`` or a ``TypeError`` is a type error, as is an answer
    that is no RDF term; any other exception is the application's own, and
    ends the query."""
    try:
        return view_of(function(*map(term_of, operands)))
    except (SPARQLError, TypeError):
        return ERROR


class _Compiler:
    """Compiles expression nodes to ``env -> value``, where ``env`` is the
    tuple of term views of ``variables`` (``None`` for an unbound one) and the
    value is a term view, a bool, ``None`` (unbound) or ``ERROR``. ``consts``
    maps the context-bound variables to their rdflib terms; every other
    variable is unbound. ``ctx`` is the query's context, whose BASE ``IRI``
    resolves against.

    ``viewed`` are the indexes of the variables the compiled expression reads
    views of. With ``apart``, every operand of one variable is compiled apart
    into ``derived`` (:class:`Derived`); with ``each``, nothing is evaluated
    ahead, so that every evaluation calls an application's function again."""

    def __init__(self, variables: Sequence, consts: dict, ctx, apart=False, each=False):
        self.slots = {v: i for i, v in enumerate(variables)}
        self.consts, self.ctx, self.each = consts, ctx, each
        self.derived: list[Derived] | None = [] if apart else None
        self.viewed: set[int] = set()

    def value(self, node):
        """``node`` compiled. One that reads none of the variables is
        evaluated once, here (but for ``each``)."""
        if var_like(node):
            index = self.slots.get(node)
            if index is not None:
                self.viewed.add(index)
                return lambda env: env[index]
            return _const(self._bound_view(node))
        if term_class(node) in (Literal, URIRef):
            return _const(view_of(node))
        if not isinstance(node, CompValue):
            raise _NotFast
        names = exprs.expr_vars(node)
        if not self.each and not any(v in self.slots for v in names):
            return self._once(node)
        if self.derived is not None and len(names) == 1:
            return self._apart(node, names[0], self.derived)
        return self._node(node)

    def operands(self, nodes) -> list:
        """A list of operands (:func:`.exprs.operand_list`), each compiled."""
        return [self.value(node) for node in exprs.operand_list(nodes)]

    def _bound_view(self, var):
        """A context-bound variable's view, ``None`` for an unbound one."""
        term = self.consts.get(var)
        try:
            return None if term is None else view_of(term)
        except TypeError as error:  # no RDF term
            raise _NotFast from error

    def _once(self, node):
        """``node``, which reads none of the variables, as its value; one that
        fails (a pattern ``re`` cannot compile, an application's function)
        fails where a row is tested, if any is."""
        evaluate = self._node(node)
        try:
            return _const(evaluate(()))
        except Exception:  # noqa: BLE001 - raised again by whoever evaluates it
            return evaluate

    def _apart(self, node, var, derived: list[Derived]):
        """``node``, an operand of the one variable ``var``, compiled apart
        (:class:`Derived`): its value is read from the env past the variables'
        views where the caller puts it there, and computed otherwise. Two
        operands of one key and one variable share one place. One whose key
        does not hash, which no table can be keyed by, is compiled in
        place."""
        index, key = self.slots[var], exprs.value_key(node, var)
        try:
            hash(key)
        except TypeError:
            return self._node(node)
        k = next((k for k, d in enumerate(derived) if d.index == index and d.key == key), None)
        if k is None:
            k, inner = len(derived), _Compiler((var,), {}, self.ctx)._node(node)
            spelled, read = spelled_value(node, var), number_read(node, var)
            derived.append(
                Derived(index, key, lambda env: _as_term(inner(env)), spelled=spelled, read=read)
            )
        at, value = len(self.slots) + k, derived[k].value
        return lambda env: env[at] if len(env) > at else value((env[index],))

    def _node(self, node):
        name = node.name
        if name in _OPERATORS and field(node, "other") is None:
            # An expression's production wraps a bare operand.
            return self.value(field(node, "expr"))
        if name in _FORMS:
            return _FORMS[name](self, node)
        if name not in functions.STRICT:
            raise _NotFast
        fields, fn = functions.STRICT[name]
        given = [field(node, at) for at in fields]
        return _strict(fn, [self.value(operand) for operand in given if operand is not None])

    # --- the functional forms (§17.4.1) and the operators (§17.3) ---

    def _relation(self, node):
        op, left = field(node, "op"), self.value(field(node, "expr"))
        other = field(node, "other")
        if op in ("IN", "NOT IN"):
            return _is_in(op == "NOT IN", left, self.operands(other))
        return _strict(partial(values.compare, op), [left, self.value(other)])

    def _calculation(self, node):
        others, ops = field(node, "other"), field(node, "op")
        ops = ops if isinstance(ops, list) else [ops]
        steps = zip(ops, map(_ARITHMETIC.__getitem__, ops), self.operands(others), strict=True)
        return _arithmetic(self.value(field(node, "expr")), list(steps))

    def _connected(self, node):
        join = _and if node.name == "ConditionalAndExpression" else _or
        return join([self.value(field(node, "expr")), *self.operands(field(node, "other"))])

    def _negation(self, node):
        inner = self.value(field(node, "expr"))
        return lambda env: values.logical_not(values.truth(inner(env)))

    def _is_bound(self, node):
        """``BOUND``, the one function of an unbound operand."""
        arg = self.value(field(node, "arg"))
        return lambda env: arg(env) is not None

    def _if(self, node):
        test, then, otherwise = [self.value(field(node, f"arg{i}")) for i in (1, 2, 3)]

        def fn(env):
            r = values.truth(test(env))
            return ERROR if r is ERROR else (then if r else otherwise)(env)

        return fn

    def _coalesce(self, node):
        """The first operand that is bound and no error."""
        parts = self.operands(field(node, "arg"))

        def fn(env):
            for part in parts:
                value = part(env)
                if value is not None and value is not ERROR:
                    return value
            return ERROR

        return fn

    def _concat(self, node):
        return _strict(functions.concat, self.operands(field(node, "arg")))

    def _iri(self, node):
        iri = functions.iri_of(getattr(self.ctx, "prologue", None))
        return _strict(iri, [self.value(field(node, "arg"))])

    def _now(self, node):
        return _const(functions.now())

    def _call(self, node):
        """A function called by its IRI: a cast (§17.5, :func:`.values.cast`),
        where the function registered for that IRI is rdflib's own, or an
        application's, called with its operands' terms. An IRI no function is
        registered for, and a cast of anything but one operand, are
        errors."""
        target = _cast_target(node)
        operands = self.operands(field(node, "expr"))
        if target is not None:
            if len(operands) != 1:
                return _const(ERROR)
            return _strict(partial(values.cast, target), operands)
        if _REGISTERED is None:
            raise _NotFast
        function, raw = _REGISTERED.get(field(node, "iri"), (None, False))
        if function is None:
            return _const(ERROR)
        if raw:
            raise _NotFast
        return _strict(partial(_applied, function), operands)


#: The operators that rdflib's parser leaves around a bare operand too.
_OPERATORS = frozenset(
    {
        "RelationalExpression",
        "AdditiveExpression",
        "MultiplicativeExpression",
        "ConditionalAndExpression",
        "ConditionalOrExpression",
    }
)

#: The expressions that are no strict function of their operands' terms, by
#: the name of rdflib's node.
_FORMS: dict[str, Callable] = {
    "RelationalExpression": _Compiler._relation,
    "AdditiveExpression": _Compiler._calculation,
    "MultiplicativeExpression": _Compiler._calculation,
    "ConditionalAndExpression": _Compiler._connected,
    "ConditionalOrExpression": _Compiler._connected,
    "UnaryNot": _Compiler._negation,
    "Builtin_BOUND": _Compiler._is_bound,
    "Builtin_IF": _Compiler._if,
    "Builtin_COALESCE": _Compiler._coalesce,
    "Builtin_CONCAT": _Compiler._concat,
    "Builtin_IRI": _Compiler._iri,
    "Builtin_URI": _Compiler._iri,
    "Builtin_NOW": _Compiler._now,
    "Function": _Compiler._call,
}


def _cast_target(node) -> str | None:
    """The type a ``Function`` node casts its operand to, one of
    :data:`.values.CAST_TYPES`, where the function rdflib's evaluator calls
    for its IRI is rdflib's own cast; ``None`` for a function an application
    registered under that IRI, and any other."""
    if _CAST is None or _REGISTERED is None or getattr(node, "name", None) != "Function":
        return None
    iri = field(node, "iri")
    own = str(iri) in values.CAST_TYPES and _REGISTERED.get(iri, (None,))[0] is _CAST
    return str(iri) if own else None


def calls_application(expr) -> bool:
    """Whether ``expr`` calls a function an application registered, whose
    answers to the same operands may differ from one call to the next."""
    return any(_cast_target(call) is None for call in exprs.calls(expr))


def _cast_operand(node) -> tuple[str | None, Any]:
    """``(target, operand)`` of a cast of one operand (:func:`_cast_target`),
    ``(None, None)`` for any other expression."""
    target = _cast_target(node)
    operands = [] if target is None else exprs.operand_list(field(node, "expr"))
    return (target, operands[0]) if len(operands) == 1 else (None, None)


def _variable_cast(node, var) -> tuple[str, bool] | None:
    """``(target, of_string)`` where ``node`` casts the variable ``var`` to
    the type ``target``, any of :data:`.values.CAST_TYPES` but xsd:string, or
    casts its string, ``STR(var)`` or ``xsd:string(var)`` (``of_string``);
    ``None`` for any other expression. Each cast is rdflib's own
    (:func:`_cast_target`), as the compiled expression reads it."""
    target, operand = _cast_operand(node)
    if target is None or target == XSD_STRING:
        return None
    if getattr(operand, "name", None) == "Builtin_STR":
        inner, string = XSD_STRING, field(operand, "arg")
    else:
        inner, string = _cast_operand(operand)
    of_string = inner == XSD_STRING
    of = string if of_string else operand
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
    expr, variables: tuple, consts: dict, derived: list | None = None, ctx=None
) -> Callable[[tuple], bool] | None:
    """Compile ``expr``, a FILTER's conjunct, into a predicate
    ``env -> bool`` over the term views of ``variables`` (in order): whether
    its effective boolean value is true, which an error is not. ``None`` when
    the expression is rdflib's to evaluate. ``consts`` maps the visible
    ctx-bound variables to their rdflib terms; every other variable is
    unbound.

    With ``derived``, a list, an expression of two of ``variables`` or more
    has each of its operands of one variable compiled apart, appended to
    ``derived`` (:class:`Derived`): the predicate reads that operand's
    value from the env past the variables' views, where the caller puts it
    — once per term, as ``filters`` does per code — and computes it where
    the env stops at the views. A variable only such operands read needs no
    view in an env that carries their values."""
    apart = derived is not None and sum(v in variables for v in exprs.expr_vars(expr)) > 1
    compiler = _Compiler(variables, consts, ctx, apart)
    try:
        node = compiler.value(expr)
    except _NotFast:
        return None
    if derived is not None and compiler.derived is not None:
        derived.extend(d._replace(viewed=d.index in compiler.viewed) for d in compiler.derived)
    return lambda env: values.truth(node(env)) is True


def compile_value(
    expr, variables: tuple, consts: dict, ctx=None, each: bool = False
) -> Callable | None:
    """Compile ``expr`` into ``env -> value`` over the term views of
    ``variables`` (in order), as :func:`compile_fast` does: the value is the
    term view the expression evaluates to (a comparison's the
    ``xsd:boolean`` it is), or ``ERROR`` for an error or an unbound result.
    ``None`` when the expression is rdflib's to evaluate. ``each`` is for a
    caller that reads a new value on every evaluation
    (:func:`calls_application`): a call whose operands are constants is then
    made on each, not once."""
    compiler = _Compiler(variables, consts, ctx, each=each)
    try:
        node = compiler.value(expr)
    except _NotFast:
        return None
    return lambda env: _as_term(node(env))


def constant(node, consts: dict, ctx=None) -> TermView | None:
    """The term view an operand evaluates to that reads no variable but the
    context-bound ones (``consts``); ``None`` for an error, and for one that
    reads another variable or that is rdflib's to evaluate."""
    if any(v not in consts for v in exprs.expr_vars(node)):
        return None
    try:
        value = _as_term(_Compiler((), consts, ctx).value(node)(()))
    except Exception:  # noqa: BLE001 - it fails where a row is tested, too
        return None
    return None if value is ERROR else value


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
