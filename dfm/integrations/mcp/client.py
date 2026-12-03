"""Minimal MCP stdio client (JSON-RPC over stdin/stdout), issue #27.

Same discipline as the LSP client: one frame = ``Content-Length`` + JSON, bounded
requests, typed errors, stderr kept only as a tail for diagnostics. A server is a plain
local process started with the environment's scrubbed child env and, through the registry,
the repository's sandbox class with no network — see docs/decisions/0016.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
from dataclasses import dataclass
from typing import Any, cast

from dfm.execution import ExecutionEnvironment

PROTOCOL_VERSION = "2024-11-05"  # the widest common denominator among local servers


class McpError(Exception):
    """A protocol, transport or tool-level failure. Never widens into what the tool saw."""


@dataclass(frozen=True)
class ToolSpec:
    server: str
    name: str  # the server's own name; uniqueness is (server, name), never mangled
    description: str
    input_schema: dict[str, Any]
    read_only: bool  # annotations.readOnlyHint; anything unset counts as a write-for-policy

    @property
    def dotted(self) -> str:
        return f"{self.server}.{self.name}"


def validate_tool(server: str, raw: dict[str, Any]) -> ToolSpec | None:
    """MCP tools/list entry → ToolSpec, or None when the server sent something we will not
    offer the model: a name we cannot echo back safely, a missing or non-object schema, or a
    description nobody could act on."""
    name = raw.get("name")
    if not isinstance(name, str) or not name or len(name) > 64:
        return None
    if not all(ch.isalnum() or ch in "_-.:" for ch in name):
        return None
    schema_raw = raw.get("inputSchema")
    if not isinstance(schema_raw, dict):
        return None
    schema = cast(dict[str, Any], schema_raw)
    if schema.get("type") not in (None, "object"):
        return None  # only objects reach a model's tool call; scalars invite arg smuggling
    description = str(raw.get("description") or "")
    if len(description) > 600:
        description = description[:560] + "…"
    annotations_raw = raw.get("annotations")
    annotations = (
        cast(dict[str, Any], annotations_raw) if isinstance(annotations_raw, dict) else None
    )
    read_only = bool(annotations is not None and annotations.get("readOnlyHint") is True)
    return ToolSpec(
        server=server,
        name=name,
        description=description,
        input_schema=dict(schema),
        read_only=read_only,
    )


class McpClient:
    """One server process: initialize → tools/list, then bounded tools/call."""

    def __init__(
        self,
        argv: tuple[str, ...],
        env: ExecutionEnvironment,
        *,
        wrap: list[str] | None = None,
        timeout: float = 30.0,
        server_name: str = "server",
    ) -> None:
        self.argv = argv
        self.env = env
        self.wrap = list(wrap or [])
        self.timeout = timeout
        self.server_name = server_name
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.stderr_tail: list[str] = []
        self.capabilities: dict[str, Any] = {}

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> list[ToolSpec]:
        child_env = self.env.child_env()
        program = shutil.which(self.argv[0], path=child_env.get("PATH") or "") or self.argv[0]
        argv = [*self.wrap, program, *self.argv[1:]]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.env.repo_root),
                env=child_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise McpError(f"{program} did not start: {exc}") from exc
        self._reader = asyncio.create_task(self._read_loop())
        asyncio.create_task(self._drain_stderr())  # noqa: RUF006
        result = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "dfm", "version": "0"},
            },
        )
        init: dict[str, Any] = cast(dict[str, Any], result) if isinstance(result, dict) else {}
        self.capabilities = cast(dict[str, Any], init.get("capabilities") or {})
        await self.notify("notifications/initialized", {})
        listed = await self.request("tools/list", {})
        raw_tools: list[Any] = []
        if isinstance(listed, dict):
            listed_dict = cast(dict[str, Any], listed)
            raw_tools = cast(list[Any], listed_dict.get("tools") or [])
        specs: list[ToolSpec] = []
        for raw in raw_tools:
            if not isinstance(raw, dict):
                continue
            spec = validate_tool(self.server_name, cast(dict[str, Any], raw))
            if spec is not None:
                specs.append(spec)
        return specs

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 3)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
        if self._reader is not None:
            self._reader.cancel()
        for fut in self._pending.values():
            fut.cancel()
        self._pending.clear()

    # ---------------------------------------------------------------- wire

    async def request(self, method: str, params: Any) -> Any:
        if self._proc is None or self._proc.stdin is None:
            raise McpError("server is not running")
        self._next_id += 1
        ident = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[ident] = fut
        await self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=self.timeout)
        except TimeoutError as exc:
            tail = " ".join(self.stderr_tail[-3:])
            raise McpError(
                f"{method} timed out after {self.timeout:g}s" + (f": {tail}" if tail else "")
            ) from exc
        finally:
            self._pending.pop(ident, None)

    async def notify(self, method: str, params: Any) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, timeout: float | None = None
    ) -> str:
        """tools/call → the concatenation of the result's text blocks (bounded by the caller)."""
        if timeout is not None:  # a per-call bound: temporarily narrow the request timeout
            saved, self.timeout = self.timeout, timeout
        else:
            saved = None
        try:
            result = await self.request("tools/call", {"name": name, "arguments": arguments})
        finally:
            if saved is not None:
                self.timeout = saved
        if not isinstance(result, dict):
            raise McpError("malformed result: expected an object")
        reply = cast(dict[str, Any], result)
        if reply.get("isError"):
            text = _content_text(reply)
            raise McpError(f"tool error: {text[:400]}")
        return _content_text(reply)

    async def _send(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise McpError("server is not running")
        payload = json.dumps(message).encode()
        self._proc.stdin.write(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
        await self._proc.stdin.drain()

    async def _read_loop(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            return
        stream = self._proc.stdout
        while True:
            try:
                header = await stream.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                return
            length = 0
            for line in header.decode(errors="replace").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            if length <= 0:
                continue
            try:
                body = await stream.readexactly(length)
            except asyncio.IncompleteReadError:
                return
            try:
                message = json.loads(body)
            except json.JSONDecodeError:
                continue  # one malformed frame must not take the server down with it
            if not isinstance(message, dict):
                continue
            message = cast(dict[str, Any], message)
            ident = message.get("id")
            if ident is None:
                continue  # a notification from the server we do not handle: consume and move on
            fut = self._pending.get(ident) if isinstance(ident, int) else None
            if fut is None or fut.done():
                continue  # late or unknown reply
            if "error" in message:
                err = cast(dict[str, Any], message.get("error") or {})
                fut.set_exception(
                    McpError(f"{err.get('code', '?')}: {str(err.get('message', 'error'))[:200]}")
                )
            else:
                fut.set_result(message.get("result"))

    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        while True:
            try:
                line = await self._proc.stderr.readline()
            except (ValueError, ConnectionError):
                return
            if not line:
                return
            text = line.decode(errors="replace").strip()
            if text:
                self.stderr_tail = ([*self.stderr_tail, text])[-5:]


def _content_text(result: dict[str, Any]) -> str:
    """MCP content blocks → the one string a model observation can carry: text only,
    images and the rest rendered as their type marker — their bytes never reach a prompt."""
    blocks = result.get("content")
    parts: list[str] = []
    if isinstance(blocks, list):
        for raw_block in cast(list[Any], blocks):
            if not isinstance(raw_block, dict):
                continue
            block = cast(dict[str, Any], raw_block)
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
            else:
                parts.append(f"[{block.get('type', 'content')}]")
    elif isinstance(blocks, str):
        parts.append(blocks)
    structured = result.get("structuredContent")
    if structured is not None and not parts:
        parts.append(json.dumps(structured, default=str)[:2000])
    return "\n".join(parts)
