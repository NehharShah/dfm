"""The resident model daemon (issue #35): shared model, isolated sessions, safe loss.

Everything runs against a fake worker speaking the real wire protocol — no weights, no GPU:
the daemon's *routing* rules (id-rewriting, load coalescing, one-worker sharing, socket
ownership, bounded queueing) are exactly the production ones, exercising the same code."""

import asyncio
import contextlib
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dfm.models.base import ModelUnavailable
from dfm.models.daemon import (
    MAX_PENDING_GENERATIONS,
    DaemonClient,
    ModelDaemon,
    socket_looks_ours,
)

FAKE_WORKER = """\
import json, os, sys, time

loads = 0
cancelled = set()
delay = float(os.environ.get("FAKE_DELAY", "0"))


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    op, rid = req.get("op"), req.get("id")
    if op == "load":
        loads += 1
        send(
            {
                "id": rid,
                "ok": True,
                "load_s": 0.01,
                "native_tools": False,
                "restored_tokens": 0,
                "path": req.get("path"),
                "kv_dir": req.get("kv_dir"),
                "loads": loads,
                "pid": os.getpid(),
            }
        )
    elif op == "ping":
        send({"id": rid, "ok": True, "loads": loads, "pid": os.getpid()})
    elif op == "unload":
        send({"id": rid, "ok": True})
    elif op == "cancel":
        cancelled.add(req.get("target"))  # the worker answers the *cancelled* id, not this one
    elif op == "generate":
        if delay:
            time.sleep(delay)
        prompt = req.get("prompt") or ""
        if req.get("stream"):
            for chunk in ["A", "B", prompt]:
                send({"id": rid, "chunk": chunk})
        if rid in cancelled:
            cancelled.discard(rid)
            send(
                {
                    "id": rid,
                    "ok": True,
                    "text": "",
                    "stop_reason": "cancelled",
                    "loads": loads,
                    "pid": os.getpid(),
                }
            )
            continue
        send(
            {
                "id": rid,
                "ok": True,
                "text": f"pid={os.getpid()} loads={loads} echo={prompt}",
                "loads": loads,
                "pid": os.getpid(),
                "stop_reason": "stop",
            }
        )
    else:
        send({"id": rid, "ok": False, "kind": "protocol", "error": f"unknown op {op}"})
"""


def short_socket(label: str) -> Path:
    """macOS caps AF_UNIX paths at ~104 bytes and pytest's tmp_path is far deeper than
    that: sockets live at a short home path for the length of the test (removed in halt)."""
    return Path.home() / f".dfm-test-{os.getpid()}-{label}.sock"


async def boot(tmp_path: Path, *, delay: float = 0.0, sock: Path | None = None) -> SimpleNamespace:
    """A real `ModelDaemon` over a real fake-worker process on a real owner-only socket."""
    sock = sock or short_socket("modeld")
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE_WORKER)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(worker),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "FAKE_DELAY": str(delay)},
    )
    daemon = ModelDaemon(
        proc, model_path="/models/shared-model", kv_dir=str(tmp_path / "shared-kv")
    )
    server = await asyncio.start_unix_server(daemon.on_connect, path=str(sock), limit=1024 * 1024)
    sock.chmod(0o600)
    return SimpleNamespace(sock=sock, daemon=daemon, server=server, proc=proc)


async def halt(h: SimpleNamespace) -> None:
    h.server.close()
    await h.daemon.close()
    async with asyncio.timeout(5):
        await h.proc.wait()
    if h.sock.exists():
        with contextlib.suppress(OSError):
            h.sock.unlink()


async def read_final(reader: asyncio.StreamReader) -> dict:
    """Skip stream chunks; return the first final reply."""
    while True:
        line = await reader.readline()
        assert line, "connection closed before a final reply"
        message = json.loads(line)
        if "chunk" not in message:
            return message


async def test_two_sessions_share_one_model_and_both_complete(tmp_path: Path) -> None:
    """Acceptance 1: one process, one load, both sessions' requests answered."""
    h = await boot(tmp_path)
    try:
        a, b = DaemonClient(h.sock), DaemonClient(h.sock)
        await a.connect()
        await b.connect()
        first = await a.request(
            {"op": "load", "path": "/models/shared-model", "kv_dir": "/tmp/one-is-theirs"}
        )
        second = await b.request(
            {"op": "load", "path": "/models/shared-model", "kv_dir": "/tmp/two-is-yet"}
        )
        assert first["ok"] and second["ok"]
        # exactly one load happened; the daemon, not the caller, chose the shared KV
        assert sorted([bool(first.get("cached")), bool(second.get("cached"))]) == [False, True]
        assert first["kv_dir"] == str(tmp_path / "shared-kv")
        assert second["kv_dir"] == str(tmp_path / "shared-kv")  # both through the daemon's KV
        ga = await a.request({"op": "generate", "prompt": "alpha", "max_tokens": 8})
        gb = await b.request({"op": "generate", "prompt": "beta", "max_tokens": 8})
        assert ga["ok"] and gb["ok"]
        assert "echo=alpha" in ga["text"] and "echo=beta" in gb["text"]
        assert ga["pid"] == gb["pid"]  # one worker process served both sessions
        assert ga["loads"] == 1 and gb["loads"] == 1  # and the weights loaded exactly once
    finally:
        await halt(h)


async def test_one_session_never_receives_another_sessions_prompt(tmp_path: Path) -> None:
    """Acceptance 2: at the bytes of each connection, A's prompt never reaches B."""
    h = await boot(tmp_path)
    try:
        reader_a, writer_a = await asyncio.open_unix_connection(str(h.sock))
        reader_b, writer_b = await asyncio.open_unix_connection(str(h.sock))

        async def ask(writer, reader, payload) -> tuple[bytes, dict]:
            writer.write((json.dumps({**payload, "id": 1}) + "\n").encode())
            await writer.drain()
            blob = b""
            while True:
                line = await reader.readline()
                blob += line
                message = json.loads(line)
                if "chunk" not in message and "ok" in message:
                    return blob, message

        # a chunked generation for A arrives interleaved in the test's timeline with B idle
        # afterwards B speaks: every byte B ever reads must be B's own
        load_a, _ = await ask(writer_a, reader_a, {"op": "load", "path": "/models/shared-model"})
        load_b, _ = await ask(writer_b, reader_b, {"op": "load", "path": "/models/shared-model"})
        gen_a, reply_a = await ask(
            writer_a, reader_a, {"op": "generate", "prompt": "alpha-secret-prompt"}
        )
        gen_b, reply_b = await ask(
            writer_b, reader_b, {"op": "generate", "prompt": "beta-secret-prompt"}
        )
        assert "alpha-secret-prompt" in reply_a["text"]
        assert "beta-secret-prompt" in reply_b["text"]
        assert b"alpha-secret-prompt" not in load_b + gen_b  # B's whole stream, A's prompt-free
        assert b"beta-secret-prompt" not in load_a + gen_a
        assert reply_a["pid"] == reply_b["pid"]  # still one shared worker (KV: hash-identical
        # prompts only; see ADR 0021 threat notes — sessions never read each other's frames)
        for stream in (writer_a, writer_b):
            stream.close()
    finally:
        await halt(h)


async def test_a_cancel_cannot_aim_at_another_sessions_request(tmp_path: Path) -> None:
    """One session's cancel resolves through *its own* id map only."""
    h = await boot(tmp_path, delay=0.3)
    try:
        a, b = DaemonClient(h.sock), DaemonClient(h.sock)
        await a.connect()
        await b.connect()

        async def a_generate() -> dict:
            return await a.request({"op": "generate", "prompt": "keep-me", "max_tokens": 8})

        task = asyncio.create_task(a_generate())
        await asyncio.sleep(0.05)  # A's generation is now in flight at the worker
        # B tries to cancel *its* id 1 — which B never used for anything in A's connection
        await b.send({"op": "cancel", "target": 1})
        reply = await task  # A's request must still complete untouched
        assert "echo=keep-me" in reply["text"]
        assert reply["stop_reason"] != "cancelled"
    finally:
        await halt(h)


async def test_stream_chunks_route_to_their_own_request(tmp_path: Path) -> None:
    h = await boot(tmp_path)
    try:
        a, b = DaemonClient(h.sock), DaemonClient(h.sock)
        await a.connect()
        await b.connect()
        seen_a: list[str] = []
        seen_b: list[str] = []

        async def run(client: DaemonClient, prompt: str, sink: list[str]) -> dict:
            return await client.request(
                {"op": "generate", "prompt": prompt, "stream": True, "max_tokens": 16},
                on_chunk=lambda message: sink.append(str(message["chunk"])),
            )

        reply_a, reply_b = await asyncio.gather(
            run(a, "alpha", seen_a),
            run(b, "beta", seen_b),
        )
        assert reply_a["ok"] and reply_b["ok"]
        assert seen_a == ["A", "B", "alpha"]  # chunks in order, and only this request's
        assert seen_b == ["A", "B", "beta"]
        assert not any("beta" in chunk for chunk in seen_a)
        assert not any("alpha" in chunk for chunk in seen_b)
    finally:
        await halt(h)


async def test_queue_is_bounded_and_answers_busy(tmp_path: Path, monkeypatch) -> None:
    h = await boot(tmp_path, delay=0.05)
    try:
        import dfm.models.daemon as daemon_module

        monkeypatch.setattr(daemon_module, "MAX_PENDING_GENERATIONS", 2)
        client = DaemonClient(h.sock)
        await client.connect()
        results = await asyncio.gather(
            *[
                client.request({"op": "generate", "prompt": f"p{i}", "max_tokens": 4})
                for i in range(6)
            ],
            return_exceptions=True,
        )
        busy = [r for r in results if isinstance(r, ModelUnavailable) and "busy" in str(r)]
        ok = [r for r in results if isinstance(r, dict)]
        assert busy and ok  # bounded queue: some honest `busy`, the rest served
        assert MAX_PENDING_GENERATIONS == 16  # the production default is documented, tested
    finally:
        await halt(h)


async def test_daemon_loss_raises_and_models_without_one_degrade(tmp_path: Path) -> None:
    """Acceptance 3: a dead daemon is a recoverable ModelUnavailable, never a hang."""
    h = await boot(tmp_path)
    client = DaemonClient(h.sock)
    await client.connect()
    assert (await client.request({"op": "ping"}))["ok"]
    # the daemon dies abruptly: close its listener and its worker
    h.server.close()
    await h.daemon.close()
    with pytest.raises(ModelUnavailable, match="closed"):
        await client.request({"op": "ping"}, timeout=2)

    # with no socket at all, an MLXModel attaches to nothing and proceeds as today
    from dfm.config import DFMConfig
    from dfm.execution import ExecutionEnvironment
    from dfm.models.mlx.model import LocalModelSpec, MLXModel

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    env = ExecutionEnvironment.create(tmp_path, DFMConfig(), session_id="t")
    model = MLXModel(
        LocalModelSpec("primary", model_dir, "fake"),
        env,
        daemon_mode="attach",
        daemon_socket=tmp_path / "absent.sock",
    )
    assert await model._daemon() is None  # degrade, never require: local worker path follows


async def test_socket_is_owner_only_and_a_widened_socket_is_refused(tmp_path: Path) -> None:
    h = await boot(tmp_path)
    try:
        assert stat.S_IMODE(h.sock.stat().st_mode) == 0o600  # created owner-only
        assert socket_looks_ours(h.sock)
        h.sock.chmod(0o666)  # someone widened it: not ours by our own rules anymore
        assert not socket_looks_ours(h.sock)
        stranger = DaemonClient(h.sock)
        with pytest.raises(ModelUnavailable, match="owner-only"):
            await stranger.connect()
    finally:
        await halt(h)


async def test_managed_mode_attaches_when_that_socket_appears(tmp_path: Path, monkeypatch) -> None:
    """`managed`: spawn once (seam), wait for the socket, then attach transparently."""
    from dfm.config import DFMConfig
    from dfm.execution import ExecutionEnvironment
    from dfm.models.mlx.model import LocalModelSpec, MLXModel

    sock = short_socket("managed")
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    env = ExecutionEnvironment.create(tmp_path, DFMConfig(), session_id="t2")
    model = MLXModel(
        LocalModelSpec("primary", model_dir, "fake"),
        env,
        daemon_mode="managed",
        daemon_socket=sock,
    )
    harness: SimpleNamespace | None = None

    async def fake_launch(argv: list[str]) -> None:
        # stand in for `python -m dfm.models.daemon serve ...`
        nonlocal harness
        assert "--socket" in argv and "--model" in argv
        harness = await boot(tmp_path, sock=sock)

    monkeypatch.setattr(model, "_launch_daemon_process", fake_launch)
    client = await model._daemon()
    assert client is not None and sock == client.path
    assert await model._daemon() is client  # one connection, reused
    ping = await model._call("ping", timeout=5)
    assert ping["ok"] is True
    await model.unload()  # releasing the share: the daemon keeps running
    assert harness is not None
    await halt(harness)
