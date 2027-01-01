"""The native boundary (:mod:`vortex_rdflib.boundary`): every call into
vortex-rdf's store and term dictionary goes through it, which checks the
query's cancel token before each call and each pull of an iterator one
returns, traces them while the query is traced, and counts them while the
counters are on — and hands back the bare handles when nothing observes."""

import ast
import cProfile
import pstats
import weakref
from pathlib import Path

import pytest
from tests.support import file_codes
from vortex_rdf import serialize_rdf

from vortex_rdflib import Cancelled, CancelToken, VortexRdflibStore, boundary, cancel_scope
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"


class _Watched:
    """An iterator the native handle returned, as an object that a weak
    reference can watch."""

    def __init__(self, inner):
        self._inner = inner

    def __next__(self):
        return next(self._inner)


class _Spy:
    """The native handle with every call recorded as ``(name, keywords)`` and
    every iterator one returned watched in ``returned``."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[tuple[str, dict]] = []
        self.returned: list[weakref.ref] = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            self.calls.append((name, kwargs))
            result = attr(*args, **kwargs)
            if hasattr(result, "__next__"):
                result = _Watched(result)
                self.returned.append(weakref.ref(result))
            return result

        return call

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def _file(tmp_path, quads: bool = False, layout: str = "dictionary") -> str:
    source = tmp_path / ("data.nq" if quads else "data.nt")
    graph = f" <{EX}g1>" if quads else ""
    lines = [f"<{EX}s{i}> <{EX}p> <{EX}o{i}>{graph} ." for i in range(20)]
    if quads:
        lines += [f"<{EX}s{i}> <{EX}p> <{EX}o{i}> <{EX}g2> ." for i in range(10)]
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / f"data-{layout}.vortex"
    options = {"format": "nquads"} if quads else {}
    serialize_rdf(str(source), str(out), layout=layout, **options)
    return str(out)


def _spied(path: str, **kwargs) -> tuple[VortexRdflibStore, _Spy]:
    store = VortexRdflibStore(path, **kwargs)
    spy = _Spy(store._opened().native)
    store._opened().native = spy  # ty: ignore[invalid-assignment]
    return store, spy


SCAN = (None, f"<{EX}p>", None, None)


def _cancelled() -> CancelToken:
    token = CancelToken()
    token.cancel()
    return token


def test_bare_handles_when_nothing_observes(tmp_path):
    store = VortexRdflibStore(_file(tmp_path))
    store._opened()
    assert boundary.native(store) is store._opened().native
    assert boundary.term_dict(store) is file_codes(store).term_dict


#: Every native call the package makes, over a scan or two.
CALLS = {
    "count_quads": lambda native: native.count_quads(*SCAN),
    "count_quads_many": lambda native: native.count_quads_many([SCAN, SCAN], lookahead=1),
    "match_codes": lambda native: native.match_codes(*SCAN, limit=5),
    "match_codes_many": lambda native: native.match_codes_many([SCAN, SCAN], lookahead=1),
    "match_code_chunks": lambda native: native.match_code_chunks(*SCAN, batch_rows=8),
    "match_column_chunks": lambda native: native.match_column_chunks(*SCAN, batch_rows=8),
}


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("name", CALLS)
def test_every_call_checks_the_token_first(tmp_path, name, in_memory):
    """Under a token a call goes through with the keywords it was given; once
    the token is cancelled it raises before the native call, through a handle
    taken before as through a new one."""
    store, spy = _spied(_file(tmp_path), in_memory=in_memory)
    CALLS[name](boundary.native(store))
    with cancel_scope(CancelToken()) as token:
        native = boundary.native(store)
        CALLS[name](native)
        assert spy.calls == [spy.calls[0]] * 2
        token.cancel()
        for handle in (native, boundary.native(store)):
            with pytest.raises(Cancelled):
                CALLS[name](handle)
    assert spy.names() == [name, name]


@pytest.mark.parametrize("name", ["match_codes_many", "match_code_chunks", "match_column_chunks"])
def test_every_pull_checks_the_token_first(tmp_path, name):
    """The answers of a batch and the chunks of a match check the token of
    the query that asked for them before each pull, after its block too. Once
    it is cancelled every pull raises, so that no reader takes what it has
    for the whole, and the native iterator is let go."""
    store, spy = _spied(_file(tmp_path))
    with cancel_scope(CancelToken()) as token:
        pulled = CALLS[name](boundary.native(store))
    assert next(pulled)
    (returned,) = spy.returned
    assert returned() is not None
    token.cancel()
    for _ in range(2):
        with pytest.raises(Cancelled):
            next(pulled)
    assert returned() is None


def test_a_string_fallback_read_checks_the_token(tmp_path):
    store, spy = _spied(_file(tmp_path, layout="default"))
    store._union_has_repeats()  # the file's one-time check, outside the scope
    spy.calls.clear()
    with cancel_scope(_cancelled()), pytest.raises(Cancelled):
        list(store.triples((None, None, None)))
    assert spy.calls == []


def test_none_passes_through_with_counters_on(tmp_path, monkeypatch):
    store = VortexRdflibStore(_file(tmp_path, layout="default"))
    store._opened()
    monkeypatch.setattr(SETTINGS, "counters", True)
    assert boundary.native(store).match_code_chunks(*SCAN) is None


def test_the_union_check_stops_when_cancelled(tmp_path):
    """The one-time check whether some triple is in two graphs makes native
    calls of its own, each of which checks the token."""
    store, spy = _spied(_file(tmp_path, quads=True), in_memory=False)
    with cancel_scope(_cancelled()), pytest.raises(Cancelled):
        store._union_has_repeats()
    assert spy.calls == []


def _python_frames(method, *pattern) -> list[str]:
    """The Python functions ``method(*pattern)`` runs, by name (no builtins)."""
    profile = cProfile.Profile()
    profile.enable()
    method(*pattern)
    profile.disable()
    stats = pstats.Stats(profile).get_stats_profile().func_profiles
    return sorted(name for name, entry in stats.items() if entry.file_name != "~")


def test_a_one_shot_call_under_a_token_costs_one_frame(tmp_path):
    """Under a cancel token a one-shot call, which a probe join makes once
    per row, runs no helper between the proxy and the native call."""
    store = VortexRdflibStore(_file(tmp_path))
    point = (f"<{EX}s7>", f"<{EX}p>", None, None)
    with cancel_scope(CancelToken()):
        native = boundary.native(store)
        assert _python_frames(native.count_quads, *point) == ["count_quads"]
        assert _python_frames(native.match_codes, *SCAN) == ["match_codes"]


def test_the_boundary_imports_nothing_from_the_pushdown():
    """The native boundary sits below the pushdown, which calls it: the
    trace helpers it uses are the trace module's, so loading it never
    reaches into a pushdown package still being initialised."""
    tree = ast.parse(Path(boundary.__file__).read_text(encoding="utf-8"))
    imported = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert not [module for module in imported if "pushdown" in module]
