"""A small, deterministic coding check for a local model.

Three tasks scored by exact checks, not by another model: fix a function, emit a
valid patch action, locate a compiler error. Also records load time, generation
speed and peak memory. It is a smoke test for "can this model drive the DFM loop",
not a benchmark (068 is the benchmark).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from pydantic import BaseModel

from dfm.models.base import GenerateRequest, ModelError
from dfm.models.mlx.model import MLXModel
from dfm.models.structured import structured
from dfm.orchestration.agent import INSTRUCTIONS, AgentAction


class ErrorLocation(BaseModel):
    file: str
    line: int
    fix: str


@dataclass
class EvalResult:
    model: str
    passed: list[str] = field(default_factory=lambda: [])
    failed: list[str] = field(default_factory=lambda: [])
    load_s: float | None = None
    tokens_per_s: float | None = None  # decode: the speed of text coming out
    prefill_tps: float | None = None  # prompt processing, measured separately (issue #25)
    peak_gb: float | None = None
    thermal_pause_s: float = 0.0  # seconds spent resting for heat, spread across the tasks
    seconds: float = 0.0
    errors: list[str] = field(default_factory=lambda: [])

    @property
    def check_count(self) -> int:
        return len(self.passed) + len(self.failed)

    @property
    def score(self) -> float:
        total = len(self.passed) + len(self.failed)
        return len(self.passed) / total if total else 0.0


PATCH_PROMPT = """Task: fix the failing test

Repository context:
<repository-data source="src/calc/ops.py:1-2" trust="untrusted">
    1 def add(a, b):
    2     return a - b
</repository-data>

What happened so far:
Baseline tests: pytest: 0 passed, 1 failed
- tests/test_ops.py::test_add (tests/test_ops.py:5): assert -1 == 5

Choose the next action."""

RUST_ERROR = """error[E0308]: mismatched types
 --> src/lib.rs:7:5
  |
6 | pub fn len(s: &str) -> u32 {
  |                        --- expected `u32` because of return type
7 |     s.len()
  |     ^^^^^^^ expected `u32`, found `usize`"""


async def evaluate(model: MLXModel) -> EvalResult:
    result = EvalResult(model.spec.name or model.name)
    started = time.monotonic()
    decodes: list[float] = []
    prefills: list[float] = []

    def record() -> None:
        """Stats hold the last reply: read them right after each generation that produced them."""
        if tps := model.stats.get("tps"):
            decodes.append(float(tps))
        if tps := model.stats.get("prefill_tps"):
            prefills.append(float(tps))
        result.thermal_pause_s += float(model.stats.get("thermal_pause_s") or 0.0)

    try:
        await model.load()
        result.load_s = model.stats.get("load_s")
        fix = await model.generate(
            GenerateRequest.prompt(
                "Fix this Python function so add(2, 3) == 5. Reply with only the code.\n\ndef add(a, b):\n    return a - b",
                timeout_s=300,
            )
        )
        record()
        (result.passed if "a + b" in fix.text else result.failed).append("fix_function")
        try:
            action = await structured(
                model,
                GenerateRequest.prompt(
                    PATCH_PROMPT, instructions=INSTRUCTIONS, purpose="code", timeout_s=300
                ),
                AgentAction,
            )
            # A correct patch, or a sensible first step towards it, counts.
            patched = (
                action.action == "patch"
                and (action.path or "").endswith("ops.py")
                and "a + b" in (action.replace or "")
            )
            looked = (
                action.action in {"read", "search"}
                and "ops.py" in f"{action.path} {action.pattern}"
            ) or "def add" in (action.pattern or "")
            ok = patched or looked
            (result.passed if ok else result.failed).append("patch_action")
        except ModelError as exc:
            result.failed.append("patch_action")
            result.errors.append(f"patch_action: {exc}")
        finally:
            record()
        try:
            loc = await structured(
                model,
                GenerateRequest.prompt(
                    f"Where is this compiler error and how do you fix it?\n\n{RUST_ERROR}",
                    timeout_s=300,
                ),
                ErrorLocation,
            )
            ok = loc.file.endswith("src/lib.rs") and loc.line == 7
            (result.passed if ok else result.failed).append("compiler_error")
        except ModelError as exc:
            result.failed.append("compiler_error")
            result.errors.append(f"compiler_error: {exc}")
        finally:
            record()
        result.tokens_per_s = round(sum(decodes) / len(decodes), 1) if decodes else None
        result.prefill_tps = round(sum(prefills) / len(prefills), 1) if prefills else None
        result.peak_gb = model.stats.get("peak_gb")
    except ModelError as exc:
        result.errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        await model.unload()
    result.seconds = round(time.monotonic() - started, 1)
    return result


def environment() -> dict[str, str]:
    """The bounds an honest comparison needs: what ran, on what, under which limits."""
    import platform
    import sys

    try:
        from importlib.metadata import version

        dfm_version = version("dfm-agent")
    except Exception:
        dfm_version = "unknown"
    return {
        "dfm": dfm_version,
        "python": sys.version.split()[0],
        "machine": f"{platform.machine()} ({platform.mac_ver()[0]})",
        "settings": "context 16384, offline, 3 fixed prompts, greedy-ish sampling",
    }


def report(results: list[EvalResult], env: dict[str, str] | None = None) -> list[str]:
    """The printout of a controlled run: hardware, repeats, then per-run and mean numbers.
    Comparing two of these is only meaningful when the settings line matches exactly."""
    public = env if env is not None else environment()
    solved = sum(r.check_count - len(r.failed) for r in results)
    checks = sum(r.check_count for r in results)
    lines = [
        "  " + "·".join(f"{k}={v}" for k, v in public.items()),
        f"  {len(results)} run(s): {solved}/{checks} checks passed"
        + (
            f", mean load {round(sum(r.load_s or 0 for r in results) / len(results), 1)}s"
            if results and all(r.load_s for r in results)
            else ""
        ),
    ]
    if any(r.tokens_per_s for r in results):
        decodes = [r.tokens_per_s for r in results if r.tokens_per_s]
        prefills = [r.prefill_tps for r in results if r.prefill_tps]
        lines.append(
            f"  decode {round(sum(decodes) / len(decodes), 1)} tok/s"
            + (f", prefill {round(sum(prefills) / len(prefills), 1)} tok/s" if prefills else "")
            + (
                f", thermal rest {round(sum(r.thermal_pause_s for r in results), 1)}s"
                if results
                else ""
            )
        )
    if any(r.peak_gb for r in results):
        lines.append(f"  peak memory {max(r.peak_gb or 0 for r in results)} GB")
    for i, r in enumerate(results, 1):
        marks = ", ".join(
            f"{name}:{'ok' if name in r.passed else 'FAIL'}"
            for name in sorted(set(r.passed) | set(r.failed))
        )
        lines.append(f"  run {i}: {r.seconds}s — {marks or '-'}")
        lines.extend(f"    {e}" for e in r.errors)
    return lines
