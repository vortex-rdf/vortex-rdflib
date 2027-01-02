"""Walking FILTER expression trees: the variables an expression names, whether
it holds a MINUS or an EXISTS, an impure builtin, the key of an expression
of one variable, the top-level conjuncts of a ``&&`` chain, and the two
variables an equality equates. An EXISTS
body is walked in its translated form.
"""

from collections.abc import Iterator

from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.term import URIRef, Variable

from ..nodes import field, term_class, var_like
from ..terms import BLANK, IRI, LITERAL

_IMPURE = frozenset({"Builtin_RAND", "Builtin_UUID", "Builtin_STRUUID", "Builtin_BNODE"})


#: The builtins that test a term's kind, and the kind each is true for.
KIND_BUILTINS = {
    "Builtin_isIRI": IRI,
    "Builtin_isURI": IRI,
    "Builtin_isBLANK": BLANK,
    "Builtin_isLITERAL": LITERAL,
}


_EXISTS = ("Builtin_EXISTS", "Builtin_NOTEXISTS")

#: How rdflib's parser spells an empty list of operands, ``IN ()`` say.
_NIL = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#nil")


def operand_list(nodes) -> list:
    """The operands a field holds where the grammar has a list of them."""
    if isinstance(nodes, list):
        return nodes
    return [] if nodes is None or nodes == _NIL else [nodes]


def _walk(node) -> Iterator[object]:
    """Every node reachable from ``node``, itself first, depth first in the
    order the tree holds them: through an expression's arguments (a
    ``CompValue``'s items but its ``_vars``), lists, tuples and a dict's
    keys (a VALUES row names its variables there). One generator walks the
    whole tree, off a stack, so a FILTER compiled per query pays no frame
    per node.

    An EXISTS body is walked in its translated form, the instance attribute
    rdflib keeps beside the parse tree under the key: rdflib pulls the
    body's FILTERs out of that parse tree, so only the translation still
    holds them."""
    stack = [node]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, CompValue):
            body = getattr(node, "graph", None) if node.name in _EXISTS else None
            if isinstance(body, CompValue):
                stack.append(body)
                continue
            stack.extend(
                dict.__getitem__(node, key) for key in reversed(node.keys()) if key != "_vars"
            )
        elif isinstance(node, dict):
            stack.extend(reversed(node))
        elif isinstance(node, (list, tuple)):
            stack.extend(reversed(node))


def _nodes(tree, names) -> Iterator[CompValue]:
    """Every node of ``tree`` whose name is among ``names``."""
    return (n for n in _walk(tree) if isinstance(n, CompValue) and n.name in names)


def _holds(tree, names) -> bool:
    """Whether ``tree`` has a node whose name is among ``names``. A call
    without operands, ``RAND()`` say, is an empty mapping, and false itself."""
    return next(_nodes(tree, names), None) is not None


def expr_vars(node) -> list:
    """The variable-like terms an expression references, in first-seen
    order, an EXISTS body's included."""
    return list(dict.fromkeys(n for n in _walk(node) if var_like(n)))


def has_minus(node) -> bool:
    """Whether an algebra tree or an expression holds a MINUS, one in an
    EXISTS body included."""
    return _holds(node, ("Minus",))


def has_exists(node) -> bool:
    """Whether an expression holds an EXISTS or a NOT EXISTS."""
    return _holds(node, _EXISTS)


def is_impure(node) -> bool:
    """Whether an expression calls a builtin that draws anew on each call
    (``RAND``, ``UUID``, ``STRUUID``, ``BNODE``), one in an EXISTS body
    included."""
    return _holds(node, _IMPURE)


def calls(node) -> Iterator[CompValue]:
    """Every call of a function by its IRI in an expression, a cast's too."""
    return _nodes(node, ("Function",))


#: What :func:`value_key` puts for the variable an expression reads.
_THE_VARIABLE = ("?",)


def value_key(node, var) -> tuple:
    """A key of ``node``, an expression of the one variable ``var``, that
    another expression has when it computes the same value from that
    variable's term: the same tree with ``var`` abstracted (a ``CompValue``'s
    items but its ``_vars``, lists and tuples alike, every other leaf its type
    and itself). Two expressions with one key give one value for one term,
    whatever variable each reads."""
    if isinstance(node, CompValue):
        items = tuple(
            (key, value_key(dict.__getitem__(node, key), var)) for key in node if key != "_vars"
        )
        return (node.name, items)
    if isinstance(node, (list, tuple)):
        return ("()", tuple(value_key(item, var) for item in node))
    if var_like(node) and node == var:
        return _THE_VARIABLE
    return (type(node).__name__, node)


def flatten_and(expr, out: list) -> list:
    if (
        isinstance(expr, CompValue)
        and expr.name == "ConditionalAndExpression"
        and (other := field(expr, "other"))
    ):
        for x in [field(expr, "expr"), *other]:
            flatten_and(x, out)
    else:
        out.append(expr)
    return out


def equated_pair(expr) -> tuple | None:
    """``(a, b, same_term)`` for ``?a = ?b`` (``same_term`` false) or
    ``sameTerm(?a, ?b)`` (true), two distinct variables as written; ``None``
    for any other expression."""
    if not isinstance(expr, CompValue):
        return None
    if expr.name == "RelationalExpression" and field(expr, "op") == "=":
        pair, same_term = (field(expr, "expr"), field(expr, "other")), False
    elif expr.name == "Builtin_sameTerm":
        pair, same_term = (field(expr, "arg1"), field(expr, "arg2")), True
    else:
        return None
    if any(term_class(side) is not Variable for side in pair) or pair[0] == pair[1]:
        return None
    return (*pair, same_term)


def exists_shape(expr):
    """``(negate, body)`` when a conjunct is ``EXISTS {..}``, ``NOT EXISTS
    {..}`` or either under one ``!``; ``None`` otherwise. ``body`` is the
    translated group, which rdflib keeps as an instance attribute."""
    negate = False
    node = expr
    if isinstance(node, CompValue) and node.name == "UnaryNot":
        negate = True
        node = field(node, "expr")
    if isinstance(node, CompValue) and node.name in _EXISTS:
        body = getattr(node, "graph", None)
        if not isinstance(body, CompValue):
            return None
        return (negate != (node.name == "Builtin_NOTEXISTS"), body)
    return None
