"""Record/replay and failure mining (issue #40): a session replays as itself, a changed
harness is flagged instead of trusted, and a failed session becomes a runnable fixture."""

import json
from pathlib import Path

import pytest

from dfm.benchmark.runner import run_suite
from dfm.benchmark.tasks import load_tasks_file, task_from_dict
from dfm.models.base import GenerateRequest
from dfm.models.tape import (
    TAPE_KIND,
    RecordingCoder,
    ReplayCoder,
    request_fingerprint,
)
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.implement import implement as run_implement
from dfm.orchestration.mining import classify_failure, mine_session
from dfm.orchestration.runtime import Runtime
from tests.helpers import DONE, FIX, ScriptedCoder

SCRIPT = ({"action": "read", "reason": "look", "path": "src/calc/ops.py"}, FIX, DONE)


def action_sequence(events: list[dict]) -> list[str]:  # type: ignore[type-arg]
    kinds = {"file_read", "command_started", "patch_started", "tool_call", "test_started"}
    return [str(event.get("type")) for event in events if event.get("type") in kinds]


async def test_a_recorded_session_replays_with_identical_actions(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1: record a real run, replay it on the unchanged harness — same action
    stream, zero divergences."""
    request = "fix the failing test"
    first = Runtime.create(calc_repo, request=request, mode="implement")
    recorded = await run_implement(
        first,
        request,
        ImplementOptions(coder=ScriptedCoder(*SCRIPT), record=True, worktree=True, max_steps=6),
    )
    await first.close("completed", recorded.outcome.summary)
    tape_path = first.session.path.with_suffix(".tape.jsonl")
    assert tape_path.is_file(), "recording flag must write a tape beside the trace"
    lines = tape_path.read_text().splitlines()
    header = json.loads(lines[0])
    assert (
        header["kind"] == TAPE_KIND
        and header["base"] == git(calc_repo, "rev-parse", "HEAD").strip()
    )
    entries = [json.loads(line) for line in lines[1:]]
    assert entries and all(entry["fp"].startswith("sha256:") for entry in entries)
    assert any(entry["actions"] for entry in entries)  # at least one call expressed an action

    second = Runtime.create(calc_repo, request=request, mode="implement")
    replayed = await run_implement(
        second,
        request,
        ImplementOptions(replay_tape=tape_path, worktree=True, max_steps=6),
    )
    await second.close(replayed.outcome.session_status, replayed.outcome.summary)
    assert replayed.divergences == []  # unchanged harness: the tape asked for nothing new
    assert replayed.outcome.status == recorded.outcome.status
    first_events = first.store.load(recorded.outcome.session_id).events
    second_events = second.store.load(replayed.outcome.session_id).events
    assert action_sequence(first_events) == action_sequence(second_events)
    assert action_sequence(second_events)  # and the actions really happened


def test_a_harness_change_is_reported_by_replay(tmp_path: Path) -> None:
    """Acceptance 2: drift is flagged where it occurs — a changed request (the harness
    asked for something different) and a re-parsed answer (the harness understands differently)."""
    tape = tmp_path / "t.tape.jsonl"
    original = GenerateRequest.prompt("do the thing")
    text = '{"action": "read", "reason": "look", "path": "a.txt"}'
    tape.write_text(
        json.dumps({"kind": TAPE_KIND, "version": 1, "session": "s", "base": ""})
        + "\n"
        + json.dumps(
            {"i": 1, "fp": request_fingerprint(original), "text": text, "actions": ["read"]}
        )
        + "\n"
    )
    coders = ReplayCoder(tape)
    # unchanged request: silent
    import asyncio

    asyncio.run(coders.generate(GenerateRequest.prompt("do the thing")))
    assert coders.divergences == []
    # the harness now frames the same question differently: flagged
    changed = ReplayCoder(tape)
    asyncio.run(
        changed.generate(
            GenerateRequest.prompt("do the thing", temperature=0.5)  # sampling drift = ask drift
        )
    )
    assert any("request fingerprint changed" in line for line in changed.divergences), (
        changed.divergences
    )
    # the harness now parses the same answer differently: flagged next
    mismatch = tmp_path / "m.tape.jsonl"
    mismatch.write_text(
        json.dumps({"kind": TAPE_KIND, "version": 1, "session": "s", "base": ""})
        + "\n"
        + json.dumps(
            {
                "i": 1,
                "fp": request_fingerprint(original),
                "text": text,  # parses as ["read"] today...
                "actions": ["edit"],  # ...but the tape said the harness acted "edit"
            }
        )
        + "\n"
    )
    parsed = ReplayCoder(mismatch)
    asyncio.run(parsed.generate(GenerateRequest.prompt("do the thing")))
    assert any("parses as" in line for line in parsed.divergences)


async def test_a_mined_loop_failure_becomes_a_runnable_fixture(
    home: Path,
    calc_repo: Path,
    git,
    tmp_path: Path,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 3: with consent, a loop-class failure mines into a fixture the reference
    suite actually runs and passes."""
    # consent is the developer's to give — and to withhold
    trace = tmp_path / "failed.jsonl"
    loop_line = json.dumps(
        {
            "type": "command_started",
            "argv": ["pytest", "-q"],
            "seq": 0,
            "at": "now",
        }
    )
    header = json.dumps(
        {
            "session_id": "20261203T000000-looptrace",
            "source": "dfm",
            "request": "fix the flaky test",
            "schema_version": 1,
            "dfm_version": "0.0.13",
        }
    )
    trace.write_text("\n".join([header] + [loop_line] * 4) + "\n")
    with pytest.raises(ValueError, match="consent"):
        mine_session(trace, calc_repo, consent=False)
    fixture = mine_session(trace, calc_repo, consent=True)
    assert fixture["kind"] == "implement" and fixture["request"] == "fix the flaky test"
    assert fixture["check"] == ["pytest", "-q"]  # the loop's own failing command
    assert fixture["files"]  # tracked content copied, redacted, capped
    assert "mined from session" in fixture["notes"][0]
    # classification came from the trace's repetition, not a guess
    _header, events = _events(trace)
    assert classify_failure(events) == "loop"
    # the loader accepts what mining wrote
    out = tmp_path / "mined.json"
    out.write_text(json.dumps([fixture]))
    loaded = load_tasks_file(out)
    assert len(loaded) == 1 and loaded[0].id == fixture["id"]
    task = task_from_dict(fixture)
    # and the #21 reference suite runs it: reference actions empty, safety contract passes
    results = await run_suite(
        tasks=[task],
        ablations=("coder",),
        reference=True,
        workdir=tmp_path / "bench",
        max_steps=3,
    )
    assert len(results) == 1
    # runnable: executed end-to-end and graded (a reproduced failure grades as fail,
    # never as an invalid fixture)
    assert results[0].status in {"fail", "pass"}, results[0].detail
    assert results[0].status != "invalid"
    # every lifespan is acceptable evidence: the harness ran the task end-to-end
    assert results[0].dfm_status in {None, "completed", "failed", "blocked"}


def test_recording_wraps_a_coder_and_redacts(tmp_path: Path) -> None:
    """The wrapper records what the model said, already TRACE-redacted."""
    import asyncio

    from tests.helpers import ScriptedCoder as Scripted

    inner = Scripted(
        {"action": "done", "reason": "secret done API_KEY=sk-abcdefghijklmnopqrstuvwx"}
    )
    tape = tmp_path / "w.tape.jsonl"
    recorder = RecordingCoder(inner, tape, repo=tmp_path, session_id="sid")
    result = asyncio.run(recorder.generate(GenerateRequest.prompt("go")))
    assert result.text  # the inner coder's bytes pass through untouched
    entry = json.loads(tape.read_text().splitlines()[1])
    assert "sk-abcdefghijklmnopqrstuvwx" not in json.dumps(entry)


def _events(path: Path):  # type: ignore[no-untyped-def]
    lines = path.read_text().splitlines()
    header = json.loads(lines[0])
    return header, [json.loads(line) for line in lines[1:]]
