"""The perf gate's BSBM cells (``bench.bsbm.cell``).

The cells run the official Explore streams, and a reduced Business
Intelligence stream, on the flagship configuration, a store with the by-copy
index. A template is flagged only when every pair of rounds flags it the same
way, and any answer that differs between runs is a mismatch.
"""

import json
from collections import Counter

import pytest
from bench.bsbm import cell, streams
from bench.bsbm.run_stream import run
from bench.bsbm.streams import load_streams
from tests.bsbm_tiny import write_prepared
from vortex_rdf import VortexRdfStore


def test_the_store_carries_the_by_copy_index(tmp_path):
    prepared = write_prepared(tmp_path / "bsbm", warmup_mixes=1, mixes=1)
    store = tmp_path / "store.vortex"
    cell.prepare(str(prepared), str(store))
    opened = VortexRdfStore(str(store))
    assert opened.layout() == "dictionary" and opened.indexes() == ["secondary-by-copy"]


def test_runs_over_the_store_compare_cleanly_with_themselves(tmp_path):
    prepared = write_prepared(tmp_path / "bsbm", warmup_mixes=1, mixes=2)
    store = str(tmp_path / "store.vortex")
    cell.prepare(str(prepared), store)
    warmup, measured = load_streams(prepared)
    runs = [run(store, in_memory, warmup, measured) for in_memory in (False, True)]
    assert all("minflt" in r for one in runs for r in one["results"])
    out = cell.compare(runs, runs)
    templates = {q["q"] for q in measured}
    assert {(c["residency"], c["template"], c["mode"]) for c in out["cells"]} == {
        (where, q, mode)
        for where in ("file", "in-memory")
        for q in templates
        for mode in cell.MODES
    }
    assert out["mismatches"] == [] and not cell.flagged(out)


def official_bi(warmup_mixes: int, mixes: int) -> tuple[list[dict], list[dict]]:
    """Streams of the official Business Intelligence mix, each text its query's number."""
    mix = list(streams.BI_MIX)
    texts = [f"query {k}" for k in range(len(mix) * (warmup_mixes + mixes))]
    return streams.split_streams(texts, mix, warmup_mixes, mixes)


def test_the_bi_cell_drops_q6_and_q8_cuts_q2_and_warms_up_once_per_template():
    """The BI cell's streams are cut from the official ones: no Q6, which runs
    past the 30 s query timeout, no Q8, whose ORDER BY rdflib cannot evaluate,
    Q2 (about 10 s an instance) cut to its first five measured instances, and
    each kept template's first warm-up instance (vortex-rdf/vortex-rdflib#31)."""
    warmup, measured = official_bi(2, 10)
    cell_warmup, cell_measured = cell.bi_streams(warmup, measured)
    assert [(q["i"], q["q"]) for q in cell_warmup] == [
        (0, 1),
        (1, 3),
        (2, 2),
        (4, 4),
        (5, 5),
        (11, 7),
    ]
    assert Counter(q["q"] for q in cell_measured) == {1: 10, 2: 5, 3: 10, 4: 10, 5: 30, 7: 20}
    # The official instances themselves, in their order.
    kept = {q["i"] for q in cell_measured}
    assert cell_measured == [q for q in measured if q["i"] in kept]
    assert [q for q in cell_measured if q["q"] == 2] == [q for q in measured if q["q"] == 2][:5]


def test_bi_streams_writes_the_cell_streams_of_a_bi_directory(tmp_path):
    bi = write_prepared(tmp_path / "bi", warmup_mixes=2, mixes=10, usecase="bi")
    out = tmp_path / "cell"
    assert cell.main(["bi-streams", str(bi), str(out)]) == 0
    assert load_streams(out) == cell.bi_streams(*load_streams(bi))


def test_bi_streams_refuses_a_directory_of_another_use_case(tmp_path, capsys):
    explore = write_prepared(tmp_path / "explore", warmup_mixes=1, mixes=1)
    with pytest.raises(SystemExit):
        cell.main(["bi-streams", str(explore), str(tmp_path / "cell")])
    assert "--usecase bi" in capsys.readouterr().err
    assert not (tmp_path / "cell").exists()


def stream_run(in_memory: bool, ms: float, *, digest: str = "d", faults: int = 1000) -> dict:
    """A run_stream output: two templates, five answered instances each, ``ms`` per instance."""
    results = [
        {
            "q": q,
            "i": 10 * q + k,
            "mix": 0,
            "prep_ns": 0,
            "exec_ns": ms * 1e6,
            "rows": 1,
            "digest": digest,
            "minflt": faults,
        }
        for q in (1, 2)
        for k in range(5)
    ]
    return {"in_memory": in_memory, "results": results, "partial": False, "mixes_done": 1}


def verdicts(out: dict) -> set[str | None]:
    return {c["verdict"] for c in out["cells"]}


def test_a_template_is_flagged_only_when_every_pair_of_rounds_flags_it():
    base = [stream_run(False, 10.0) for _ in range(4)]
    slower = [stream_run(False, 12.0) for _ in range(4)]
    assert verdicts(cell.compare(base, slower)) == {"REGRESSION"}
    # Slower in the first pair of rounds only, as a run's position can make it.
    once = [stream_run(False, ms) for ms in (12.0, 12.0, 10.0, 10.0)]
    assert verdicts(cell.compare(base, once)) == {"within"}
    out = cell.compare(base, slower)
    assert cell.flagged(out)


def test_page_faults_must_shift_in_every_pair():
    base = [stream_run(True, 10.0, faults=1_300) for _ in range(4)]
    more = [stream_run(True, 10.0, faults=4_700) for _ in range(4)]
    out = cell.compare(base, more)
    assert {c["faults"] for c in out["cells"]} == {"MORE FAULTS"} and cell.flagged(out)
    half = [stream_run(True, 10.0, faults=f) for f in (4_700, 4_700, 1_300, 1_300)]
    assert {c["faults"] for c in cell.compare(base, half)["cells"]} == {"within"}


def test_an_answer_that_differs_or_a_timeout_is_a_mismatch():
    base = [stream_run(False, 10.0)]
    other = stream_run(False, 10.0)
    other["results"][3]["digest"] = "e"
    assert cell.compare(base, [other])["mismatches"] == ["instance 13 answered 2 ways"]
    late = stream_run(False, 10.0)
    late["results"][0] = {"q": 1, "i": 10, "mix": 0, "timeout": True, "elapsed_ns": 3e10}
    out = cell.compare(base, [late])
    assert out["mismatches"] == ["instance 10 (Q1) timed out, file"] and cell.flagged(out)


def test_the_sides_pair_round_for_round_per_residency():
    with pytest.raises(ValueError, match="pair by round"):
        cell.compare([stream_run(False, 10.0)] * 2, [stream_run(False, 10.0)])


def test_check_fails_only_on_something_flagged(tmp_path):
    def write(name: str, payload: dict) -> str:
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    a = ",".join(write(f"a{r}.json", stream_run(False, 10.0)) for r in range(4))
    same = ",".join(write(f"s{r}.json", stream_run(False, 10.2)) for r in range(4))
    slower = ",".join(write(f"b{r}.json", stream_run(False, 13.0)) for r in range(4))
    assert cell.main(["compare", a, same, "--check"]) == 0
    assert cell.main(["compare", a, slower, "--check"]) == 1
    assert cell.main(["compare", a, slower]) == 0  # a report, unless asked to gate
