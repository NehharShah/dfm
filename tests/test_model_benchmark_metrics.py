"""The controlled-benchmark machinery (#25): performance presets, the prefill/decode report
and the environment line an honest comparison needs. (The actual measured run needs a model
installed; this file covers everything deterministically testable around it.)"""

from dfm.config.model import ModelsSettings
from dfm.models.mlx.evaluate import EvalResult, environment, report
from dfm.models.mlx.model import LocalModelSpec
from dfm.models.presets import QUIET_CONTEXT_CAP, performance_bounds


def test_quiet_balanced_maximum_bounds() -> None:
    quiet = performance_bounds(ModelsSettings(performance="quiet"))
    assert quiet == (QUIET_CONTEXT_CAP, 1)  # capped context, pacing from moderate pressure

    balanced = performance_bounds(ModelsSettings(performance="balanced", thermal_limit="heavy"))
    assert balanced == (0, 2)  # configured context, the configured threshold

    maximum = performance_bounds(ModelsSettings(performance="maximum"))
    assert maximum == (0, None)  # no cap, never pauses for heat


def test_bounds_reach_the_model_spec() -> None:
    from dfm.models.thermal import LEVELS  # noqa: F401 — documents that level 1 is moderate

    cap, pace = performance_bounds(ModelsSettings(performance="quiet"))
    spec = LocalModelSpec(
        "primary", __import__("pathlib").Path("/tmp/m"), "m", min(32768, cap), thermal_limit=pace
    )
    assert spec.context == QUIET_CONTEXT_CAP
    assert spec.thermal_limit == 1


def test_report_names_prefill_decode_thermal_and_repeats() -> None:
    runs = [
        EvalResult(
            "qwen-test",
            passed=["fix_function", "patch_action"],
            failed=["compiler_error"],
            load_s=3.0,
            tokens_per_s=28.0,
            prefill_tps=410.0,
            peak_gb=6.1,
            thermal_pause_s=1.5,
            seconds=50.0,
        ),
        EvalResult(
            "qwen-test",
            passed=["fix_function", "patch_action", "compiler_error"],
            load_s=4.0,
            tokens_per_s=30.0,
            prefill_tps=430.0,
            peak_gb=6.3,
            thermal_pause_s=0.5,
            seconds=45.0,
        ),
    ]
    lines = report(runs, {"dfm": "0.0.13", "machine": "arm64 (26.0)"})
    text = "\n".join(lines)
    assert "2 run(s): 5/6 checks passed" in text
    assert "mean load 3.5s" in text
    assert "decode 29.0 tok/s" in text
    assert "prefill 420.0 tok/s" in text  # explicit, never merged with decode
    assert "thermal rest 2.0s" in text
    assert "peak memory 6.3 GB" in text
    assert "run 1" in text and "run 2" in text
    assert "dfm=0.0.13" in lines[0] and "machine=" in lines[0]


def test_environment_states_the_reproduction_bounds() -> None:
    env = environment()
    assert {"dfm", "python", "machine", "settings"} <= set(env)
    assert "16384" in env["settings"] and "offline" in env["settings"]
