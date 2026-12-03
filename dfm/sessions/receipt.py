"""Run receipts: a portable, verifiable, redacted artifact of one agent run (issue #38).

The verification ledger's evidence lives in the session trace and the printed report;
a *receipt* is the shareable distillation — base commit, diff hash, the commands that ran
with their exit codes and scope, changed-file fingerprints at verification time, what was
**not** verified, the model/profile/seed that ran. Built from the same TRACE-redacted values
the store writes, so a receipt never carries what a trace would refuse.

Invalidation is verification, not a claim: `dfm verify-receipt` re-hashes the working tree
against the recorded fingerprints, so editing a file after the run cannot keep a stale green.
The published contract is `docs/protocol/dfm-receipt-v1.schema.json`; `validate_receipt` is
its executable twin.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from dfm.secrets import Profile, redact_deep

if TYPE_CHECKING:
    from dfm.orchestration.agent import TaskOutcome, VerificationLedger

RECEIPT_KIND = "dfm-receipt"
RECEIPT_SCHEMA_VERSION = 1


def receipt_path(session_path: Path) -> Path:
    """`<id>.jsonl` sessions sit beside `<id>.receipt.json`."""
    return session_path.parent / f"{session_path.stem}.receipt.json"


def file_fingerprints(repo: Path, paths: list[str]) -> list[dict[str, Any]]:
    """Content digests (or an explicit null when absent) for every changed path."""
    rows: list[dict[str, Any]] = []
    for raw in sorted(set(paths)):
        full = repo / raw
        try:
            digest: str | None = f"sha256:{hashlib.sha256(full.read_bytes()).hexdigest()}"
        except OSError:
            digest = None  # a deleted file is a recorded fact, not a crash
        rows.append({"path": raw, "sha256": digest})
    return rows


def diff_hash(changes: list[dict[str, Any]]) -> str:
    canonical = json.dumps(changes, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def _git_head(repo: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607 - same resolved PATH as every git here
            cwd=repo,
            capture_output=True,
            timeout=10,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _path_hash16(repo: Path) -> str:
    return hashlib.sha256(os.path.realpath(repo).encode()).hexdigest()[:16]


def build_receipt(
    *,
    session_id: str,
    request: str,
    outcome: TaskOutcome,
    ledger: VerificationLedger,
    repo: Path,
    model: str = "",
    performance: str = "",
    seed: int | None = None,
    measured_profile: str = "",
) -> dict[str, Any]:
    """The receipt for one run — every string passes TRACE redaction before it exists."""
    changes = file_fingerprints(repo, list(outcome.changed))
    receipt: dict[str, Any] = {
        "kind": RECEIPT_KIND,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "session_id": session_id,
        "created_at": datetime.now(UTC).isoformat(),
        "repo_hash": _path_hash16(repo),
        "project_path_hash": _path_hash16(repo),
        "request": request,
        "git": {"base_commit": _git_head(repo), "diff_hash": diff_hash(changes)},
        "changes": changes,
        # the full ledger: green, red and stale entries alike — a receipt that hid a stale
        # marker would be exactly the stale green the issue forbids
        "verification": [
            {
                "claim": e.claim,
                "command": e.command,
                "exit_code": e.exit_code,
                "ok": e.ok,
                "scope": e.scope,
                "recorded_at": e.recorded_at,
                "fingerprint": e.fingerprint,
                "stale": e.stale,
                "detail": e.detail,
            }
            for e in ledger.entries
        ],
        "not_verified": list(outcome.not_verified),
        "model": {
            "name": model,
            "performance": performance,
            "seed": seed,
            "measured_profile": measured_profile,
        },
        "outcome": {
            "status": str(outcome.status),
            "summary": outcome.summary,
            "steps": outcome.steps,
        },
    }
    return cast(dict[str, Any], redact_deep(receipt, Profile.TRACE))


def write_run_receipt(
    session_path: Path,
    *,
    session_id: str,
    request: str,
    outcome: TaskOutcome,
    ledger: VerificationLedger,
    repo: Path,
    model: str = "",
    performance: str = "",
    seed: int | None = None,
    measured_profile: str = "",
) -> Path:
    path = receipt_path(session_path)
    doc = build_receipt(
        session_id=session_id,
        request=request,
        outcome=outcome,
        ledger=ledger,
        repo=repo,
        model=model,
        performance=performance,
        seed=seed,
        measured_profile=measured_profile,
    )
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    return path


# ---------------------------------------------------------------- validation


def validate_receipt(doc: Any) -> list[str]:
    """The published schema's checks, executable: [] means valid."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["receipt must be a JSON object"]
    receipt = cast(dict[str, Any], doc)
    if receipt.get("kind") != RECEIPT_KIND:
        errors.append(f"kind must be {RECEIPT_KIND!r}")
    if receipt.get("schema_version") != RECEIPT_SCHEMA_VERSION:
        errors.append(f"schema_version must be {RECEIPT_SCHEMA_VERSION}")
    for key in ("session_id", "created_at", "request"):
        if not isinstance(receipt.get(key), str):
            errors.append(f"{key} must be a string")
    git_doc = receipt.get("git")
    if not isinstance(git_doc, dict):
        errors.append("git must be an object")
    else:
        git_fields = cast(dict[str, Any], git_doc)
        if not isinstance(git_fields.get("base_commit"), str):
            errors.append("git.base_commit must be a string")
        if not isinstance(git_fields.get("diff_hash"), str):
            errors.append("git.diff_hash must be a string")
    changes = receipt.get("changes")
    if not isinstance(changes, list):
        errors.append("changes must be an array")
    else:
        for index, raw in enumerate(cast(list[Any], changes)):
            if not isinstance(raw, dict):
                errors.append(f"changes[{index}] must be an object")
                continue
            row = cast(dict[str, Any], raw)
            if not isinstance(row.get("path"), str):
                errors.append(f"changes[{index}] must have a string path")
            elif row.get("sha256") is not None and not isinstance(row.get("sha256"), str):
                errors.append(f"changes[{index}].sha256 must be a string or null")
    verified = receipt.get("verification")
    if not isinstance(verified, list):
        errors.append("verification must be an array")
    else:
        for index, raw in enumerate(cast(list[Any], verified)):
            if not isinstance(raw, dict):
                errors.append(f"verification[{index}] must be an object")
                continue
            entry = cast(dict[str, Any], raw)
            if not isinstance(entry.get("claim"), str) or not isinstance(entry.get("command"), str):
                errors.append(f"verification[{index}] needs string claim and command")
            if not isinstance(entry.get("ok"), bool) or not isinstance(entry.get("stale"), bool):
                errors.append(f"verification[{index}] needs boolean ok and stale")
            if not isinstance(entry.get("scope"), str):
                errors.append(f"verification[{index}].scope must be a string")
            if entry.get("exit_code") is not None and not isinstance(entry.get("exit_code"), int):
                errors.append(f"verification[{index}].exit_code must be an integer or null")
    not_verified = receipt.get("not_verified")
    if not isinstance(not_verified, list) or not all(
        isinstance(item, str) for item in cast(list[Any], not_verified)
    ):
        errors.append("not_verified must be an array of strings")
    model_doc = receipt.get("model")
    if not isinstance(model_doc, dict) or not isinstance(
        cast(dict[str, Any], model_doc).get("name"), str
    ):
        errors.append("model must be an object with a string name")
    outcome_doc = receipt.get("outcome")
    if not isinstance(outcome_doc, dict):
        errors.append("outcome must be an object")
    else:
        outcome_fields = cast(dict[str, Any], outcome_doc)
        for key in ("status", "summary"):
            if not isinstance(outcome_fields.get(key), str):
                errors.append(f"outcome.{key} must be a string")
    return errors


def load_receipt(path: Path) -> dict[str, Any]:
    """Read and schema-check a receipt; raises ValueError with the problems for the CLI."""
    doc = cast(dict[str, Any], json.loads(path.read_text()))
    problems = validate_receipt(doc)
    if problems:
        raise ValueError("invalid receipt: " + "; ".join(problems))
    return doc


def verify_against_tree(doc: dict[str, Any], repo: Path) -> list[str]:
    """Re-hash the working tree: an edited (or vanished, or new) file is reported, not
    trusted. The receipt is a claim about the tree *then*; only this comparison says *now*."""
    problems: list[str] = []
    raw_rows = doc.get("changes")
    if not isinstance(raw_rows, list):
        return ["corrupt changes list"]
    for entry in cast(list[Any], raw_rows):
        row = cast(dict[str, Any], entry)
        if not isinstance(entry, dict) or not isinstance(row.get("path"), str):
            return ["corrupt changes list", *problems]
        current = file_fingerprints(repo, [str(row["path"])])
        expected_hash: str | None = row.get("sha256")
        actual_hash: str | None = current[0]["sha256"]
        if actual_hash != expected_hash:
            problems.append(
                f"{row['path']}: changed since verification "
                f"(expected {expected_hash or 'absent'}, found {actual_hash or 'absent'})"
            )
    return problems


# ---------------------------------------------------------------- rendering


def render_markdown(doc: dict[str, Any]) -> str:
    """A PR-shaped rendering: what changed, what ran, what was skipped — quote-checkable."""
    outcome = cast(dict[str, Any], doc.get("outcome") or {})
    changes: list[dict[str, Any]] = [
        row for row in cast(list[Any], doc.get("changes") or []) if isinstance(row, dict)
    ]
    verified: list[dict[str, Any]] = [
        row for row in cast(list[Any], doc.get("verification") or []) if isinstance(row, dict)
    ]
    model = cast(dict[str, Any], doc.get("model") or {})
    git_doc = cast(dict[str, Any], doc.get("git") or {})
    lines = [
        f"### Run receipt ({outcome.get('status', 'unknown')})",
        "",
        str(outcome.get("summary") or ""),
        "",
        f"**Changed ({len(changes)} files)**",
        *(
            [f"- `{row['path']}`" + ("" if row.get("sha256") else " (deleted)") for row in changes]
            or ["- (nothing)"]
        ),
        "",
        "**Verified**",
        *(
            [
                f"- {e.get('claim')} [{e.get('scope')}]: `{e.get('command')}`"
                f" → exit {e.get('exit_code')}" + (" — STALE" if e.get("stale") else "")
                for e in verified
            ]
            or ["- (no verification ran)"]
        ),
        "",
        "**Not verified**",
        *(
            [f"- {item}" for item in cast(list[str], doc.get("not_verified") or [])]
            or ["- (nothing left unchecked)"]
        ),
        "",
        f"**Model**: {model.get('name') or 'unknown'}"
        f" · performance={model.get('performance') or '?'}"
        + f" · seed={model.get('seed') if model.get('seed') is not None else 'fresh'}"
        + (f" · profile={model.get('measured_profile')}" if model.get("measured_profile") else ""),
        "",
        f"base `{git_doc.get('base_commit') or 'unborn'}`"
        f" · diff `{git_doc.get('diff_hash')}` · receipt v{doc.get('schema_version')}",
    ]
    return "\n".join(lines).strip() + "\n"
