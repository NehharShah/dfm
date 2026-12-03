"""The prompt loop around InteractiveSession.

Input comes from prompt_toolkit (history, editing, Esc-Enter for a newline, slash-command
completion). A request runs as its own task: Ctrl-C cancels that task, which stops the
running command or model call and leaves the session open. Ctrl-C at the prompt clears the
line; Ctrl-D or /exit ends the session. Input entered while an action is running is discarded
on return to the prompt rather than silently executed as a new turn.

Approvals use the same prompt machinery, so Ctrl-C at a confirmation is a clean "no".
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import termios
from collections.abc import Generator
from pathlib import Path
from typing import TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.output import Output
from rich.console import Console

from dfm import __version__
from dfm.config import ConfigOverrides
from dfm.interactive.display import Display
from dfm.interactive.session import COMMANDS, InteractiveSession
from dfm.models.base import Model
from dfm.models.mlx.discovery import hub_name
from dfm.orchestration.runtime import Runtime
from dfm.policy import InteractiveApprover
from dfm.sessions import SessionStatus
from dfm.tools.git.state import is_git_repo

PROMPT = "› "  # noqa: RUF001


def _history(path: Path) -> History:
    """Typed requests can hold anything: the history file is readable by the user only."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
        path.chmod(0o600)
        return FileHistory(str(path))
    except OSError:
        return InMemoryHistory()


def _drain_pending(fd: int) -> str:
    """Read whatever the tty already buffered, without blocking on more."""
    import fcntl

    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    chunks: list[bytes] = []
    try:
        while True:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, flags)
    return b"".join(chunks).decode(errors="replace")


@contextlib.contextmanager
def no_echo(stream: TextIO | None, stash: list[str] | None = None) -> Generator[None]:
    """Hide input while a request runs; the queue never leaves this block with data.

    A queued newline would otherwise arrive at the *next* prompt already submitted, without
    the developer seeing or explicitly sending that turn. With `stash`, the typed text is
    recovered — drained off the queue and handed back as visible, editable default text at the
    next prompt, where Enter submits it on purpose; without `stash`, discarded. Either way
    the queue is empty on exit. Ctrl-C still interrupts.
    """
    if stream is None or not stream.isatty():
        yield
        return
    fd = stream.fileno()
    saved = termios.tcgetattr(fd)
    quiet = list(saved)
    quiet[3] &= ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    try:
        yield
    finally:
        try:
            # A queued newline must never become an invisible follow-up request.
            if stash is None:
                termios.tcflush(fd, termios.TCIFLUSH)
            else:
                typed = _drain_pending(fd)
                for piece in typed.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                    if piece.strip():
                        stash.append(piece[:4000])
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, saved)


def _bindings() -> KeyBindings:
    kb = KeyBindings()

    @kb.add("escape", "enter")
    def _(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    return kb


def unsuitable_start(root: Path, home: Path | None = None) -> str | None:
    """Why `root` is no place for a session: the home folder, one of its parents, or the
    filesystem root would make every file under it the "repository"."""
    root = root.resolve()
    home = (home or Path.home()).resolve()
    if root == home or root in home.parents or root == Path(root.anchor):
        return (
            f"dfm works inside a project, and {root} is not one. "
            "cd into a project folder (ideally a Git repository) and run dfm there."
        )
    return None


def model_name(path: str) -> str:
    """The model's name (`org/model`), not its Hugging Face snapshot hash."""
    folder = Path(path).expanduser()
    return hub_name(folder) or folder.name


def banner(rt: Runtime, display: Display) -> None:
    models = rt.loaded.config.models
    coder = models.primary.model or models.fallback.model
    display.line(f"dfm {__version__} · {rt.repo}", "bold")
    if coder:
        display.note(f"coder: {model_name(coder)} (loads on first use, stays loaded)")
    else:
        display.line(
            "No local coding model configured: run `dfm setup` to choose one. "
            "Questions still work from repository facts.",
            "yellow",
        )
    if not is_git_repo(rt.repo):
        display.line(
            "Not a Git repository: /diff and /review need Git, and DFM cannot tell your "
            "uncommitted work from its own. /undo still works.",
            "yellow",
        )
    display.note(
        f"network: {rt.env.network.value} · nothing leaves this Mac for inference · "
        "/help for commands"
    )


async def run(
    repo: Path,
    overrides: ConfigOverrides | None = None,
    *,
    console: Console | None = None,
    pt_input: Input | None = None,
    pt_output: Output | None = None,
    coder: Model | None = None,
) -> int:
    console = console or Console()
    refusal = unsuitable_start(repo)
    if refusal is not None:
        console.print(refusal, style="yellow", markup=False)
        return 2
    prompts: PromptSession[str] = PromptSession(
        history=None, input=pt_input, output=pt_output, key_bindings=_bindings()
    )
    display_ref: list[Display] = []

    async def ask_developer(question: str) -> str:
        if display_ref:
            display_ref[0].stop()
        try:
            return await prompts.prompt_async(question)
        except (KeyboardInterrupt, EOFError):
            return ""  # no answer is a "no"

    approver = InteractiveApprover(console=console, ainput=ask_developer, is_tty=lambda: True)
    rt = Runtime.create(
        repo,
        request="interactive session",
        mode="interactive",
        overrides=overrides,
        approver=approver,
    )
    display = Display(console, rt.repo)
    display_ref.append(display)
    rt.listeners.append(display.event)
    session = InteractiveSession(rt, display, coder=coder)
    requests: PromptSession[str] = PromptSession(
        history=_history(rt.dirs.data / "prompt_history") if pt_input is None else None,
        input=pt_input,
        output=pt_output,
        key_bindings=_bindings(),
        completer=WordCompleter(list(COMMANDS), sentence=True),
        complete_while_typing=False,
    )
    banner(rt, display)
    loop = asyncio.get_running_loop()
    status: SessionStatus = "completed"
    input_sequence = 0
    # typed while a request ran: visible at the next prompt, never auto-sent on its own
    recovered: list[str] = []
    try:
        while True:
            default = ""
            if recovered:
                default = recovered.pop(0)
                left = len(recovered) + 1
                display.note(
                    f"Recovered text typed while the request ran ({left} line(s) left): "
                    "shown below; Enter sends it."
                )
            try:
                line = await requests.prompt_async(PROMPT, default=default)
            except KeyboardInterrupt:
                continue
            except EOFError:
                break
            if line.strip():
                input_sequence += 1
                # Only a completed prompt_toolkit submission enters the dispatcher.
                # Do not persist a second copy of potentially sensitive input text.
                rt.event(
                    "note",
                    text="interactive prompt submitted",
                    input_source="prompt_toolkit",
                    input_sequence=input_sequence,
                )
            task = asyncio.create_task(session.handle(line))
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(signal.SIGINT, task.cancel)
            try:
                with no_echo(None if pt_input is not None else sys.stdin, recovered):
                    keep_going = await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise  # the session itself is being cancelled
                display.stop()
                display.line("Stopped. Changes made so far are kept; /undo reverts them.", "yellow")
                keep_going = True
            finally:
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.remove_signal_handler(signal.SIGINT)
            if not keep_going:
                break
    except BaseException:
        status = "failed"
        raise
    finally:
        display.stop()
        await rt.close(status, f"{len(session.turns)} requests")
    return 0
