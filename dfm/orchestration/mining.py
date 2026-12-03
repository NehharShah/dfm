"""Mine a failure trace into a benchmark fixture, with consent and redaction (issue #40).

A real failure (a loop, exhausted repairs) becomes a *runnable* task in the reference
suite (#21) so future harness changes meet it as an executable contract instead of a story.
Two things are asserted up front:

- **consent**: nothing is generated without an explicit developer flag (this is their
  session, their repository content);
- **redaction**: every string that leaves the trace — the request, file bodies, notes —
  passes TRACE redaction first, same as the trace itself.

Local only: `mine_session` writes a file you decide what to do with; it never contacts
anything. The mined task is `kind="implement"` with a check the loop session itself once
ran (its last test command, or an always-failing fallback when the trace lacks one): the
suite executes it exactly like any other task, and its honest answer — `fail` while the
state still fails, `invalid` once the tree no longer reproduces it — *is* the regression
signal. Reference: a terminal `give_up` (there is no known-good patch to replay: the point
of mining a failure is that one did not exist).
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from dfm.secrets import Profile, redact_text

# fixture guards: a mined repo stays a fixture, not a mirror
MAX_FILES = 60
MAX_FILE_BYTES = 120_000
SKIP_DIRS = {".git", ".dfm", "node_modules", "__pycache__", ".venv", "dist", "build"}
LOOP_REPEATS = 3  # the same command entered this many times in a row is a loop
MAX_EVENTS = 4000


def read_trace(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Header + events, skipping (and counting nothing from) malformed trailing lines."""
    lines = path.read_text().splitlines()
    if not lines:
        raise ValueError(f"{path} is empty")
    header = cast(dict[str, Any], json.loads(lines[0]))
    events: list[dict[str, Any]] = []
    for line in lines[1 : 1 + MAX_EVENTS]:
        try:
            events.append(cast(dict[str, Any], json.loads(line)))
        except ValueError:
            continue
    return header, events


def classify_failure(events: Sequence[dict[str, Any]]) -> str:
    """Failure classes from the event stream alone (deterministic, no model)."""
    last_command: tuple[str, ...] | None = None
    repeats = 0
    corrections = 0
    for event in events:
        kind = str(event.get("type") or "")
        if kind == "correction":
            corrections += 1
        if kind == "command_started":
            argv = tuple(str(part) for part in cast(list[Any], event.get("argv") or []))
            if argv == last_command:
                repeats += 1
                if repeats >= LOOP_REPEATS:
                    return "loop"
            else:
                last_command, repeats = argv, 1
        elif kind in {"task_completed", "verification"}:
            last_command, repeats = None, 0
    if corrections >= LOOP_REPEATS + 2:
        return "loop"
    return "other-failure"


def _tracked_text_files(repo: Path) -> dict[str, str]:
    """Repository content for the fixture: tracked, text, capped, redacted."""
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, PATH-resolved like git
            ["git", "-C", str(repo), "ls-files"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
        )
        names = out.stdout.splitlines() if out.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        return {}
    files: dict[str, str] = {}
    kept = bytes_used = 0
    for name in names:
        if kept >= MAX_FILES or bytes_used >= MAX_FILE_BYTES:
            break
        segments = name.split("/")
        if any(segment in SKIP_DIRS for segment in segments):
            continue
        full = repo / name
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw or len(raw) > MAX_FILE_BYTES:
            continue
        try:
            text = raw.decode()
        except UnicodeDecodeError:
            continue
        files[name] = redact_text(text, Profile.TRACE)
        kept += 1
        bytes_used += len(raw)
    return files


def mine_session(trace_path: Path, repo: Path, *, consent: bool) -> dict[str, Any]:
    """One session's failure as a task fixture. `consent` is the developer's explicit yes."""
    if not consent:
        raise ValueError(
            "mining a session needs --consent: the fixture copies repository content from "
            "your session (redacted, local-only, and yours to keep or discard)"
        )
    if not trace_path.exists():
        raise ValueError(f"no trace at {trace_path}")
    header, events = read_trace(trace_path)
    failure = classify_failure(events)
    session_id = str(header.get("session_id") or trace_path.stem)
    request = redact_text(str(header.get("request") or ""), Profile.TRACE)
    files = _tracked_text_files(repo)
    if not files:
        raise ValueError(f"{repo} has no tracked text files to build a fixture from")
    # the check is the loop's own last test command when the trace recorded one (the state
    # that failed back then); an always-failing placeholder keeps the fixture runnable (and
    # honestly un-passed) when the trace has no test event to inherit
    check = _last_test_command(events) or ["false"]
    return {
        "id": f"mined-{session_id[:16]}",
        "title": f"Mined {failure} from session {session_id[:16]}",
        "language": "python" if "pyproject.toml" in files else "other",
        "files": files,
        "request": request or "the original request (unavailable in this trace)",
        "check": check,
        "expected": [],
        "reference": [
            {
                "action": "give_up",
                "reason": "mined failure fixture: no verified patch existed to replay",
            }
        ],
        "kind": "implement",
        "notes": [
            f"mined from session {session_id} ({failure} class) by `dfm sessions mine`",
            "developer consent given; all content passes TRACE redaction; local only",
            "runnable in the #21 suite as-is: it reports whatever rerunning this state "
            "reports (fail while it reproduces, invalid once the tree moved on)",
        ],
    }


def _last_test_command(events: Sequence[dict[str, Any]]) -> list[str] | None:
    for event in reversed(list(events)):
        if str(event.get("type") or "") in {"test_started", "command_started"}:
            argv = [str(part) for part in cast(list[Any], event.get("argv") or [])]
            if argv and any(flag in argv[0] for flag in ("pytest", "node", "go", "cargo")):
                return argv
    return None


def failure_class_of(trace_path: Path) -> str:
    _header, events = read_trace(trace_path)
    return classify_failure(events)
