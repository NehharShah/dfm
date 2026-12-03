"""Selective checks during edits (#23): narrow inside the loop, full where it counts.

The unrelated suite in these fixtures leaves a hit in `UNRELATED_RUNS` every time it runs, so
the number of lines in that file counts whole-suite runs exactly; anything that is not lines of
that file happened because the run was scoped to what the edit could have broken."""

import os
from pathlib import Path

import pytest

from dfm.benchmark import ABLATIONS
from dfm.config import ConfigOverrides, DFMConfig
from dfm.orchestration.agent import AgentLoop, TaskOutcome, VerificationLedger
from dfm.orchestration.runtime import Runtime
from tests.helpers import DONE, FIX, ScriptedCoder

UNRELATED = (
    "from pathlib import Path\n"
    "\n"
    "\n"
    "def test_unrelated_leaves_a_trace():\n"
    '    Path("UNRELATED_RUNS").open("a").write("hit\\n")\n'
    "    assert True\n"
)
MARKER = "UNRELATED_RUNS"
SHIM_OK = """#!/bin/sh
[ -f TYPE_OK ] && exit 0
echo "TYPE_ERROR: TYPE_OK is missing" >&2
exit 1
"""


def suite_runs(repo: Path) -> int:
    marker = repo / MARKER
    return len(marker.read_text().splitlines()) if marker.exists() else 0


async def run(
    repo: Path,
    coder: ScriptedCoder,
    *,
    settings: dict[str, object] | None = None,
    **kw: object,
) -> tuple[TaskOutcome, Runtime]:
    overrides = ConfigOverrides(offline=True, settings=settings or {})
    rt = Runtime.create(repo, request="fix the failing test", mode="implement", overrides=overrides)
    loop = AgentLoop(rt, coder=coder, **kw)  # type: ignore[arg-type]
    outcome = await loop.run("fix the failing test")
    await rt.close(outcome.session_status, outcome.summary)
    return outcome, rt


def prepare(calc_repo: Path, git) -> Path:  # type: ignore[no-untyped-def]
    """The failing calc fixture plus an unrelated suite that records every run of itself."""
    (calc_repo / "tests").mkdir(exist_ok=True)
    (calc_repo / "tests" / "test_unrelated.py").write_text(UNRELATED)
    git(calc_repo, "add", ".")
    git(calc_repo, "commit", "-qm", "unrelated suite")
    return calc_repo


def test_results_carry_scope_time_fingerprint_and_go_stale() -> None:
    ledger = VerificationLedger()
    green = ledger.record("tests pass", "pytest", 0, True, "1 passed", scope="targeted")
    red = ledger.record(
        "tests run", "pytest", 1, False, "1 failed", scope="full", fingerprint="ab12"
    )
    assert green.recorded_at > 0 and green.fingerprint == "" and green.scope == "targeted"
    assert red.fingerprint == "ab12"

    ledger.record("type check / compile", "pyright", 0, True, scope="static")
    ledger.invalidate_tests()  # what an edit does

    assert ledger.verified() == []  # an older green never counts for the current tree
    assert all(e.stale for e in ledger.entries if e.ok)  # passes go stale; a failure stays a fact
    assert not red.stale
    assert "stale" in ledger.entries[0].detail
    assert ledger.failed() == [red]  # failures are kept for the report, stale or not
    fresh = ledger.record("tests pass", "pytest", 0, True, "1 passed", scope="full")
    assert ledger.verified() == [fresh]  # only the result recorded after the edit


def test_defaults_favor_targeted_checks_and_the_ablation_flips_them() -> None:
    config = DFMConfig()
    assert config.verification.inner_scope == "targeted"
    assert config.verification.inner_time_s == 120
    assert config.verification.full_run_budget == 8
    assert ABLATIONS["+per-edit-tests"]["verification.inner_scope"] == "full"
    assert "verification.inner_scope" not in ABLATIONS["coder"]  # the default strategy


async def test_the_loop_reruns_only_the_failing_test_not_the_whole_suite(
    calc_repo: Path, git, home: Path
) -> None:  # type: ignore[no-untyped-def]
    repo = prepare(calc_repo, git)
    coder = ScriptedCoder(
        {**FIX, "replace": "return a * b"},  # wrong first: still red, but now for a new reason
        {**FIX, "search": "return a * b"},  # the fix, against the line as it is now
        DONE,
    )
    outcome, rt = await run(repo, coder)
    assert outcome.status == "completed", outcome.report()
    events = rt.store.load(rt.session.id).events
    started = [e for e in events if e.get("type") == "test_started"]
    full = [e for e in started if e.get("scope") == "full"]
    targeted = [e for e in started if e.get("scope") == "targeted"]
    assert len(full) == 2, [e["argv"] for e in started]  # baseline and final verification only
    assert targeted and all(any("::" in part for part in e["argv"]) for e in targeted), (
        "targeted runs name the failing test"
    )
    assert suite_runs(repo) == 2  # the unrelated suite ran twice: never per edit
    # the exact failure and its scope reached the model between the edits
    assert "test_add" in coder.prompts[1]
    passed = [
        e for e in outcome.verified if e.claim == "tests pass" and e.scope == "full" and not e.stale
    ]
    assert passed, [e.claim for e in outcome.verified]  # the required final check did run
    assert passed[0].fingerprint  # measured against the changed files, named
    # the report says how broad each piece of evidence is (#23: targeted vs full)
    text = outcome.report()
    assert "tests pass [full]" in text
    assert "tests pass [targeted]" in text


async def test_the_whole_suite_after_every_edit_is_just_a_setting(
    calc_repo: Path, git, home: Path
) -> None:  # type: ignore[no-untyped-def]
    repo = prepare(calc_repo, git)
    coder = ScriptedCoder(
        {**FIX, "replace": "return a * b"}, {**FIX, "search": "return a * b"}, DONE
    )
    outcome, rt = await run(
        repo, coder, settings={"verification.inner_scope": "full"}
    )  # what the `+per-edit-tests` benchmark ablation sets
    assert outcome.status == "completed", outcome.report()
    events = rt.store.load(rt.session.id).events
    started = [e for e in events if e.get("type") == "test_started"]
    assert len([e for e in started if e.get("scope") == "full"]) == 4  # baseline + 2 edits + final
    assert not [e for e in started if e.get("scope") == "targeted"]
    assert suite_runs(repo) == 4  # the legacy strategy, disprovable by count


async def test_a_multi_file_run_reports_what_it_skipped_until_final_verification(
    calc_repo: Path, git, home: Path
) -> None:  # type: ignore[no-untyped-def]
    """Green start, two files touched, no type check configured: nothing runs per edit, and the
    model is told coverage happens at the end rather than being left to assume it."""
    repo = prepare(calc_repo, git)
    (repo / "src/calc/ops.py").write_text("def add(a, b):\n    return a + b\n")  # already green
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixed before")
    coder = ScriptedCoder(
        {
            "action": "patch",
            "reason": "same line, context only",
            "path": "src/calc/ops.py",
            "search": "    return a + b\n",
            "replace": "    return a + b  # touched\n",
        },
        {"action": "create", "reason": "second file", "path": "NOTES.md", "content": "notes\n"},
        DONE,
    )
    outcome, rt = await run(repo, coder)
    assert outcome.status == "completed", outcome.report()
    assert sorted(outcome.changed) == ["NOTES.md", "src/calc/ops.py"]  # the multi-file task
    events = rt.store.load(rt.session.id).events
    started = [e for e in events if e.get("type") == "test_started"]
    full = [e for e in started if e.get("scope") == "full"]
    static = [e for e in started if e.get("scope") == "static"]
    assert len(full) == 2  # baseline and final only, despite two inner edits
    assert len(static) == 2  # the cheap checks: one per edit (python's compileall)
    assert "Type check after the edit" in coder.prompts[2]
    assert suite_runs(repo) == 2  # the unrelated suite: never per edit
    assert any(e.claim == "tests pass" and e.scope == "full" for e in outcome.verified)


async def test_a_failing_type_check_falls_back_to_repair_with_its_exact_output(
    calc_repo: Path, git, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """[tool.pyright] configured, a shim on PATH standing in for it: the edit is checked by
    type check alone (the suite is never touched per edit), a failure keeps its exact output,
    and the repair loop runs the same bounded way."""
    repo = prepare(calc_repo, git)
    (repo / "src/calc/ops.py").write_text("def add(a, b):\n    return a + b\n")
    text = (repo / "pyproject.toml").read_text()
    (repo / "pyproject.toml").write_text(text + "\n[tool.pyright]\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "green with a type check")
    shim_bin = tmp_path / "shim-bin"
    shim_bin.mkdir()
    shim = shim_bin / "pyright"
    shim.write_text(SHIM_OK)
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim_bin}:{os.environ['PATH']}")
    coder = ScriptedCoder(
        {"action": "create", "reason": "first", "path": "OTHER.md", "content": "x\n"},
        {
            "action": "create",
            "reason": "the check wants this",
            "path": "TYPE_OK",
            "content": "ok\n",
        },
        DONE,
    )
    outcome, rt = await run(repo, coder)
    assert outcome.status == "completed", outcome.report()
    events = rt.store.load(rt.session.id).events
    started = [e for e in events if e.get("type") == "test_started"]
    assert started[0].get("scope") == "full"  # the baseline
    static = [e for e in started if e.get("scope") == "static"]
    assert static and len(static) == 2  # one per edit, no suite between them
    assert suite_runs(repo) == 2  # baseline and final verification, as promised in the note
    assert "TYPE_ERROR: TYPE_OK is missing" in coder.prompts[1]  # the exact error, verbatim
    assert any(e.claim == "type check after edit" for e in outcome.verified)


async def test_the_inner_full_suite_budget_stops_spending_and_says_so(
    calc_repo: Path, git, home: Path
) -> None:  # type: ignore[no-untyped-def]
    repo = prepare(calc_repo, git)
    coder = ScriptedCoder(
        {**FIX, "replace": "return a * b"}, {**FIX, "search": "return a * b"}, DONE
    )
    outcome, rt = await run(
        repo,
        coder,
        settings={"verification.inner_scope": "full", "verification.full_run_budget": 1},
    )
    events = rt.store.load(rt.session.id).events
    full = [e for e in events if e.get("type") == "test_started" and e.get("scope") == "full"]
    assert len(full) == 3  # baseline + one budgeted edit + final verification (outside budget)
    assert "full-suite budget" in coder.prompts[2]
    assert outcome.status == "completed", outcome.report()
