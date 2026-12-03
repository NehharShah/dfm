"""`dfm models calibrate`: a short, fixed benchmark that turns observed behavior into a
model profile (issue #33).

Fixed tasks (the no-toolchain fixture subset), stated repeats, a stated environment — the
report prints exactly what a comparison (#25) needs: pass rate, steps, tokens, wall time,
hardware and settings. Nothing here downloads anything: the model must already exist, either
as a loopback endpoint that is configured, or as local weights on disk.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dfm.benchmark import BY_ID, BenchTask, RunResult, run_suite
from dfm.models.base import Model, ModelError
from dfm.models.profile import ModelProfile, from_results, save_profile

# Fixed: no extra toolchains on any machine (python-bug is the shortest honest task).
DEFAULT_TASKS = ("python-bug", "security-regression", "review-comment-repair")


@dataclass
class Calibration:
    profile: ModelProfile
    report: list[str]
    results: list[RunResult]
    saved: Path | None = None


def tool_format_of(model: Model) -> str:
    """What the model itself already claims: the MLX worker learns native-tools from the chat
    template at load; the loopback provider mirrors its catalog. Unknown → json (conservative)."""
    hint = getattr(model, "native_tools", None)
    if isinstance(hint, bool):
        return "native" if hint else "json"
    metadata = getattr(getattr(model, "entry", None), "native_tools", None)
    if isinstance(metadata, bool):
        return "native" if metadata else "json"
    return "json"


async def calibrate(
    model: Model,
    *,
    tasks: tuple[str, ...] = DEFAULT_TASKS,
    repeat: int = 1,
    workdir: Any = None,
) -> Calibration:
    """Run the fixed benchmark with this model, build and clamp the profile, report it.

    The caller supplies `workdir` (benchmark output dir) and saves the profile; this returns
    measurements so the CLI can print the same numbers it stores."""
    chosen: list[BenchTask] = []
    for name in tasks:
        if name not in BY_ID:
            raise ModelError(f"unknown calibration task {name!r}")
        chosen.append(BY_ID[name])  # needs=[]: skips nothing, runs everywhere
    results = await run_suite(
        chosen,
        ["full"],
        workdir=workdir,
        coder=model,
        repeat=max(1, repeat),
    )
    from dfm.benchmark import baseline

    environment = baseline.environment(None)
    environment["model"] = getattr(model, "name", "unknown")
    profile = from_results(
        getattr(model, "name", "unknown-model"),
        results,
        tool_format=tool_format_of(model),
        environment=environment,
        tasks=tuple(t.id for t in chosen),
    )
    report = [
        f"{profile.model}: {profile.summary()}",
        f"  tool format: {profile.tool_format}   reasoning ceiling: {profile.reasoning}   "
        f"thinking: low {profile.thinking.get('low')} / medium {profile.thinking.get('medium')} / "
        f"high {profile.thinking.get('high')}",
        f"  steps ≤ {profile.max_steps}, compaction folds at {profile.compaction_chars} chars "
        f"(keeps {profile.compaction_keep})",
        f"  environment: {environment.get('dfm', '?')} · {environment.get('machine', '?')} · "
        f"{environment.get('python', '?')}",
    ]
    if profile.loop_prone:
        report.append(
            "  loop-prone: thinking budget lowered to 768/384/128 and reasoning ceiling 'low'"
        )
    for r in results:
        mark = r.status
        report.append(
            f"  {r.task} [{r.ablation}] {mark} steps={r.steps} "
            f"tokens_out={r.tokens_out} wall={r.wall_ms / 1000:.1f}s"
            + (f" detail={r.detail[:80]}" if r.detail and r.status != "pass" else "")
        )
    return Calibration(profile=profile, report=report, results=results)


def calibrate_from_results(
    model: Model,
    results: list[RunResult],
    *,
    environment: dict[str, str] | None = None,
    tasks: tuple[str, ...] = DEFAULT_TASKS,
) -> ModelProfile:
    """The pure half (tests use this): measurements → clamped profile, no I/O."""
    from dfm.benchmark import baseline

    return from_results(
        getattr(model, "name", "unknown-model"),
        results,
        tool_format=tool_format_of(model),
        environment=dict(environment or baseline.environment(None)),
        tasks=tasks,
    )


def write(profile: ModelProfile, data_dir: Any) -> Any:
    return save_profile(data_dir, profile)
