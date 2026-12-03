"""Long-task UX (#28): stage/budget visibility in the display and recovered (never auto-sent)
type-ahead. Cancellation/resume is pinned elsewhere without duplication:
`test_cancelling_a_request_keeps_the_session` (interrupt preserves the turn; a rerun
finishes it) and the resume suite's no-replay guarantees hold unchanged around these edits."""

import io
import os
import select
import termios
from pathlib import Path

from rich.console import Console

from dfm.interactive.display import Display
from dfm.interactive.repl import no_echo


def make_display() -> tuple[Display, list[str], io.StringIO]:
    out = io.StringIO()
    display = Display(Console(file=out, width=200), Path.cwd())
    seen: list[str] = []
    display.working = lambda text: seen.append(str(text))  # type: ignore[method-assign]
    return display, seen, out


def test_stage_progress_and_budget_reach_the_display() -> None:
    """Acceptance 1: context budget while the request runs, checkpoints as the partial state
    they are, and the check's breadth next to its result."""
    display, seen, out = make_display()
    display.event("context_selected", {"items": [], "budget": {"total": 6000, "used": 1536}})
    assert seen, "the spinner line never got the budget"
    assert "1,536/6,000 tokens" in seen[-1]

    display.event("checkpoint", {"stage": "edit"})
    assert "checkpoint · edit" in out.getvalue()

    display.event(
        "test_finished", {"ok": True, "ran": True, "passed": 3, "failed": 0, "scope": "targeted"}
    )
    display.event(
        "test_finished", {"ok": True, "ran": True, "passed": 9, "failed": 0, "scope": "full"}
    )
    text = out.getvalue()
    assert "3 passed, 0 failed · targeted" in text  # narrow check says so…
    assert "9 passed, 0 failed" in text and "· full" not in text.split("9 passed")[1][:20]


def test_budget_is_skipped_rather_than_misleading_when_absent() -> None:
    display, seen, _ = make_display()
    display.event("context_selected", {"items": []})
    assert seen[-1] == "Reading the repository"  # plain fallback, no invented numbers


def test_typeahead_is_recovered_not_dispatched() -> None:
    """Acceptance 3: text typed during a request leaves the terminal queue only as *recovered*
    content (shown at the next prompt, explicit Enter required); with no stash it is discarded.
    Either way the queue ends empty: no invisible follow-up request can be sitting there."""
    master, slave = os.openpty()
    with os.fdopen(slave, "r", closefd=False) as tty:
        stash: list[str] = []
        with no_echo(tty, stash):
            assert not termios.tcgetattr(slave)[3] & termios.ECHO  # typing stays invisible mid-run
            os.write(master, b"fix the flaky test\n")
            select.select([master], [], [], 0.2)  # let the write land
        ready, _, _ = select.select([slave], [], [], 0.1)
        assert ready == []  # the queue is empty: nothing can arrive pre-submitted
        assert stash == ["fix the flaky test"], stash  # …and it is recoverable, editable text

        with no_echo(tty):  # the legacy call shape still discards
            os.write(master, b"typed then dropped\n")
            select.select([master], [], [], 0.2)
        assert select.select([slave], [], [], 0.1)[0] == []
        assert termios.tcgetattr(slave)[3] & termios.ECHO  # echo restored either way
    os.close(master)
    os.close(slave)
