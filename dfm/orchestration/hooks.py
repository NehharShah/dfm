"""Deny-only lifecycle hooks (issue #41, ADR 0024).

A hook is a developer-configured fixed command that DFM invokes at a lifecycle point with
**redacted JSON on stdin** and reads a small, strictly-typed verdict back:

    {"deny": "<reason>"}  {"note": "<redacted line>"}  {"checks": [["argv", ...], ...]}

What a hook can do is closed on purpose: deny, note, or add a check. What it can never do
is allow what policy denied or loosen anything — the verdict is applied *after* the policy
decision, and only an `ALLOW` can be flipped, down to `DENY`. Timeouts, crashes and
malformed output **fail closed for `pre_action`** (and are recorded as a note elsewhere).

Execution is not a back door: the hook argv goes through `CommandRunner` — the same
classifier, the same `policy.authorize` (recursion-guarded so a hook cannot nest hooks),
the same sandbox — with the JSON handed over as stdin. Output is untrusted input: only the
three fields above are read, every string passes TRACE redaction, and nothing an hook prints
can become a user turn (there is no code path from here to `user_request`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, cast

from dfm.secrets import Profile, redact_deep, redact_text
from dfm.tools.errors import ToolError


@dataclass
class HookVerdict:
    """The only shapes a hook's answer may take."""

    deny: str | None = None
    note: str | None = None
    checks: list[list[str]] = field(default_factory=list[list[str]])


def parse_verdict(payload: bytes, *, stage: str, fail_closed: bool) -> HookVerdict:
    """Decode a hook's stdout as its verdict. Malformed output is a *verdict*, not a crash:
    fail closed for blocking stages, otherwise say so and move on."""
    text = payload.decode("utf-8", "replace").strip()
    if not text:
        reason = f"hook for {stage} printed nothing"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        reason = f"hook for {stage} did not print a JSON object"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    if not isinstance(parsed, dict):
        reason = f"hook for {stage} printed a non-object"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    data = cast(dict[str, Any], parsed)
    verdict = HookVerdict()
    deny = data.get("deny")
    if isinstance(deny, str) and deny.strip():
        verdict.deny = redact_text(deny[:400], Profile.TRACE)  # untrusted, redacted, bounded
    note = data.get("note")
    if isinstance(note, str) and note.strip():
        verdict.note = redact_text(note[:400], Profile.TRACE)
    raw_checks = data.get("checks")
    if isinstance(raw_checks, list):
        for row_any in cast(list[Any], raw_checks):
            if not isinstance(row_any, list):
                continue
            parts = cast(list[Any], row_any)
            if parts and all(isinstance(part, str) for part in parts):
                verdict.checks.append([str(part) for part in parts])
    if verdict.deny is None and not verdict.note and not verdict.checks:
        reason = f"hook for {stage} printed an unusable verdict"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    return verdict


async def run_hook(
    argv: list[str],
    *,
    stage: str,
    payload: dict[str, Any],
    runner: Any,  # tools.shell.runner.CommandRunner: classify + policy + sandbox + pm
    fail_closed: bool,
    timeout: float,
) -> HookVerdict:
    """Invoke one configured hook: redacted JSON on stdin, its verdict back."""
    if not argv:
        return HookVerdict()
    body = json.dumps({"stage": stage, **redact_deep(payload, Profile.TRACE)}, sort_keys=True)
    try:
        outcome = await runner.run(list(argv), timeout=timeout, stdin=body)
    except ToolError as exc:
        reason = f"hook could not run: {exc}"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    except Exception as exc:  # a hook's crash is never our crash
        reason = f"hook crashed: {type(exc).__name__}: {exc}"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    result = outcome.result
    if result is None:  # policy said no to the hook itself: the hook never ran
        reason = "policy refused to run the hook"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    if result.timed_out:
        reason = f"hook for {stage} timed out after {result.duration_ms} ms"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    if result.exit_code != 0:
        reason = f"hook for {stage} exited {result.exit_code}"
        return HookVerdict(deny=reason) if fail_closed else HookVerdict(note=reason)
    return parse_verdict(result.stdout.encode(), stage=stage, fail_closed=fail_closed)


BLOCKING_STAGES = frozenset({"pre_action"})
