#!/usr/bin/env python3
"""Parameter validation for the active model: phase locks, range clamping and precision."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import model_spec

class CalibrationPhase(str):
    """A phase name of the active model, e.g. VIC_ONLY or WFLOW_SBM.

    Phases and the parameters each one opens are defined in the model file
    (scripts/model_spec.py); a name the active model does not define is rejected.
    """
    __slots__ = ()

    def __new__(cls, name):
        name = str(getattr(name, "value", name))
        if name not in model_spec.active().phases:
            raise ValueError(f"{name!r} is not a phase of {model_spec.active().name}: "
                             + ", ".join(model_spec.active().phases))
        return super().__new__(cls, name)

    @property
    def value(self):
        return str(self)


def param_keys() -> List[str]:
    """Every calibrated parameter of the active model."""
    return list(model_spec.active().keys)


def default_ranges() -> Dict[str, Tuple[float, float]]:
    """Executable bounds of the active run."""
    return model_spec.effective_bounds()


def get_tunable_keys(phase: CalibrationPhase) -> List[str]:
    """Return parameter keys that are tunable in the given phase."""
    return list(model_spec.active().active_keys(phase))


def get_locked_keys(phase: CalibrationPhase) -> List[str]:
    """Return parameter keys that are LOCKED in the given phase."""
    return list(model_spec.active().locked_keys(phase))


def enforce_phase_locks(
    candidates: List[Dict[str, float]],
    phase: CalibrationPhase,
    frozen_center: Dict[str, float],
) -> List[Dict[str, float]]:
    """Enforce phase-based parameter locking on candidate sets.

    For locked params, overwrite candidate values with the frozen center value.
    This is the hard safety net — even if the LLM ignores prompt instructions.
    """
    locked = get_locked_keys(phase)
    if not locked:
        return candidates
    result = []
    for cand in candidates:
        c = dict(cand)
        for k in locked:
            if k in frozen_center:
                c[k] = frozen_center[k]
        result.append(c)
    return result


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------

def clamp(v, lo, hi):
    from .execution_protocol import _finite
    return max(_finite(lo), min(_finite(hi), _finite(v)))


def normalize_params(params, ranges=None):
    from .execution_protocol import normalize
    effective = model_spec.effective_bounds()
    bounds = ranges or effective
    # Fill missing values with range midpoints; reject nonfinite values.
    complete = {k: params.get(k, sum(bounds.get(k, effective[k])) / 2) for k in model_spec.active().keys}
    return normalize(complete, bounds)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

class ValidationResult:
    """Result of validating LLM output."""

    def __init__(self):
        self.is_valid = True
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.auto_fixed: List[str] = []

    def add_error(self, msg: str):
        self.is_valid = False
        self.errors.append(msg)

    def add_warning(self, msg: str):
        self.warnings.append(msg)


def validate_leader_output(data: Dict[str, Any]) -> ValidationResult:
    """Validate leader LLM output against expected schema."""
    result = ValidationResult()

    if not isinstance(data, dict):
        result.add_error("Leader output is not a dict")
        return result

    # round_id is context-known; only warn if missing
    if "round_id" not in data:
        result.add_warning("Missing optional field: round_id")

    # These are the truly required fields
    for field in ["overall_assessment", "stop_or_continue", "worker_guidance"]:
        if field not in data:
            result.add_error(f"Missing required field: {field}")

    if data.get("stop_or_continue") not in ("continue", "stop"):
        result.add_warning(f"Invalid stop_or_continue value: {data.get('stop_or_continue')}")

    guidance = data.get("worker_guidance", [])
    if not isinstance(guidance, list):
        result.add_error("worker_guidance must be an array")
    else:
        for i, g in enumerate(guidance):
            # subbasin_id is helpful but not strictly required; we can match by other fields
            id_keys = ("subbasin_id", "basin_id", "basin", "worker_name", "name", "worker_id")
            if not any(k in g for k in id_keys):
                result.add_warning(f"worker_guidance[{i}] missing subbasin identifier")
            # param_adjustments may use alternative names or be free-text instructions
            adj_keys = ("param_adjustments", "adjustments", "parameter_adjustments",
                        "parameter_updates", "parameter_adjustment")
            adj_list = None
            for ak in adj_keys:
                if ak in g and isinstance(g[ak], list):
                    adj_list = g[ak]
                    break
            # Fallback: find any list field containing dicts with "direction" key
            if adj_list is None:
                for key, val in g.items():
                    if isinstance(val, list) and val and isinstance(val[0], dict) and "direction" in val[0]:
                        adj_list = val
                        break
            if adj_list is None:
                # Not an error — some LLMs use free-text instructions instead
                if "instructions" not in g and "focus" not in g:
                    result.add_warning(f"worker_guidance[{i}] missing param_adjustments")
            else:
                for adj in adj_list:
                    param_name = adj.get("param") or adj.get("parameter") or adj.get("parameter_name") or adj.get("param_name") or adj.get("name")
                    if param_name not in model_spec.active().keys:
                        result.add_warning(f"worker_guidance[{i}] unknown param: {param_name}")
                    if adj.get("direction") not in ("increase", "decrease", "hold"):
                        result.add_warning(f"worker_guidance[{i}] invalid direction: {adj.get('direction')}")

    return result
