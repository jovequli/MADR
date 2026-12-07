"""Measured streamflow metrics and exploration samples as the agents see them.

Only measurements are rendered. No label, threshold or parameter suggestion is
derived from them here; interpretation is left to the agents.
"""
import math
from .prompt_source import get_text

METRIC_KEYS = (
    "NSE", "RMSE", "PBIAS", "KGE", "peak_ratio", "lowflow_ratio",
    "peak_timing_bias_days", "peak_magnitude_bias_pct", "recession_k_ratio",
    "baseflow_index_bias_pct",
)


def finite(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def fmt(value):
    number = finite(value)
    return "unavailable" if number is None else f"{number:.6g}"


def station_statistics(summary, sid):
    """The line(s) of an exploration summary that belong to one station.

    A line belongs to the station whose name it starts with. Matching the name anywhere in
    the line would give station "1" the lines of "10", and a short name the header."""
    prefix = f"{sid}:"
    return "\n".join(line for line in (summary or "").split("\n") if line.startswith(prefix))


# Samples listed per station by exploration_top_samples().
TOP_SAMPLES = 10


def exploration_top_samples(results, static_input_protocol=None, order=None):
    """The highest-NSE exploration samples of every station with the values they used.

    Measured values only: no mean, no label, no "better" side. One line per station, so
    that station_statistics() can hand a Worker its own line. Columns follow the order of
    the parameters in the model file, which does not depend on how the samples were
    stored; a parameter that was not varied is not listed.
    """
    if order is None:
        from . import model_spec
        order = model_spec.active().keys
    lines = [get_text('aux_exploration_samples_header', protocol=static_input_protocol)]
    for sid, result in results.items():
        samples = [s for s in result.get("all_results", []) if finite(s.get("nse")) is not None
                   and s.get("ok", True) is not False]
        if not samples:
            lines.append(f"{sid}: no valid exploration scores")
            continue
        ordered = sorted(samples, key=lambda s: float(s["nse"]), reverse=True)
        seen = {key for s in ordered for key in s.get("params", {})}
        keys = []
        for key in list(order) + sorted(seen - set(order)):
            values = [finite(s.get("params", {}).get(key)) for s in ordered]
            if key in seen and all(v is not None for v in values) and min(values) != max(values):
                keys.append(key)
        shown = ordered[:TOP_SAMPLES]
        rows = "; ".join(fmt(s["nse"]) + " | " + ", ".join(fmt(s["params"][key]) for key in keys) for s in shown)
        lines.append(f"{sid}: valid={len(ordered)}, NSE range=[{fmt(ordered[-1]['nse'])},{fmt(ordered[0]['nse'])}]; "
                     f"the {len(shown)} samples with the highest NSE, each as NSE | " + ", ".join(keys) + ": "
                     + (rows if keys else "no parameter varied"))
    return "\n".join(lines)
