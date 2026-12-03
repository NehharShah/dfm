"""The ACP server: editor sessions, permission rounds mapped onto the policy engine, and
trace events replayed as streamed updates (issue #37, ADR 0022).

The editor gets **no** policy privileges of its own: every proposed action still travels the
regular `policy.authorize` path, and `AcpApprover` is the same `Approver` seam the terminal
and the headless hook use — an unanswered, disconnected or cancelled round fails closed
(exactly like a terminal nobody is watching). Text enters a session only through
`session/prompt`; every other method (`session/load`, notifications) is answered without
touching the session, so an editor cannot author a user turn from anywhere else (#17).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from dfm.config import ConfigError, ConfigOverrides
from dfm.integrations.acp.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    Incoming,
    error,
    notify,
    parse,
    response,
)
from dfm.integrations.acp.protocol import (
    request as rpc_request,
)
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.implement import implement as run_implement
from dfm.orchestration.runtime import Runtime
from dfm.policy import Approval, Confirmation, PolicyVerdict, ProposedAction
from dfm.sessions import SessionStatus

_log = logging.getLogger("dfm.session")

WriteLine = Callable[[str], Awaitable[None]]


def tool_kind(tool: str) -> str:
    """DFM tool name → the editor's ToolKind vocabulary (documented mapping, guide)."""
    name = tool.lower()
    if name.startswith("read") or name in {"ls", "cat"}:
        return "read_resource"
    if name.startswith(("edit", "write", "patch", "apply")):
        return "change_resource"
    if name in {"shell", "exec", "run", "bash"}:
        return "change_app"
    if name in {"grep", "glob", "search", "find", "rg"}:
        return "search"
    if name in {"plan", "think", "recall"}:
        return "think"
    return "other"


class AcpApprover:
    """`Approver` for an editor session: one permission round trip per ASK, fail-closed."""

    def __init__(
        self,
        session_id: str,
        request_client: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        self.session_id = session_id
        self._request_client = request_client

    async def ask(self, action: ProposedAction, verdict: PolicyVerdict) -> Approval:
        if verdict.confirmation is Confirmation.HARD:
            # the terminal makes a person type a phrase for the irreversible ones; an editor
            # has no such channel, so there is nothing it could do to let this through
            return Approval.DENY
        try:
            reply = await self._request_client(
                "session/request_permission",
                {
                    "sessionId": self.session_id,
                    "toolCall": {
                        # stable per ask; ids are per-connection, never pooled across sessions
                        "toolCallId": f"perm-{action.action_class.value}-{id(action) & 0xFFFF}",
                        "title": action.summary,
                        "kind": "other",
                        "input": {
                            "action_class": action.action_class.value,
                            "proposed_by": action.proposed_by,
                            "note": action.note or "",
                        },
                    },
                    "options": [
                        {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                        {
                            "optionId": "allow_session",
                            "name": "Allow for this session",
                            "kind": "allow_always",
                        },
                        {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
                    ],
                },
            )
        except asyncio.CancelledError:
            raise  # session cancelled mid-ask: unwind, the permission dies with the prompt
        except (TimeoutError, ConnectionError, OSError, _ReplyError):
            # nobody answered (disconnected editor, timed-out round): as absent as a
            # terminal with no human behind it
            return Approval.UNAVAILABLE
        outcome: dict[str, Any] = cast(dict[str, Any], reply.get("outcome") or {})
        if outcome.get("outcome") != "selected":
            return Approval.DENY  # cancelled or blocked replies both mean "no"
        option = str(outcome.get("optionId") or "")
        return {
            "allow_once": Approval.ONCE,
            "allow_session": Approval.SESSION,
            "reject_once": Approval.DENY,
            "reject_session": Approval.DENY,
        }.get(option, Approval.DENY)


class _ReplyError(Exception):
    """The editor answered a server request with a JSON-RPC error object."""


@dataclass
class Session:
    session_id: str
    approver: AcpApprover
    task: asyncio.Task[dict[str, Any]] | None = None
    runtime: Runtime | None = None
    closed: bool = False  # _run_turn closed it; _prompt's finally must not close twice
    open_patches: dict[str, str] = field(default_factory=dict[str, str])  # path -> id


class AcpServer:
    """One process, N editor sessions: dispatch on stdin, respond on stdout."""

    def __init__(self, *, repo: Path, overrides: ConfigOverrides | None = None) -> None:
        self.repo = repo
        self.overrides = overrides
        self._write: WriteLine | None = None
        self._send_lock = asyncio.Lock()
        self._outgoing: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_outgoing = -1  # our ids count down: never the editor's positive space
        self._sessions: dict[str, Session] = {}
        self._next_session = 1
        self._handlers: set[asyncio.Task[None]] = set()

    # ---------------------------------------------------------------- transport

    async def serve(self, lines: AsyncIterator[str], write: WriteLine) -> None:
        """Read frames until EOF; never blocks on a prompt (cancel and permission replies
        arrive while a turn runs)."""
        self._write = write
        try:
            async for line in lines:
                if not line.strip():
                    continue
                try:
                    incoming = Incoming(parse(line))
                except (ValueError, TypeError):
                    await self._send(error(None, PARSE_ERROR, "parse error"))
                    continue
                if incoming.is_response:
                    self._resolve(incoming)
                elif incoming.is_request:
                    task = asyncio.create_task(self._serve_request(incoming))
                    self._handlers.add(task)
                    task.add_done_callback(self._handlers.discard)
                # notifications (initialized, set_mode, ...) carry no authority here: ignored
        finally:
            for task in list(self._handlers):
                task.cancel()
            for future in self._outgoing.values():
                if not future.done():
                    future.set_exception(ConnectionError("connection closed"))
            self._outgoing.clear()
            sessions, self._sessions = self._sessions, {}
            for session in sessions.values():
                if session.task is not None and not session.task.done():
                    session.task.cancel()

    def _resolve(self, incoming: Incoming) -> None:
        request_id = incoming.id
        if not isinstance(request_id, int):
            return  # ids from our side are always ints
        future = self._outgoing.pop(request_id, None)
        if future is None or future.done():
            return
        if "error" in incoming.message:
            future.set_exception(_ReplyError(str(incoming.message["error"])))
        else:
            result = incoming.message.get("result")
            future.set_result(cast(dict[str, Any], result) if isinstance(result, dict) else {})

    async def _send(self, line: str) -> None:
        if self._write is None:
            raise ConnectionError("acp transport not started")
        async with self._send_lock:  # updates and responses must never interleave a frame
            await self._write(line)

    async def request_client(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Server → editor request; the answer (or its absence) arrives on the read loop."""
        self._next_outgoing -= 1
        ident = self._next_outgoing
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._outgoing[ident] = future
        await self._send(rpc_request(ident, method, params))
        try:
            return await future
        finally:
            self._outgoing.pop(ident, None)  # a cancelled ask leaves nothing to answer

    async def emit_update(self, session_id: str, update: dict[str, Any]) -> None:
        await self._send(notify("session/update", {"sessionId": session_id, "update": update}))

    # ---------------------------------------------------------------- dispatch

    async def _serve_request(self, incoming: Incoming) -> None:
        request_id, method, params = incoming.id, incoming.method or "", incoming.params
        try:
            result = await self._dispatch(method, params)
        except _MethodNotFound as exc:
            await self._send(error(request_id, METHOD_NOT_FOUND, str(exc)))
            return
        except _InvalidParams as exc:
            await self._send(error(request_id, INVALID_PARAMS, str(exc)))
            return
        except ConfigError as exc:
            await self._send(error(request_id, INTERNAL_ERROR, str(exc)))
            return
        except asyncio.CancelledError:
            return
        except Exception as exc:  # a bug is an error frame, not a dead editor connection
            _log.exception("acp handler failed on %s", method)
            await self._send(error(request_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"))
            return
        await self._send(response(cast(str | int, request_id), result))

    async def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "agentCapabilities": {"loadSession": False},
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
            }
        if method == "session/new":
            self._next_session += 1
            session_id = f"acp-{self._next_session}"
            self._sessions[session_id] = Session(
                session_id=session_id,
                approver=AcpApprover(session_id, self.request_client),
            )
            return {"sessionId": session_id}
        if method == "session/prompt":
            return await self._prompt(params)
        if method == "session/cancel":
            session = self._session(params)
            if session.task is not None and not session.task.done():
                session.task.cancel()  # also cancels a permission round waiting on the editor
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await session.task
            return {"stopReason": "cancelled"}
        raise _MethodNotFound(f"method not found: {method}")

    def _session(self, params: dict[str, Any]) -> Session:
        session_id = str(params.get("sessionId") or "")
        session = self._sessions.get(session_id)
        if session is None:
            raise _InvalidParams(f"unknown session {session_id!r}")
        return session

    async def _prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._session(params)
        if session.task is not None and not session.task.done():
            raise _InvalidParams("a prompt is already running for this session")
        items = params.get("prompt")
        if not isinstance(items, list):
            raise _InvalidParams("prompt must be a list of content blocks")
        # the ONLY place text becomes a user turn: content the editor sends anywhere else
        # (session/load history, notifications) never reaches this list
        parts: list[str] = []
        for entry in cast(list[Any], items):
            if not isinstance(entry, dict):
                continue  # non-object content blocks carry no text we would treat as a turn
            block = cast(dict[str, Any], entry)
            if block.get("type") == "text" and block.get("text"):
                parts.append(str(block.get("text")))
        text = "\n".join(parts).strip()
        if not text:
            raise _InvalidParams("empty prompt")
        session.closed = False
        runtime = Runtime.create(
            self.repo,
            request=text,
            mode="chat",
            overrides=self.overrides,
            approver=session.approver,
        )
        session.runtime = runtime
        self._watch_store(session)
        task = asyncio.create_task(self._run_turn(session, runtime, text))
        session.task = task
        try:
            return await task
        except asyncio.CancelledError:
            return {"stopReason": "cancelled"}
        finally:
            if not session.closed:  # cancelled or crashed: one close, right status
                with contextlib.suppress(Exception):
                    await runtime.close("interrupted", "acp prompt ended")
                session.runtime = None

    async def _run_turn(self, session: Session, rt: Runtime, text: str) -> dict[str, Any]:
        executed = await run_implement(rt, text, ImplementOptions())
        outcome = executed.outcome
        stop = {
            "completed": "end_turn",
            "blocked": "refusal",
            "failed": "end_turn",
            "aborted": "refusal",
            "interrupted": "cancelled",
        }.get(str(outcome.status), "end_turn")
        if outcome.summary:
            await self.emit_update(
                session.session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"{outcome.summary}\n"},
                },
            )
        session_status: SessionStatus = cast(
            SessionStatus,
            {
                "completed": "completed",
                "failed": "failed",
                "blocked": "aborted",
                "aborted": "aborted",
                "interrupted": "interrupted",
            }.get(str(outcome.status), "failed"),
        )
        with contextlib.suppress(Exception):
            await rt.close(session_status, outcome.summary)
        session.runtime, session.closed = None, True  # _prompt's finally sees it closed
        return {"stopReason": stop}

    # ---------------------------------------------------------------- trace → updates

    def _watch_store(self, session: Session) -> None:
        if session.runtime is None:
            return

        def on_append(record: dict[str, Any]) -> None:
            # TRACE redaction happened in the store before this fires: replays are safe
            async def deliver() -> None:
                for update in self._updates_for(session, record):
                    with contextlib.suppress(ConnectionError, OSError, RuntimeError):
                        await self.emit_update(session.session_id, update)

            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(deliver())

        session.runtime.store.on_append = on_append

    @staticmethod
    def _updates_for(session: Session, record: dict[str, Any]) -> list[dict[str, Any]]:
        kind = str(record.get("type") or "")
        seq = int(record.get("seq") or 0)

        def chunk(text: str) -> dict[str, Any]:
            return {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"{text}\n"},
            }

        if kind == "tool_call":
            tool = str(record.get("tool") or "tool")
            call_id = f"t{seq}"
            first: dict[str, Any] = {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": tool,
                "kind": tool_kind(tool),
                "input": {"server": str(record.get("server") or "")},
                "status": "complete" if record.get("ok") else "failed",
            }
            update: dict[str, Any] = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "title": tool,
                "kind": tool_kind(tool),
                "status": "complete" if record.get("ok") else "failed",
            }
            return [first, update]
        if kind == "patch_started":
            session.open_patches.setdefault(str(record.get("path")), f"p{seq}")
            call_id = session.open_patches[str(record.get("path"))]
            return [
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": call_id,
                    "title": f"edit {record.get('path')}",
                    "kind": "change_resource",
                    "input": {"path": str(record.get("path") or "")},
                    "status": "in_progress",
                }
            ]
        if kind == "patch_finished":
            call_id = session.open_patches.pop(str(record.get("path")), f"p{seq}")
            return [
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "title": f"edit {record.get('path')}",
                    "kind": "change_resource",
                    "status": "complete",
                }
            ]
        if kind == "checkpoint":
            return [chunk(f"[checkpoint] {record.get('stage')}")]
        if kind == "verification":
            ok = bool(record.get("ok"))
            return [chunk(f"verify {record.get('check')}: {'ok' if ok else 'FAIL'}")]
        if kind == "failure":
            return [chunk(str(record.get("error") or "the request failed"))]
        if kind == "correction":
            return [chunk(str(record.get("text") or ""))]
        if kind == "note" and record.get("text"):
            return [chunk(str(record.get("text")))]
        return []


class _MethodNotFound(Exception):
    pass


class _InvalidParams(Exception):
    pass
