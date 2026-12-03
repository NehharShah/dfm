"""Calibrated harness profiles (#33): measured into a local file, loaded clamped to the
shipped ceilings, and read by the loop without a line of code changing per model."""

import json
from pathlib import Path

from typer.testing import CliRunner

from dfm.benchmark import RunResult
from dfm.cli.app import app
from dfm.config import ConfigOverrides, state_dirs
from dfm.models.base import GenerateRequest, GenerateResult, ModelHealth
from dfm.models.calibrate import calibrate, calibrate_from_results
from dfm.models.profile import (
    DEFAULT_THINKING,
    ModelProfile,
    load_profile,
    save_profile,
)
from dfm.orchestration.agent import AgentLoop
from dfm.orchestration.runtime import Runtime
from tests.helpers import DONE, FIX, ScriptedCoder


class StubModel:
    """Minimal Model-protocol stand-in: what calibrate only reads (name, tool hint)."""

    def __init__(self, name: str, native_tools: bool) -> None:
        self.name = name
        self.native_tools = native_tools

    async def healthcheck(self) -> ModelHealth:
        return ModelHealth(self.name, True, "stub")

    async def generate(self, request: GenerateRequest) -> GenerateResult:
        return GenerateResult("{}", self.name, 1)

    async def stream(self, request: GenerateRequest):
        yield ""


def clean_results() -> list[RunResult]:
    return [
        RunResult(
            "python-bug",
            "full",
            1,
            "pass",
            steps=4,
            tokens_out=80,
            wall_ms=900.0,
            summary="done",
            outcome="success",
        )
        for _ in range(3)
    ]


def loopy_results() -> list[RunResult]:
    return [
        RunResult(
            "python-bug",
            "full",
            1,
            "fail",
            steps=20,
            tokens_out=900,
            wall_ms=5000.0,
            summary="the model repeated `read src/calc/ops.py`",
            detail="repeated",
            outcome="failed",
        )
    ]


def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


def test_two_models_calibrate_to_different_stored_profiles(tmp_path: Path) -> None:
    """Acceptance 1: two models, two profiles — different numbers, written, readable back."""
    fast = calibrate_from_results(
        StubModel("model-a", native_tools=True),
        clean_results(),
        environment={"machine": "m5-pro", "dfm": "0.0.13"},
    )
    loopy = calibrate_from_results(
        StubModel("model-b", native_tools=False),
        loopy_results(),
        environment={"machine": "m5-pro", "dfm": "0.0.13"},
    )
    assert fast.pass_rate == 1.0 and not fast.loop_prone
    assert loopy.loop_prone and loopy.pass_rate < 1.0
    assert fast.tool_format == "native" and loopy.tool_format == "json"  # from each model's hint
    assert fast.thinking == dict(DEFAULT_THINKING)
    assert loopy != fast  # two different, comparable profiles

    path = save_profile(data_dir(tmp_path), fast)
    stored = json.loads(path.read_text())
    assert stored["pass_rate"] == 1.0 and stored["tool_format"] == "native"
    reloaded = load_profile(data_dir(tmp_path), "model-a")
    assert reloaded is not None
    assert reloaded.summary().startswith("pass 100%") and "m5-pro" in reloaded.summary()


def test_a_profile_can_only_tighten_the_shipped_ceilings(tmp_path: Path) -> None:
    profile = ModelProfile(
        model="m",
        max_steps=100,
        compaction_chars=99_999,
        compaction_keep=4,
        thinking={"high": 99_999, "low": 1},
        reasoning="banana",
        tool_format="telepathy",
    )
    save_profile(data_dir(tmp_path), profile)
    loaded = load_profile(data_dir(tmp_path), "m")
    assert loaded is not None
    assert loaded.max_steps == 25
    assert loaded.compaction_chars == 16_000
    assert loaded.compaction_keep == 1_000  # below the floor counts as tightening, floored at 1000
    assert loaded.thinking["high"] == DEFAULT_THINKING["high"]
    assert loaded.reasoning == "auto" and loaded.tool_format == "json"

    junk = data_dir(tmp_path) / "profiles" / "junk.json"
    junk.write_text("{ not json")
    assert load_profile(data_dir(tmp_path), "junk") is None  # unreadable = uncalibrated defaults


async def test_profile_changes_thinking_and_tool_format_without_code_changes(
    calc_repo: Path, home: Path
) -> None:
    """Acceptance 2: the only edit is the profile file; the very next requests carry its
    numbers (thinking budget, JSON-only tools, step cap)."""
    key = "configured-fixture-model"
    save_profile(
        state_dirs().data,
        ModelProfile(
            model=key,
            tool_format="json",
            thinking={"low": 64, "medium": 128, "high": 256},
            max_steps=7,
            compaction_chars=9_000,
            compaction_keep=4_000,
        ),
    )
    rt = Runtime.create(
        calc_repo,
        request="fix the failing test",
        mode="implement",
        overrides=ConfigOverrides(
            offline=True,
            settings={"models.primary.model": key},
        ),
    )
    coder = ScriptedCoder(FIX, DONE)
    try:
        loop = AgentLoop(rt, coder=coder)
        assert loop.profile is not None and loop.profile.model == key
        assert loop.max_steps == 7  # clamped into the loop's step budget
        outcome = await loop.run("fix the failing test")
        assert outcome.status == "completed", outcome.report()
        first = coder.requests[0]
        assert first.thinking_budget == 128  # auto picks medium; profile says 128
        assert first.tools is None  # profile measured json-only: the native tool list is gone
        assert loop.history_chars == 9_000 and loop.history_keep_chars == 4_000
    finally:
        await rt.close("completed")
    (state_dirs().data / "profiles" / f"{key}.json").unlink(missing_ok=True)


async def test_a_loop_prone_run_gets_a_lower_thinking_budget(tmp_path: Path) -> None:
    """Acceptance 3: a real fixture model that repeats itself ends in a profile whose thinking
    budget and reasoning ceiling are below the defaults — measured, not declared."""

    looper = ScriptedCoder(
        {"action": "read", "reason": "again", "path": "src/calc/ops.py"}  # one action: forever
    )
    results = await calibrate(
        looper,  # type: ignore[arg-type]
        tasks=("python-bug",),
        repeat=1,
        workdir=tmp_path / "bench",
    )
    profile = results.profile
    assert profile.loop_prone, profile.summary()
    assert profile.thinking["high"] < DEFAULT_THINKING["high"]
    assert profile.thinking["medium"] < DEFAULT_THINKING["medium"]
    assert profile.reasoning == "low"
    assert profile.runs >= 1 and profile.summary()  # comparable summary, stated numbers


def test_calibration_cli_refuses_to_invent_models(home: Path) -> None:
    """Acceptance 4: no model, no download — the calibrator stops at the lookup."""
    runner = CliRunner()
    result = runner.invoke(app, ["models", "calibrate", "no-such-model-xyz-here"])
    assert result.exit_code == 1
    assert "never downloads" in result.output
