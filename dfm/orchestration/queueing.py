"""The unattended task queue: durable items, honest states, patches for the morning
(issue #39).

The queue is one JSON file in state, rewritten atomically at **every** transition: pending →
running happens before any work starts, so a crash mid-item always leaves a `running`
streak that the next start converts to `interrupted` instead of a task quietly forgotten.
Each item runs exactly like `--attempts 1`: worktree-isolated, verified, ending as a patch
plus its receipt — nothing merges into anyone's tree from here. `run --require-ac` refuses
on battery so the *scheduler's* preference for wall power (cron/launchd/headless) holds;
the default only records what power looks like.

`pending` after `interrupted`/`failed`/`done` IS the report of what did not run.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, cast

from dfm.orchestration.attempts import run_attempts
from dfm.orchestration.implement import ImplementOptions
from dfm.orchestration.runtime import Runtime

ITEM_STATUSES = ("pending", "running", "interrupted", "done", "failed", "blocked")


def queue_file(data_dir: Path) -> Path:
    return data_dir / "queue.json"


def load_queue(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    payload = cast(dict[str, Any], raw)
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    return [cast(dict[str, Any], item) for item in cast(list[Any], items) if isinstance(item, dict)]


def save_queue(path: Path, items: list[dict[str, Any]]) -> None:
    """Atomic on purpose: a half-written queue would be worse than none."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "items": items}, indent=1))
    tmp.replace(path)


def add_items(path: Path, requests: list[str]) -> list[dict[str, Any]]:
    items = load_queue(path)
    existing = len(items)
    for offset, request in enumerate(requests):
        items.append(
            {
                "id": f"q{existing + offset + 1}",
                "request": request,
                "status": "pending",
                "created_at": time.time(),
            }
        )
    save_queue(path, items)
    return items


def recover(path: Path) -> list[str]:
    """Mark runs that outlived their process as `interrupted`; return those ids."""
    items = load_queue(path)
    interrupted = [str(item.get("id")) for item in items if str(item.get("status")) == "running"]
    if interrupted:
        for item in items:
            if str(item.get("status")) == "running":
                item["status"] = "interrupted"
                item["note"] = "the queue start found it still marked running"
                item["finished_at"] = time.time()
        save_queue(path, items)
    return interrupted


def on_ac_power() -> bool | None:
    """True on mains, False on battery, None when the machine will not say (or has none)."""
    try:
        out = subprocess.run(
            ["pmset", "-g", "batt"],  # noqa: S607 - fixed argv, PATH-resolved
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = out.stdout
    if "AC Power" in text:
        return True
    if "Battery Power" in text:
        return False
    return None


def report(items: list[dict[str, Any]]) -> dict[str, int]:
    summary = {status: 0 for status in ITEM_STATUSES}
    for item in items:
        status = str(item.get("status"))
        if status in summary:
            summary[status] += 1
    return summary


async def run_queue(
    path: Path,
    *,
    limit: int = 0,
    opts: ImplementOptions | None = None,
) -> dict[str, Any]:
    """Drain `pending` items in order (bounded by `limit`); transitions are saved as they
    happen. Returns the run's own report: what ran, what did not."""
    wired = recover(path)  # a crash's leftovers never look like healthy work
    items = load_queue(path)
    executed: list[dict[str, Any]] = []

    pending = [item for item in items if str(item.get("status")) == "pending"]
    if limit > 0:
        pending = pending[:limit]
    # items are marked running BEFORE any of their work: crash-safety by ordering
    for item in pending:
        item["status"] = "running"
        item["started_at"] = time.time()
        save_queue(path, items)

    for item in pending:
        request = str(item.get("request") or "")
        outcome_status, error_text = "failed", ""
        patch_path: str | None = None
        session_id = str(item.get("id") or "")
        receipt: str | None = None
        try:
            batch = await run_attempts(
                request,
                first=Runtime.create(  # one attempt: the queue's unit of work
                    Path.cwd(), request=request, mode="implement"
                ),
                follower=lambda _primary, item_request=request: Runtime.create(
                    Path.cwd(), request=item_request, mode="implement"
                ),  # unused at count=1
                count=1,
                preset="quiet",
                opts=opts,
            )
            winner = batch.attempts[0]
            outcome_status = str(winner.outcome.status)
            session_id = winner.outcome.session_id
            patch_path = str(winner.patch_path) if winner.patch_path else None
            receipt = str(winner.receipt) if winner.receipt else None
        except Exception as exc:  # a bad item fails alone, the queue goes on
            error_text = f"{type(exc).__name__}: {exc}"
        item["status"] = {
            "completed": "done",
            "blocked": "blocked",
        }.get(outcome_status, "failed")
        item["outcome"] = outcome_status
        item["session"] = session_id
        item["patch"] = patch_path
        item["receipt"] = receipt
        if error_text:
            item["error"] = error_text
        item["finished_at"] = time.time()
        save_queue(path, items)
        executed.append(
            {
                "id": item.get("id"),
                "status": item.get("status"),
                "patch": patch_path,
                "receipt": receipt,
            }
        )
    items = load_queue(path)
    return {
        "executed": executed,
        "interrupted": wired,
        "summary": report(items),
        "items": items,
    }
