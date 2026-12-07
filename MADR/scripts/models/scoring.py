"""Metrics of one daily simulation, for every model.

execution_protocol.score_period gives NSE, RMSE, PBIAS, KGE and the two flow ratios on the
days that have observations, and the four hydrograph statistics (peak timing, peak
magnitude, recession, baseflow index) only when no day of the evaluation period lacks an
observation. A station with a few missing days would lose the four statistics entirely.

score_daily keeps that result and, for a station with gaps, adds the four statistics
computed on the days that have observations, taken in order: the day before a gap and the
day after it become neighbours. The simulated series is reduced to the same days, so
positions still correspond. What a gap can distort is limited to its surroundings: a
recession fitted across it, the baseflow filter for the days after it, and a peak within a
few days of it. The status names the case and n_observation_gaps counts the gaps, so a
reader can judge it; with many or long gaps treat the four statistics with care.

VIC + Lohmann goes through score_daily as well (vic_runner.run_once).
"""
from __future__ import annotations

import datetime as dt

from .. import vic_runner
from ..execution_protocol import is_finite, score_period

GAP_STATUS = "temporal_signatures_omitted_for_observation_gaps"
BRIDGED_STATUS = "temporal_signatures_on_days_with_observations"


def score_daily(observed, simulated, start: dt.date, end: dt.date):
    metrics = score_period(observed, simulated, start, end)
    if metrics.get("diagnostic_status") != GAP_STATUS:
        return metrics
    days = sorted(day for day, value in observed.items()
                  if start <= day <= end and is_finite(value) and value >= 0)
    obs = [float(observed[day]) for day in days]
    sim = [float(simulated[day]) for day in days]
    metrics.update(
        peak_timing_bias_days=vic_runner._peak_timing_bias(sim, obs),
        peak_magnitude_bias_pct=vic_runner._peak_magnitude_bias(sim, obs),
        recession_k_ratio=vic_runner._recession_k_ratio(sim, obs),
        baseflow_index_bias_pct=vic_runner._baseflow_index_bias(sim, obs),
        diagnostic_status=BRIDGED_STATUS,
        n_observation_gaps=sum((b - a).days != 1 for a, b in zip(days, days[1:]))
        + (days[0] != start) + (days[-1] != end))
    return metrics
