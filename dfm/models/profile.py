"""Per-model harness profiles: measured behavior, local data, never authority (issue #33).

A profile records what *this* model did on the short calibration benchmark (pass rate, steps,
tokens, wall time, loop proneness) and the harness settings it implies: tool format, reasoning
ceiling, thinking budget per level, compaction point and step limit. Two hard rules:

- **Local data**: files live under DFM's own data directory, keyed by the configured model
  string; nothing here is configuration a repository may touch or carry.
- **Tighten only**: a profile can lower a ceiling (fewer steps, less thinking, fold
  earlier). Every number is clamped back to the shipped defaults on load, so a corrupt or
  copied file can never hand the loop more rope than it started with.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

# The shipped ceilings (mirrors of the agent's defaults, the Word on defaults).
DEFAULT_MAX_STEPS = 25
DEFAULT_THINKING = {"low": 512, "medium": 1536, "high": 3072}
DEFAULT_COMPACTION_CHARS = 16_000
DEFAULT_COMPACTION_KEEP = 8_000
ROUND = 2


@dataclass
class ModelProfile:
    """One measured model: where the numbers came from, and what the harness should do."""

    model: str  # the configured model string the key is derived from
    tool_format: str = "json"  # "native" (function calls in the template) | "json"
    reasoning: str = "auto"  # ceiling: "auto" | "low" | "medium" (never above trained default)
    thinking: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_THINKING))
    max_steps: int = DEFAULT_MAX_STEPS
    compaction_chars: int = DEFAULT_COMPACTION_CHARS
    compaction_keep: int = DEFAULT_COMPACTION_KEEP
    loop_prone: bool = False
    # the comparable summary requested by #25's rigour, on stated hardware/settings
    pass_rate: float = 0.0
    mean_steps: float = 0.0
    mean_tokens: int = 0
    mean_wall_s: float = 0.0
    runs: int = 0
    tasks: tuple[str, ...] = ()
    environment: dict[str, str] = field(default_factory=lambda: {})
    calibrated_at: str = ""

    def clamp(self) -> ModelProfile:
        """Tenet: tighten only. Anything above the shipped default comes back down."""
        self.thinking = {
            level: max(1, min(int(value), DEFAULT_THINKING.get(level, 3072)))
            for level, value in self.thinking.items()
        }
        for level, default in DEFAULT_THINKING.items():
            self.thinking.setdefault(level, min(self.thinking.get(level, default), default))
        self.max_steps = max(1, min(self.max_steps, DEFAULT_MAX_STEPS))
        self.compaction_chars = max(2_000, min(self.compaction_chars, DEFAULT_COMPACTION_CHARS))
        self.compaction_keep = max(1_000, min(self.compaction_keep, DEFAULT_COMPACTION_KEEP))
        if self.reasoning not in {"auto", "low", "medium", "high"}:
            self.reasoning = "auto"
        if self.tool_format not in {"native", "json"}:
            self.tool_format = "json"
        return self

    def summary(self) -> str:
        return (
            f"pass {self.pass_rate:.0%} · steps {self.mean_steps:.1f} · "
            f"tokens {self.mean_tokens} · wall {self.mean_wall_s:.1f}s over {self.runs} run(s)"
            + (" · loop-prone (thinking lowered)" if self.loop_prone else "")
            + (
                f" · {self.environment.get('machine', '')}"
                if self.environment.get("machine")
                else ""
            )
        )


def profile_key(model: str | Path) -> str:
    """A filesystem-safe, case-insensitive key for a model string (path or served name)."""
    text = str(model).strip().lower()
    safe = "".join(ch if ch.isalnum() or ch in "._-+" else "_" for ch in text)
    return (safe or "unnamed")[-120:]


def profile_path(data_dir: Path, model: str | Path) -> Path:
    return data_dir / "profiles" / f"{profile_key(model)}.json"


def load_profile(data_dir: Path, model: str | Path) -> ModelProfile | None:
    """The profile for this model, clamped; absent or unreadable means 'uncalibrated
    defaults' (which `dfm doctor` says out loud)."""
    path = profile_path(data_dir, model)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    known = {f.name for f in ModelProfile.__dataclass_fields__.values()}  # type: ignore[attr-defined]
    payload = {k: v for k, v in data.items() if k in known}
    profile = ModelProfile(**payload)
    profile.model = str(model)
    return profile.clamp()


def save_profile(data_dir: Path, profile: ModelProfile) -> Path:
    if not profile.calibrated_at:
        profile.calibrated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    profile = profile.clamp()
    path = profile_path(data_dir, profile.model)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(profile), indent=1, sort_keys=True))
    tmp.replace(path)
    return path


def from_results(
    model: str,
    results: list[Any],  # RunResult-shaped: outcome fields read narrowly below
    *,
    tool_format: str,
    environment: dict[str, str],
    tasks: tuple[str, ...],
) -> ModelProfile:
    """Turn a completed short benchmark into a profile. Measurements first, edits after:
    the loop-proneness flag (any run that ended because the model repeated itself) is what
    *lowers* the thinking budget — the acceptance's 'loop-prone fixture' path."""
    finished = [r for r in results if getattr(r, "status", "") in {"pass", "fail"}]
    total = len(finished) or 1
    passed = [r for r in finished if getattr(r, "status", "") == "pass"]
    looped = [
        r
        for r in finished
        if "repeated" in str(getattr(r, "summary", ""))
        or "repeated" in str(getattr(r, "detail", ""))
    ]
    profile = ModelProfile(
        model=model,
        tool_format=tool_format,
        loop_prone=bool(looped),
        pass_rate=round(len(passed) / total, ROUND + 2),
        mean_steps=round(sum(getattr(r, "steps", 0) for r in finished) / total, ROUND),
        mean_tokens=round(sum(getattr(r, "tokens_out", 0) for r in finished) / total),
        mean_wall_s=round(sum(getattr(r, "wall_ms", 0) for r in finished) / total / 1000, ROUND),
        runs=len(finished),
        tasks=tasks,
        environment=dict(environment),
    )
    if profile.loop_prone:
        # the acceptance rule: calm it down two notches from wherever the defaults sit
        profile.thinking = {lvl: max(64, budget // 4) for lvl, budget in DEFAULT_THINKING.items()}
        profile.reasoning = "low"
    return profile.clamp()
