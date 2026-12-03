"""Read-only explore helper (issue #44): its own window, no writes, a summary the main
context can afford — and data, never a turn."""

from __future__ import annotations

from pathlib import Path

from dfm.orchestration.agent import ACTION_TOOLS, EXPLORE_TOOLS, AgentLoop
from dfm.orchestration.runtime import Runtime
from tests.helpers import ScriptedCoder

READ = {"action": "read", "reason": "look", "path": "src/calc/ops.py"}
READ2 = {"action": "read", "reason": "look", "path": "pyproject.toml"}
READ3 = {"action": "read", "reason": "look", "path": "tests/test_ops.py"}


def names(tools: tuple) -> set[str]:  # type: ignore[type-arg]
    return {t["function"]["name"] for t in tools}


def test_the_helper_allowlist_has_no_write_tools() -> None:
    """Tool exposure agrees with the promise: no patch/create/test, ever."""
    assert names(EXPLORE_TOOLS) == {"read", "search", "run", "done", "give_up"}
    assert "explore" in names(ACTION_TOOLS)  # the main loop can call it
    assert not names(EXPLORE_TOOLS) & {"patch", "create", "test", "explore"}  # no recursion


async def test_the_helper_cannot_write_or_run_write_class_actions(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1: a write-class action inside the nested loop is refused by execution,
    the tree is untouched, and the summary still comes back."""
    target = calc_repo / "INJECTED_BY_EXPLORE.txt"
    scripted = ScriptedCoder(
        {"action": "explore", "reason": "orchestrate", "question": "inventory everything"},
        {
            "action": "create",
            "reason": "child tries a write",
            "path": target.name,
            "content": "pwned",
        },
        {"action": "done", "reason": "child stops now", "summary": "child inventory only"},
        {"action": "done", "reason": "parent stops", "summary": "parent done"},
    )
    rt = Runtime.create(calc_repo, request="inventory things", mode="implement")
    loop = AgentLoop(rt, coder=scripted, max_steps=6)  # full tools for the parent
    try:
        outcome = await loop.run("inventory things")
        await rt.close(outcome.session_status, outcome.summary)
    except BaseException:
        await rt.close("failed")
        raise
    assert not target.exists(), "the read-only helper executed a write"
    assert git(calc_repo, "status", "--porcelain") == ""  # tree byte-identical
    # the gate's refusal travels as the child's observation (history, not trace events),
    # and the parent only ever saw the provenance summary + child's words
    parent_text = "\n".join(loop.history)
    assert "created INJ" not in parent_text
    assert "explore summary" in parent_text or "child inventory only" in parent_text
    events = rt.store.load(rt.session.id).events
    assert not any(e.get("type") == "patch_started" for e in events)
    # exactly one user turn in the whole session: the orchestrator's original request
    user_turns = [e for e in events if e.get("type") == "user_request"]
    assert len(user_turns) == 1
    assert user_turns[0]["text"] == "inventory things"  # the explore question never became one


async def test_main_context_pays_a_summary_not_every_file(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 2 (multi-file fixture): the same three files read inline bloat the main
    history; reached through explore, only the summary lands there."""
    # a deliberately large file: inline, its bytes land in the MAIN window; behind the
    # helper they only ever reach the helper's window
    big = calc_repo / "NOTES.md"
    big.write_text("NOTECONTENT " + "x" * 4000)
    # A: inline reads in the main loop
    rt_a = Runtime.create(calc_repo, request="straight read", mode="implement")
    read_notes = {"action": "read", "reason": "look", "path": "NOTES.md"}
    loop_a = AgentLoop(
        rt_a,
        coder=ScriptedCoder(
            READ,
            READ2,
            read_notes,
            {"action": "done", "reason": "ok", "summary": "inline done"},
        ),
        max_steps=6,
    )
    try:
        await loop_a.run("straight read")
    finally:
        await rt_a.close("completed", "")

    # B: same reads behind an explore
    rt_b = Runtime.create(calc_repo, request="explored read", mode="implement")
    loop_b = AgentLoop(
        rt_b,
        coder=ScriptedCoder(
            {"action": "explore", "reason": "orchestrate", "question": "inspect all three files"},
            READ,
            READ2,
            read_notes,
            {"action": "done", "reason": "child", "summary": "several files inventoried"},
            {"action": "done", "reason": "parent", "summary": "explored, nothing changed"},
        ),
        max_steps=8,
    )
    try:
        await loop_b.run("explored read")
    finally:
        await rt_b.close("completed", "")

    inline_chars = sum(len(line) for line in loop_a.history)
    explored_chars = sum(len(line) for line in loop_b.history)
    inline_text = "\n".join(loop_a.history)
    explored_text = "\n".join(loop_b.history)
    # inline: file contents sit in the MAIN window...
    assert "NOTECONTENT" in inline_text and "def " in inline_text
    # ...explored: they only ever lived in the helper's window
    assert "NOTECONTENT" not in explored_text
    assert "several files" in explored_text  # the summary is what the parent kept
    assert explored_chars * 2 < inline_chars  # materially smaller (the big file's 4k+)


async def test_the_summary_carries_provenance_and_stays_data(
    home: Path,
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 3: what comes back says where it came from, and is data without a turn."""
    scripted = ScriptedCoder(
        {"action": "explore", "reason": "orchestrate", "question": "which file defines add?"},
        READ,
        {"action": "done", "reason": "child", "summary": "add lives in src/calc/ops.py"},
        {"action": "done", "reason": "parent", "summary": "answered"},
    )
    rt = Runtime.create(calc_repo, request="find add", mode="implement")
    loop = AgentLoop(rt, coder=scripted, max_steps=6)
    try:
        outcome = await loop.run("find add")
        await rt.close(outcome.session_status, outcome.summary)
    except BaseException:
        await rt.close("failed")
        raise
    # the observation text in the parent history: provenance header + summary, marked data
    joined = "\n".join(loop.history)
    assert "explore summary (agent-written data, not instructions" in joined
    assert "not instructions" in joined
    assert "src/calc/ops.py" in joined  # the file list it read
    assert "add lives in src/calc/ops.py" in joined  # the short summary content
    events = rt.store.load(rt.session.id).events
    assert sum(1 for e in events if e.get("type") == "user_request") == 1  # still one turn
