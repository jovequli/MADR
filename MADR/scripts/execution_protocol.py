"""Shared parameter normalization, evaluation periods and score validation.

No optimizer, model call or file mutation happens on import."""
import datetime as dt
import math
from dataclasses import dataclass, asdict

from . import model_spec

# VIC + Lohmann values, for the modules that implement that model (vic_runner, routing,
# its caches and the single-agent comparison). Model-independent code reads model_spec.active().
_VIC = model_spec.get("vic_routing")
KEYS = _VIC.keys
SOIL_KEYS = _VIC.land_keys
EFFECTIVE_BOUNDS = dict(_VIC.frozen_bounds)
DECIMALS = dict(_VIC.decimals)

STATIC_INPUT_PROTOCOL = "minimal_static_sources_v1"

@dataclass(frozen=True)
class StaticInputProtocol:
    """One explicit source/content choice with defaults for direct constructors."""
    protocol: str = STATIC_INPUT_PROTOCOL
    storage: str = "markdown"
    worker_content: str = "minimal"

    def __post_init__(self):
        if self.protocol != STATIC_INPUT_PROTOCOL:
            raise ValueError("Unsupported static input protocol")
        if self.storage != "markdown":
            raise ValueError("static_input_protocol.storage must be markdown")
        if self.worker_content != "minimal":
            raise ValueError("Unsupported static_input_protocol.worker_content")


def validate_static_input_protocol(value=None):
    """Validate an explicit protocol dictionary or use constructor defaults.

    Deployment tools separately require and seal all three fields. No unknown
    keys or partial supplied dictionaries silently choose another source.
    """
    if value is None:
        return asdict(StaticInputProtocol())
    if isinstance(value, StaticInputProtocol):
        return asdict(value)
    keys = {"protocol", "storage", "worker_content"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("static_input_protocol requires exactly protocol, storage, worker_content")
    if any(not isinstance(value[k], str) for k in keys):
        raise ValueError("static_input_protocol values must be strings")
    return asdict(StaticInputProtocol(**value))

def validate_worker_evidence_mode(value="existing"):
    """Validate the Worker evidence mode; the default is existing."""
    if value != "existing":
        raise ValueError("worker_evidence_mode must be existing")
    return value

def _finite(value):
    if isinstance(value, bool):
        raise ValueError("Boolean parameter is not a number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Nonfinite parameter")
    return value

def normalize(raw, bounds=None):
    """Return the effective values of every parameter, preserving legacy rounding except unsafe edges."""
    spec = model_spec.active()
    keys, decimals, effective = spec.keys, spec.decimals, model_spec.effective_bounds()
    if set(raw) != set(keys):
        raise ValueError("Exactly the named parameters of " + spec.name + " are required")
    bounds = effective if bounds is None else bounds
    if set(bounds) != set(keys):
        raise ValueError("Bounds must cover exactly the parameters of " + spec.name)
    grid = {}
    p = {}
    for k in keys:
        lo, hi = map(_finite, bounds[k])
        lo = max(lo, effective[k][0])
        hi = min(hi, effective[k][1])
        if lo > hi:
            raise ValueError("Empty bounds: " + k)
        scale = 10 ** decimals[k]
        qlo = math.ceil(lo * scale - 1e-9) / scale
        qhi = math.floor(hi * scale + 1e-9) / scale
        if qlo > qhi:
            raise ValueError("No representable value: " + k)
        grid[k] = (qlo, qhi)
        p[k] = min(hi, max(lo, _finite(raw[k])))

    def repair_order():
        for low, high, gap in spec.strict_order:
            if p[high] > p[low]:
                continue
            p[high] = min(grid[high][1], max(grid[high][0], p[low] + gap))
            if p[high] <= p[low]:
                p[low] = max(grid[low][0], min(grid[low][1], p[high] - gap))
            if p[high] <= p[low]:
                raise ValueError("No feasible quantized pair: " + low + " < " + high)

    repair_order()
    for k in keys:
        p[k] = min(grid[k][1], max(grid[k][0], round(p[k], decimals[k])))
    # Restore strict ordering within bounds after precision rounding.
    repair_order()
    p = {k: round(p[k], decimals[k]) for k in keys}
    for low, high, _ in spec.strict_order:
        if not p[high] > p[low]:
            raise ValueError("No feasible quantized pair after rounding: " + low + " < " + high)
    for k in keys:
        if not grid[k][0] <= p[k] <= grid[k][1]:
            raise ValueError("Post-normalization bound violation: " + k)
    return p

def is_finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def candidate_score(ok, metrics):
    value = metrics.get("NSE")
    return float(value) if ok and is_finite(value) else float("-inf")

def require_effective_values(params, keys):
    spec = model_spec.active()
    bounds = model_spec.effective_bounds()
    if not set(keys) <= set(params):
        raise ValueError("Missing effective parameters")
    for k in keys:
        value = params[k]
        if not is_finite(value):
            raise ValueError("Effective parameter must be a finite number: " + k)
        lo, hi = bounds[k]
        if not lo <= value <= hi or round(value, spec.decimals[k]) != value:
            raise ValueError("Execution requires effective quantized values: " + k)

def require_strict_order(params):
    for low, high, _ in model_spec.active().strict_order:
        if low in params and high in params and params[high] <= params[low]:
            raise ValueError("Model writer requires " + low + " < " + high)

def require_effective_soil(params):
    """The land-surface parameters of one station, as the model writer receives them."""
    require_effective_values(params, model_spec.active().land_keys)
    require_strict_order(params)

def require_effective_params(params):
    spec = model_spec.active()
    if set(params) != set(spec.keys):
        raise ValueError("Execution requires exactly the effective parameters of " + spec.name)
    require_effective_values(params, spec.keys)
    require_strict_order(params)

def require_execution_inputs(params, routing_params=None, upstream_routing_info=None, upstream_soil_info=None):
    # This gate does not silently repair values: saved effective parameters must
    # already be exactly what the model will receive, including routing-only runs.
    routing_keys = model_spec.active().routing_keys
    require_effective_params(params)
    if routing_params is not None:
        if set(routing_params) != set(routing_keys):
            raise ValueError("Exactly the effective routing parameters are required")
        require_effective_values(routing_params, routing_keys)
        if any(routing_params[k] != params[k] for k in routing_keys):
            raise ValueError("Routing override differs from recorded effective parameters")
    for info in upstream_soil_info or []:
        require_effective_soil(info.params)
    for info in upstream_routing_info or []:
        # Lohmann records carry two named fields; other models carry a parameter dictionary.
        values = (info.params if hasattr(info, "params")
                  else {"velocity": info.velocity, "diffusivity": info.diffusivity})
        require_effective_values(values, routing_keys)

def _period_has_dates(config):
    return any(isinstance(config.get(key), dict) and ("start_date" in config[key] or "end_date" in config[key])
               for key in ("simulation_period", "warmup_period", "evaluation_period"))


def _dated_span(config, key):
    period = config.get(key)
    if not isinstance(period, dict):
        raise ValueError("Explicit " + key + " is required")
    a, b = period.get("start_year"), period.get("end_year")
    if type(a) is not int or type(b) is not int:
        raise ValueError("Invalid " + key)
    try:
        start = dt.date.fromisoformat(period["start_date"]) if "start_date" in period else dt.date(a, 1, 1)
        end = dt.date.fromisoformat(period["end_date"]) if "end_date" in period else dt.date(b, 12, 31)
    except (TypeError, ValueError):
        raise ValueError("Invalid date in " + key) from None
    if (start.year, end.year) != (a, b) or start > end:
        raise ValueError("Invalid " + key + ": start_year and end_year must be the years of its dates")
    return start, end


def _validate_dated_periods(config):
    """Periods of which at least one states start_date or end_date (ISO days).

    The years stay mandatory and are the years of the dates. The evaluation lies inside
    the simulation; it may end before it, for a model whose last simulated day is not a
    complete day of output. The warm-up is the span before the evaluation: warmup_period
    gives its years, or is {} when the evaluation starts with the simulation (a model
    started from a restart state).
    """
    sim_start, sim_end = _dated_span(config, "simulation_period")
    eval_start, eval_end = _dated_span(config, "evaluation_period")
    if not (sim_start <= eval_start and eval_end <= sim_end):
        raise ValueError("Evaluation must lie inside the simulation")
    warm = config.get("warmup_period")
    if not isinstance(warm, dict):
        raise ValueError("Explicit warmup_period is required")
    if eval_start == sim_start:
        if warm:
            raise ValueError("warmup_period must be {} when the evaluation starts with the simulation")
    elif _dated_span(config, "warmup_period") != (
            sim_start if "start_date" in warm else dt.date(sim_start.year, 1, 1),
            eval_start - dt.timedelta(days=1) if "end_date" in warm
            else dt.date((eval_start - dt.timedelta(days=1)).year, 12, 31)):
        raise ValueError("Warmup must be the span from the simulation start to the day before the evaluation")
    return eval_start.year, eval_end.year


def period_dates(config):
    """(simulation start, simulation end, evaluation start, evaluation end) as dates.

    A period runs from 1 January of start_year to 31 December of end_year unless it
    states start_date or end_date. Dates are for models run on other windows, such as
    a water year or a start from a restart state; the VIC + Lohmann implementation
    works in whole years and refuses them (runtime_context).
    """
    validate_periods(config)
    if not _period_has_dates(config):
        sim, evaluation = config["simulation_period"], config["evaluation_period"]
        return (dt.date(sim["start_year"], 1, 1), dt.date(sim["end_year"], 12, 31),
                dt.date(evaluation["start_year"], 1, 1), dt.date(evaluation["end_year"], 12, 31))
    return (*_dated_span(config, "simulation_period"), *_dated_span(config, "evaluation_period"))


def validate_periods(config):
    if _period_has_dates(config):
        return _validate_dated_periods(config)
    periods = {}
    for key in ("simulation_period", "warmup_period", "evaluation_period"):
        if key not in config:
            raise ValueError("Explicit " + key + " is required")
        p = config[key]
        a, b = p.get("start_year"), p.get("end_year")
        if type(a) is not int or type(b) is not int or a > b:
            raise ValueError("Invalid " + key)
        periods[key] = (a, b)
    sim, warm, evaluation = (periods[k] for k in ("simulation_period", "warmup_period", "evaluation_period"))
    if not (sim[0] == warm[0] <= warm[1] < evaluation[0] <= evaluation[1] == sim[1] and warm[1] + 1 == evaluation[0]):
        raise ValueError("Warmup followed by evaluation must exactly cover simulation")
    return evaluation

def runtime_context(config):
    """Validate periods, topology, bounds and the depth constraint; return the checked facts."""
    validate_periods(config)
    edges = {w["subbasin_id"]: w.get("neighbors_downstream", []) for w in config["workers"]}
    ids = set(edges)
    if len(ids) != len(config["workers"]) or any(x not in ids for v in edges.values() for x in v):
        raise ValueError("Invalid configured basin identifiers/topology")
    spec = model_spec.active()
    if model_spec.of(config).name != spec.name:
        raise ValueError("Configuration selects " + model_spec.of(config).name + " but " + spec.name + " is active")
    if spec.vic_lohmann and _period_has_dates(config):
        raise ValueError("VIC + Lohmann runs whole calendar years; give its periods as years only")
    bounds = config.get("param_ranges", {})
    if {k: tuple(float(x) for x in v) for k, v in bounds.items()} != {
            k: tuple(float(x) for x in v) for k, v in model_spec.effective_bounds().items()}:
        raise ValueError("Runtime profile must match the effective bounds of " + spec.name)
    depth_limits = {}
    for low, high, _ in spec.strict_order:
        step = 10 ** -spec.decimals[low]
        depth_limits = {
            "minimum_representable_strict_gap": step,
            "maximum_feasible_" + low: round(min(bounds[low][1], bounds[high][1] - step), spec.decimals[low]),
            "minimum_feasible_" + high: round(max(bounds[high][0], bounds[low][0] + step), spec.decimals[high]),
        }
    return {"downstream_edges": edges, "effective_parameter_bounds": bounds,
            "parameter_decimal_places": dict(spec.decimals),
            "depth_constraint": "; ".join(f"{high} > {low} after quantization" for low, high, _ in spec.strict_order),
            "joint_depth_feasibility": depth_limits,
            "simulation_period": config["simulation_period"], "warmup_period": config["warmup_period"],
            "evaluation_period": config["evaluation_period"], "phase_config": config.get("phase_config", {})}


def score_period(obs, sim, start, end):
    # Use the same objective and coverage definitions as the conventional optimizers.
    from . import vic_runner
    if start > end:
        raise ValueError("Invalid evaluation interval")
    expected = {start + dt.timedelta(days=i) for i in range((end-start).days+1)}
    if not expected <= sim.keys():
        raise ValueError("Incomplete simulated date coverage")
    if any(not is_finite(sim[d]) for d in expected):
        raise ValueError("Nonfinite simulated discharge")
    selected = {d: float(obs[d]) for d in expected & obs.keys() if is_finite(obs[d]) and obs[d] >= 0}
    if len(selected) < 10:
        raise ValueError("Insufficient valid observations")
    simulated = {d: float(sim[d]) for d in selected}
    values = vic_runner.compute_metrics(selected, simulated)
    metrics = dict(zip(("NSE", "RMSE", "PBIAS", "KGE", "peak_ratio", "lowflow_ratio"), values))
    if not all(is_finite(metrics[k]) for k in ("NSE", "RMSE", "PBIAS")):
        raise ValueError("Invalid primary evaluation metric")
    status = "complete_daily_observations"
    if len(selected) == len(expected):
        metrics.update(vic_runner.compute_signatures(selected, simulated))
    else:
        status = "temporal_signatures_omitted_for_observation_gaps"
    metrics["evaluation_start"] = start.isoformat()
    metrics["evaluation_end"] = end.isoformat()
    metrics["n_scored_days"] = len(selected)
    metrics["diagnostic_status"] = status
    return metrics

def basin_scores(worker_results, workers):
    """(mean station NSE, outlet NSE) of one complete joint state; NaN when any station is missing or failed.

    The mean of station NSE is the only basin-wide number in the system: the Leader
    sees it, phase patience uses it and the representative round maximizes it.
    """
    nan2 = (float("nan"),) * 2
    expected = {w["subbasin_id"] for w in workers}
    if not expected or len(worker_results) != len(expected):
        return nan2
    ids = [r.get("subbasin_id") for r in worker_results]
    if len(set(ids)) != len(ids) or set(ids) != expected:
        return nan2
    if any(r.get("ok") is not True or not is_finite(r.get("metrics", {}).get("NSE")) for r in worker_results):
        return nan2
    outlet_ids = {w["subbasin_id"] for w in workers if w.get("is_outlet")}
    nses = [r["metrics"]["NSE"] for r in worker_results]
    outlet = [r["metrics"]["NSE"] for r in worker_results if r["subbasin_id"] in outlet_ids]
    return sum(nses) / len(nses), (sum(outlet) / len(outlet) if outlet else float("nan"))
