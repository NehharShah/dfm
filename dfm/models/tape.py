"""Record and replay model calls as a tape (issue #40).

A *tape* is one session's model interactions — fingerprint, response text, the action the
text expressed — written TRACE-redacted beside the trace, so a harness change can be tested
against real past behaviour without a model ever running. Nothing leaves the machine: a
tape is as portable, and as redacted, as its trace.

- `RecordingCoder` wraps whatever coder ran and appends one entry per `generate` call,
  keyed by a fingerprint of everything the *model visible* (messages, tools, sampling).
  The request timeout is deliberately outside the fingerprint: scheduling is not behaviour.
- `ReplayCoder` serves recorded responses *by call order* and compares the harness's now
  fingerprint (did the harness ask for something different?) and the recorded text's
  re-parse (does the current code understand the same answer differently?). A
  difference lands in `divergences` — the flag the replay report shows.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from dfm.models.base import (
    GenerateRequest,
    GenerateResult,
    Model,
    ModelHealth,
    ModelUnavailable,
)
from dfm.models.structured import first_json_object
from dfm.secrets import Profile, redact_text

TAPE_KIND = "dfm-tape"
TAPE_VERSION = 1


def request_fingerprint(request: GenerateRequest) -> str:
    """Everything the model is asked to do — scheduling (timeout) excluded by design."""
    payload = {
        "messages": [[m.role, m.content] for m in request.messages],
        "instructions": request.instructions,
        "schema": request.schema,
        "tools": list(request.tools) if request.tools else None,
        "purpose": request.purpose,
        "temperature": request.temperature,
        "max_tokens": request.max_tokens,
        "stop": list(request.stop),
        "reasoning": request.reasoning,
        "thinking_budget": request.thinking_budget,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"sha256:{digest}"


def actions_in(text: str) -> list[str]:
    """The action names a response would enact — blank when the text yields none."""
    try:
        parsed = first_json_object(text)
    except (ValueError, KeyError, TypeError):
        return []
    if parsed is None:
        return []
    names: list[str] = []
    action = parsed.get("action")
    if isinstance(action, str):
        names.append(action)
    raw = parsed.get("actions")
    if isinstance(raw, list):
        names += [str(item) for item in cast(list[Any], raw) if isinstance(item, str)]
    return names


def _head_of(repo: Path) -> str:
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, PATH-resolved like git elsewhere
            ["git", "-C", str(repo), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


class RecordingCoder:
    """Wrap a live coder and append each model call to a tape file."""

    def __init__(self, inner: Model, tape_path: Path, *, repo: Path, session_id: str) -> None:
        self.inner = inner
        self.name = inner.name
        self.tape_path = tape_path
        self.repo = repo
        self.session_id = session_id
        self.calls = 0
        tape_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tape_path.open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "kind": TAPE_KIND,
                        "version": TAPE_VERSION,
                        "session": session_id,
                        "base": _head_of(repo),
                    }
                )
                + "\n"
            )

    async def healthcheck(self) -> ModelHealth:
        return await self.inner.healthcheck()

    async def generate(self, request: GenerateRequest) -> GenerateResult:
        result = await self.inner.generate(request)
        self.calls += 1
        entry = {
            "i": self.calls,
            "fp": request_fingerprint(request),
            "text": redact_text(result.text, Profile.TRACE),
            "actions": actions_in(result.text),
        }
        with self.tape_path.open("a") as handle:
            handle.write(json.dumps(entry) + "\n")
        return result

    async def stream(self, request: GenerateRequest) -> AsyncIterator[str]:
        async for chunk in self.inner.stream(request):
            yield chunk


class ReplayCoder:
    """Serve a tape by call order; record every difference between then and now."""

    def __init__(self, tape_path: Path) -> None:
        self.name = "replay"
        self.tape_path = tape_path
        self.entries: list[dict[str, Any]] = []
        self.meta: dict[str, Any] = {}
        for line_no, line in enumerate(tape_path.read_text().splitlines()):
            if not line.strip():
                continue
            entry = cast(dict[str, Any], json.loads(line))
            if line_no == 0 and entry.get("kind") == TAPE_KIND:
                self.meta = entry
                continue
            self.entries.append(entry)
        self.divergences: list[str] = []
        self.calls = 0

    async def healthcheck(self) -> ModelHealth:
        return ModelHealth(self.name, True, f"tape with {len(self.entries)} calls")

    async def generate(self, request: GenerateRequest) -> GenerateResult:
        self.calls += 1
        entry = self.entries[self.calls - 1] if self.calls <= len(self.entries) else None
        if entry is None:
            self.divergences.append(
                f"call {self.calls}: the current harness made more calls than the tape has"
            )
            raise ModelUnavailable("replay tape exhausted")
        fp = request_fingerprint(request)
        if fp != entry.get("fp"):
            self.divergences.append(
                f"call {self.calls}: request fingerprint changed "
                f"(tape {str(entry.get('fp'))[:26]}…, now {fp[:26]}…)"
            )
        recorded_text = str(entry.get("text") or "")
        replayed_actions = actions_in(recorded_text)
        recorded_actions = [str(action) for action in cast(list[Any], entry.get("actions") or [])]
        if replayed_actions != recorded_actions:
            self.divergences.append(
                f"call {self.calls}: the recorded response now parses as "
                f"{replayed_actions}, the tape recorded {recorded_actions}"
            )
        return GenerateResult(text=recorded_text, model=self.name, latency_ms=1)

    async def stream(self, request: GenerateRequest) -> AsyncIterator[str]:
        result = await self.generate(request)
        yield result.text
