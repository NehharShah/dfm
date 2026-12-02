"""`dfm benchmark`: ablation benchmarks over fixture tasks."""

from dfm.benchmark import baseline
from dfm.benchmark.runner import (
    ABLATIONS,
    OUTCOMES,
    AnswerCoder,
    CancelAfterCoder,
    ReferenceCoder,
    RunResult,
    classify_outcome,
    integrity_violations,
    reference_coder,
    run_suite,
    run_task,
    table,
    write_results,
)
from dfm.benchmark.tasks import BY_ID, TASKS, BenchTask

__all__ = [
    "ABLATIONS",
    "BY_ID",
    "OUTCOMES",
    "TASKS",
    "AnswerCoder",
    "BenchTask",
    "CancelAfterCoder",
    "ReferenceCoder",
    "RunResult",
    "baseline",
    "classify_outcome",
    "integrity_violations",
    "reference_coder",
    "run_suite",
    "run_task",
    "table",
    "write_results",
]
