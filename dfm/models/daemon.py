"""One resident model for this machine's sessions, served over a Unix socket (issue #35, ADR 0021).

Separate `dfm` processes each used to start their own worker: a 27B 4-bit model (~18.5 GB)
meant a second terminal fell back to the small coder or could not start at all. This module
adds an optional supervisor around **one** worker:

- `python -m dfm.models.daemon serve ...` spawns the same offline, sandboxed worker an
  MLXModel would spawn (shared `spawn_worker`) and listens on a Unix socket, mode 0600,
  owner-checked at connect. Forwards newline-JSON with per-connection ids rewritten through a
  map, so a session can only ever receive answers to its own requests (sessions never peer);
  shared KV prefixes happen only for byte-identical prompts, inside the worker that was
  already built that way. There is no network listener in this file.
- Generations run strictly in arrival order (the worker handles one request at a time):
  bounded concurrency and cross-session fairness by construction; a full queue answers
  `busy` instead of buffering without limit.
- `cancel` reaches the worker immediately (a Ctrl-C frees compute at token granularity), and
  a worker that was unloaded, say by another session, gets reloaded by the daemon before the
  caller sees an error (one retry per request).
- Losing the daemon surfaces as `ModelUnavailable("... closed ...")` on the next call — the
  model pool falls back exactly as it would for a local failure, and the next session
  re-attaches when the socket returns.

Modes (`models.daemon`): `off` (today's behavior, the default), `attach` (use a running
daemon, never start one), `managed` (attach, and spawn one on first load when configured).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from dfm.config import DFMConfig
from dfm.execution import ExecutionEnvironment
from dfm.models.base import ModelTimeout, ModelUnavailable

SOCKET_NAME = "modeld.sock"
MAX_PENDING_GENERATIONS = 16  # beyond it: an honest `busy`, never an unbounded queue
ATTACH_TIMEOUT = 15.0


def socket_path(data_dir: Path) -> Path:
    return data_dir / SOCKET_NAME


def socket_looks_ours(path: Path) -> bool:
    """A live, owner-only (0600, this user's uid) Unix socket — anything else: not ours."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISSOCK(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o007  # no bits for group or other
    )


def _line(message: dict[str, Any]) -> bytes:
    return (json.dumps(message) + "\n").encode()


async def _emit(writer: asyncio.StreamWriter | None, payload: dict[str, Any]) -> None:
    if writer is None or writer.is_closing():
        return
    writer.write(_line(payload))
    with contextlib.suppress(ValueError, ConnectionError):
        await writer.drain()


@dataclass(eq=False)
class _Connection:
    writer: asyncio.StreamWriter
    reader: asyncio.StreamReader
    # worker id -> this connection's own id; ids are per-connection, never pooled
    client_ids: dict[int, int] = field(default_factory=dict[int, int])
    generating: set[int] = field(default_factory=set[int])


class ModelDaemon:
    """The supervisor core: one worker, many sockets, id-rewritten delivery.

    Every routing rule lives here, so the production path (a worker subprocess) and the test
    path (an in-process fake with the same shapes) exercise the same logic."""

    def __init__(
        self, proc: asyncio.subprocess.Process, *, model_path: str, kv_dir: str | None = None
    ) -> None:
        self.proc = proc
        self.model_path = model_path
        self.kv_dir = kv_dir  # one KV per shared model: the daemon answers every load alike
        self._conns: set[_Connection] = set()
        self._route: dict[int, _Connection] = {}  # worker id -> owning connection
        self._messages: dict[int, dict[str, Any]] = {}  # worker id -> original request
        self._retried: set[int] = set()
        self._loaded_path: str | None = None  # the model the worker currently holds
        self._cached_load: dict[str, Any] | None = None  # its last successful load reply
        # loads in flight by model path: later same-path loads wait on that reply instead of
        # hammering the worker (one session doing a warm start does not reload the weights)
        self._inflight_loads: dict[str, list[tuple[_Connection, int]]] = {}
        self._next_id = 10_000  # keep worker ids far from typical client ids
        self._next_internal_id = -1  # daemon-originated writes: replies go to no one
        self._pending_generations = 0
        self._stdout_task = asyncio.create_task(self._stdout_loop())

    # ---------------------------------------------------------------- worker I/O

    async def _stdout_loop(self) -> None:
        out = self.proc.stdout
        if out is None:
            return
        while True:
            try:
                line = await out.readline()
            except (ValueError, ConnectionError):
                return
            if not line:
                return
            try:
                message = cast(dict[str, Any], json.loads(line))
            except ValueError:
                continue  # a garbled line cannot be routed: drop it, not the daemon
            await self._deliver(message)

    async def _to_worker(self, message: dict[str, Any]) -> None:
        stdin = self.proc.stdin
        if stdin is None:
            raise ModelUnavailable("daemon worker is gone")
        stdin.write(_line(message))
        await stdin.drain()

    async def _deliver(self, message: dict[str, Any]) -> None:
        raw_id = message.get("id")
        if not isinstance(raw_id, int):
            return
        if "chunk" in message:
            # a stream shares one id across many frames: peek, never un-route on a chunk
            owner = self._route.get(raw_id)
            if owner is None:
                return
            client_id = owner.client_ids.get(raw_id)
            if client_id is None:
                return
            await _emit(owner.writer, {**message, "id": client_id})
            return
        owner = self._route.pop(raw_id, None)
        original = self._messages.pop(raw_id, None)
        if owner is None:
            # a daemon-originated write (load-on-retry) or an id nobody is waiting for
            return
        client_id = owner.client_ids.pop(raw_id, None)
        if client_id is None:
            return  # every routed id was registered with its connection's client id
        op = str((original or {}).get("op")) or ""
        if op == "generate":
            owner.generating.discard(raw_id)
            self._pending_generations = max(0, self._pending_generations - 1)
        retry_failed = message.get("kind") == "not_loaded" and op == "generate"
        if retry_failed and raw_id not in self._retried and original is not None:
            # another session unloaded the shared model: load it back (internally, so this
            # load's reply reaches no one) and re-send the request, once
            self._retried.add(raw_id)
            await self._to_worker(
                {
                    "op": "load",
                    "id": self._take_internal_id(),
                    "path": self.model_path,
                    **({"kv_dir": self.kv_dir} if self.kv_dir else {}),
                }
            )
            await self._to_worker({**original, "id": raw_id})
            owner.client_ids[raw_id] = client_id
            self._route[raw_id] = owner
            self._messages[raw_id] = original
            owner.generating.add(raw_id)
            self._pending_generations += 1
            return  # the caller hears nothing until the retried request answers
        if op == "load" and original is not None:
            await self._note_load(original, message, owner, client_id)
        if op == "unload" and message.get("ok", False):
            self._loaded_path = None
            self._cached_load = None
        await _emit(owner.writer, {**message, "id": client_id})

    async def _note_load(
        self,
        original: dict[str, Any],
        reply: dict[str, Any],
        owner: _Connection,
        client_id: int,
    ) -> None:
        """Record what the worker now holds and settle any same-path loads waiting on this."""
        path = str((original or {}).get("path") or "")
        waiters = self._inflight_loads.pop(path, [])
        if reply.get("ok", False):
            self._loaded_path = path
            self._cached_load = {k: v for k, v in reply.items() if k != "id"}
        else:
            waiters = []  # a failed load waits for nothing; its waiters get the same failure
            self._cached_load = None
            self._loaded_path = None
        for conn, waiter_id in waiters:
            if not reply.get("ok", False):
                await _emit(conn.writer, {**reply, "id": waiter_id})
                continue
            await _emit(
                conn.writer,
                {**self._cached_load, "id": waiter_id, "load_s": 0.0, "cached": True},  # type: ignore[operator]
            )
        del owner, client_id  # routing already happened for the originator

    def _take_internal_id(self) -> int:
        self._next_internal_id -= 1
        return self._next_internal_id

    async def handle(self, conn: _Connection, message: dict[str, Any]) -> None:
        """One client line: forward it (id-rewritten) or answer it directly."""
        raw_id = message.get("id")
        if not isinstance(raw_id, int):
            await _emit(conn.writer, {"ok": False, "kind": "protocol", "error": "missing id"})
            return
        op = str(message.get("op") or "")
        if op == "cancel":
            target = message.get("target")
            gid = None
            if isinstance(target, int):
                for candidate, client in conn.client_ids.items():
                    if client == target:
                        gid = candidate
            if gid is not None:
                await self._to_worker({"op": "cancel", "target": gid})
            await _emit(conn.writer, {"id": raw_id, "ok": True})
            return
        if op == "load":
            path = str(message.get("path") or "")
            if self._loaded_path == path and self._cached_load is not None:
                # already the model in memory: answer from the cache, no second load
                await _emit(
                    conn.writer,
                    {**self._cached_load, "id": raw_id, "load_s": 0.0, "cached": True},
                )
                return
            if path in self._inflight_loads:
                self._inflight_loads[path].append((conn, raw_id))
                return
            self._inflight_loads[path] = []
            # the daemon decides where the shared KV lives: one model, one KV directory
            if self.kv_dir:
                message = {**message, "kv_dir": self.kv_dir}
        if op == "generate":
            if self._pending_generations >= MAX_PENDING_GENERATIONS:
                await _emit(
                    conn.writer,
                    {
                        "id": raw_id,
                        "ok": False,
                        "kind": "busy",
                        "error": f"model busy ({self._pending_generations} queued generations)",
                    },
                )
                return
            self._pending_generations += 1
        gid = self._next_id
        self._next_id += 1
        conn.client_ids[gid] = raw_id
        self._route[gid] = conn
        self._messages[gid] = dict(message)
        if op == "generate":
            conn.generating.add(gid)
        await self._to_worker({**message, "id": gid})

    async def on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = _Connection(writer, reader)
        self._conns.add(conn)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    message = cast(dict[str, Any], json.loads(line))
                except ValueError:
                    await _emit(writer, {"ok": False, "kind": "protocol", "error": "bad json"})
                    continue
                await self.handle(conn, message)
        finally:
            self._conns.discard(conn)
            # a dying session must not leave its generation running (Ctrl-C semantics)
            for gid in list(conn.generating):
                conn.generating.discard(gid)
                self._pending_generations = max(0, self._pending_generations - 1)
                with contextlib.suppress(Exception):
                    await self._to_worker({"op": "cancel", "target": gid})
            with contextlib.suppress(Exception):
                writer.close()

    async def close(self) -> None:
        self._stdout_task.cancel()
        for conn in list(self._conns):
            with contextlib.suppress(Exception):
                conn.writer.close()
        if self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                self.proc.terminate()


# ---------------------------------------------------------------- client


class DaemonClient:
    """One session's view of the daemon: newline JSON over a Unix socket, owner-checked."""

    def __init__(self, path: Path, *, timeout: float = 900.0) -> None:
        self.path = path
        self.timeout = timeout
        self._writer: asyncio.StreamWriter | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        # a chunk goes to a handler chosen by its own request id — many concurrent calls on
        # one connection each see only their own stream
        self._chunk_handlers: dict[int, Callable[[dict[str, Any]], Any]] = {}
        self.closed = False

    async def connect(self) -> None:
        if not socket_looks_ours(self.path):
            raise ModelUnavailable(f"{self.path} is not an owner-only DFM daemon socket")
        self._writer = None
        reader, self._writer = await asyncio.open_unix_connection(str(self.path))  # type: ignore[assignment]
        self._pump_task = asyncio.create_task(self._pump(reader))

    async def _pump(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await reader.readline()
            except (ValueError, ConnectionError):
                break
            if not line:
                return self._fail_all()  # daemon gone: wake every caller
            try:
                message = cast(dict[str, Any], json.loads(line))
            except ValueError:
                continue
            raw_id = message.get("id")
            if not isinstance(raw_id, int):
                continue
            if "chunk" in message:
                handler = self._chunk_handlers.get(raw_id)
                if handler is not None:
                    outcome = handler(message)
                    if inspect.isawaitable(outcome):
                        await outcome  # an async consumer (the streaming path) gets the chunk
                continue
            fut = self._pending.pop(raw_id, None)
            if fut is not None and not fut.done():
                fut.set_result(message)

    def _fail_all(self) -> None:
        self.closed = True
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ModelUnavailable("model daemon closed"))
        self._pending.clear()
        self._chunk_handlers.clear()

    def writer_closing(self) -> bool:
        return self._writer is None or self._writer.is_closing()

    def allocate(self) -> int:
        """Reserve a request id up front: a caller that will need to cancel (a timeout, a
        Ctrl-C) has to name the in-flight id before the reply exists."""
        self._next_id += 1
        return self._next_id

    async def request(
        self,
        message: dict[str, Any],
        *,
        mine_id: int | None = None,
        timeout: float | None = None,
        on_chunk: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        if self.closed or self._writer is None or self._writer.is_closing():
            raise ModelUnavailable("model daemon closed")
        ident = mine_id if mine_id is not None else self.allocate()
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[ident] = fut
        if on_chunk is not None:
            self._chunk_handlers[ident] = on_chunk
        self._writer.write(_line({**message, "id": ident}))
        try:
            await self._writer.drain()
            reply = await asyncio.wait_for(fut, timeout=timeout or self.timeout)
        except TimeoutError as exc:
            raise ModelTimeout(f"request {message.get('op')} timed out") from exc
        finally:
            self._pending.pop(ident, None)
            self._chunk_handlers.pop(ident, None)
        if reply.get("ok") is False and reply.get("kind") == "busy":
            raise ModelUnavailable(str(reply.get("error", "daemon busy")))
        return reply

    async def send(self, message: dict[str, Any]) -> None:
        """Fired notifications (cancel): failure shows up in the next request instead."""
        if self._writer is None or self._writer.is_closing():
            raise ModelUnavailable("model daemon closed")
        self._next_id += 1
        self._writer.write(_line({**message, "id": self._next_id}))
        with contextlib.suppress(ValueError, ConnectionError):
            await self._writer.drain()

    async def close(self) -> None:
        self.closed = True
        writer, self._writer = self._writer, None
        if self._pump_task is not None:
            self._pump_task.cancel()
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()


def attach(path: Path) -> None:
    """Fail unless there is a live socket that passes the owner checks (caller decides how
    to react: `managed` spawns, `attach` reports the miss to the developer)."""
    if not path.exists() or not socket_looks_ours(path):
        raise ModelUnavailable(f"no DFM model daemon socket at {path}")


# ---------------------------------------------------------------- serve


async def serve(
    socket: Path,
    *,
    model_path: Path,
    python: str = sys.executable,
    sandbox: bool = True,
) -> None:
    """The one-instance supervisor: refuse a live socket, clear a dead one, speak to exactly
    one worker. This function constructs no network surface of any kind."""
    if socket.exists():
        live = False
        try:
            _reader, writer = await asyncio.open_unix_connection(str(socket))
            writer.close()
            live = True
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            live = False
        if live:
            raise ModelUnavailable(f"an instance is already listening on {socket}")
        with contextlib.suppress(OSError):
            socket.unlink()  # a stale socket from a crash: ours to clear, not to fear
    from dfm.config import state_dirs
    from dfm.models.mlx.model import spawn_worker

    dirs = state_dirs()
    env = ExecutionEnvironment.create(Path.cwd(), DFMConfig(), session_id="modeld", dirs=dirs)
    proc = await spawn_worker(
        env,
        python=python,
        sandbox=sandbox,
        kv_dir=dirs.data / "kv" / "daemon",
    )
    daemon = ModelDaemon(proc, model_path=str(model_path))
    server = await asyncio.start_unix_server(daemon.on_connect, path=str(socket), limit=1024 * 1024)
    socket.chmod(0o600)
    print(f"modeld listening on {socket} for {model_path.name}", flush=True)
    try:
        await server.serve_forever()
    finally:
        await daemon.close()
        server.close()
        with contextlib.suppress(OSError):
            socket.unlink()


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess by its own tests
    import argparse

    parser = argparse.ArgumentParser(prog="dfm-modeld")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_cmd = sub.add_parser("serve")
    serve_cmd.add_argument("--socket", required=True, type=Path)
    serve_cmd.add_argument("--model", required=True, type=Path)
    serve_cmd.add_argument("--no-sandbox", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(
        serve(
            arguments.socket,
            model_path=arguments.model,
            sandbox=not arguments.no_sandbox,
        )
    )
