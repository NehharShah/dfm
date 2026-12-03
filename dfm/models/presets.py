"""Performance presets: an interactive choice of what the machine is for, resolved once
before any weights load (issue #25)."""

from __future__ import annotations

from dfm.config.model import ModelsSettings
from dfm.models.thermal import limit_level

QUIET_CONTEXT_CAP = 16_384


def performance_bounds(models: ModelsSettings) -> tuple[int, int | None]:
    """(context-token cap, thermal pacing level) for `models.performance`.

    quiet — at most 16k context, pacing from *moderate* pressure (the machine stays cool and
    quiet; less room per conversation).
    balanced — the configured context and pacing: what `models.thermal_limit` says.
    maximum — the configured context, never pausing for heat (the laptop will get loud).
    Cap 0 means "no extra cap".
    """
    if models.performance == "quiet":
        return QUIET_CONTEXT_CAP, limit_level("moderate")
    if models.performance == "maximum":
        return 0, None
    return 0, limit_level(models.thermal_limit)
