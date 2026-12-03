"""Loopback provider (#32): a fake OpenAI-compatible server drives a whole agent task, the
URL law rejects everything that would leave this machine, and switching models is one call.
The full threat treatment (rebinding, redirect walk-away, repo config) lives in
`test_t17_loopback_endpoints_never_leave_127`; hosted-SDK absence in
`tests/test_no_remote_inference.py`."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dfm.cli.app import app
from dfm.config import ConfigOverrides, load_config
from dfm.orchestration.implement import ImplementOptions, implement
from dfm.orchestration.runtime import Runtime
from tests.helpers import DONE, FIX

REPLY_FIX = json.dumps({**FIX})
REPLY_DONE = json.dumps(DONE)


class _FakeAI(BaseHTTPRequestHandler):
    """GET /v1/models and POST /v1/chat/completions with a two-turn scripted coding answer."""

    calls = 0

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        self.rfile.read(length)
        type(self).calls += 1
        payload = json.dumps(
            {
                "choices": [
                    {
                        "message": {"content": REPLY_FIX if type(self).calls == 1 else REPLY_DONE},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        payload = json.dumps({"data": [{"id": "qwen3.5-9b-instruct"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def fake_ai() -> Iterator[ThreadingHTTPServer]:
    _FakeAI.calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAI)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server  # type: ignore[misc]
    server.shutdown()
    thread.join(timeout=5)


def endpoint_settings(server: ThreadingHTTPServer) -> dict[str, object]:
    return {
        "models.primary.provider": "openai_compatible",
        "models.primary.base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
        "models.primary.model": "qwen3.5-9b-instruct",
        "integrations.lsp.enabled": False,
        "integrations.reflex.enabled": False,
    }


async def test_a_fake_loopback_server_passes_the_agent_loop(
    calc_repo: Path,
    fake_ai: ThreadingHTTPServer,
    home: Path,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1: fixture repository, real loop, real HTTP — completed, verified, no SDK."""
    rt = Runtime.create(
        calc_repo,
        request="fix the failing test",
        mode="implement",
        overrides=ConfigOverrides(offline=True, settings=endpoint_settings(fake_ai)),
    )
    outcome = (await implement(rt, "fix the failing test", ImplementOptions(max_steps=6))).outcome
    await rt.close(outcome.session_status, outcome.summary)
    assert outcome.status == "completed", outcome.report()
    assert outcome.changed == ["src/calc/ops.py"]
    assert _FakeAI.calls >= 1  # the loop really talked to the server
    verified = [e.claim for e in outcome.verified]
    assert "tests pass" in verified


def test_non_loopback_urls_are_rejected_at_every_door() -> None:
    """Acceptance 2: the URL rule itself (resolution and redirect coverage is T17)."""
    from dfm.models.openai_compat import validate_loopback_url

    for bad in ("https://example.com/v1", "ftp://127.0.0.1/v1", "http://[::ffff:7f0.0.1]/"):
        with pytest.raises(ValueError):
            validate_loopback_url(bad)
    assert validate_loopback_url("http://localhost:1/v1")
    assert validate_loopback_url("http://127.0.0.1:1/v1")


def test_a_repository_cannot_choose_the_provider(tmp_path: Path) -> None:
    """Acceptance 3: the allowlist test for the new keys (full rows in test_config)."""
    repo = tmp_path / "r"
    (repo / ".dfm").mkdir(parents=True)
    (repo / ".dfm" / "config.toml").write_text(
        '[models.primary]\nprovider = "openai_compatible"\nbase_url = "https://example.com/v1"\n'
    )
    loaded = load_config(repo, env={"HOME": str(tmp_path / "home")})
    assert loaded.config.models.primary.provider == "mlx"
    assert loaded.config.models.primary.base_url == ""
    assert any("cannot choose models" in w for w in loaded.warnings)


def test_switching_the_model_is_one_command(home: Path, fake_ai: ThreadingHTTPServer) -> None:
    """Acceptance 5: `dfm models use ... --at ...` writes it; `--model` overrides a run."""
    runner = CliRunner()
    at = f"http://127.0.0.1:{fake_ai.server_address[1]}/v1"
    result = runner.invoke(app, ["models", "use", "qwen3.5-9b-instruct", "--at", at])
    assert result.exit_code == 0, result.output
    from dfm.config import load_config as reload

    loaded = reload(None, env={"HOME": str(home)})
    assert loaded.config.models.primary.provider == "openai_compatible"
    assert loaded.config.models.primary.base_url == at
    assert loaded.config.models.primary.model == "qwen3.5-9b-instruct"

    refused = runner.invoke(app, ["models", "use", "m", "--at", "https://example.com/v1"])
    assert refused.exit_code == 1 and "loopback" in refused.output

    flag = runner.invoke(
        app, ["--model", "tenor-9b", "config", "show", "--json"], env={"HOME": str(home)}
    )
    assert flag.exit_code == 0, flag.output
    shown = json.loads(flag.stdout)
    assert shown["config"]["models"]["primary"]["model"] == "tenor-9b"
    assert shown["sources"]["models.primary.model"] == "cli"
