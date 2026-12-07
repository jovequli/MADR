"""Executors for the models other than VIC + Lohmann.

The graph drives every model through the interface of vic_executor.VICExecutor:
one evaluation of one station under the accepted parameters of the stations
above it. StationExecutor supplies that interface (locks, the evaluation audit
and its counters, simulate mode); a model adds how one evaluation is run.

Evaluation semantics for models that simulate the whole basin in one run
(wflow_sbm, SWAT+): a station's discharge depends only on its own cells and the
cells of the stations above it. An evaluation therefore runs the model with the
candidate at this station, the accepted parameters at every upstream station
and the configured default elsewhere, and reads this station's gauge. That is
one model run per evaluation; the acceptance rules stay those of VIC + Lohmann.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import model_spec
from .execution_protocol import require_execution_inputs
from .native_audit import NativeAudit, json_safe
from .upstream_info import station_of

_NAN = float("nan")


def nan_metrics() -> Dict[str, float]:
    return dict.fromkeys(("NSE", "KGE", "RMSE", "PBIAS", "peak_ratio", "lowflow_ratio"), _NAN)


def _unit(key: str) -> float:
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:12], 16) / float(16 ** 12 - 1)


def synthetic_metrics(subbasin_id, run_id, candidate_id, params) -> Dict[str, float]:
    """Deterministic stand-in for a model run, for offline tests of the calibration loop.

    NSE falls with the distance from a fixed point inside each parameter's range
    that differs by station. The numbers describe no basin.
    """
    bounds = model_spec.effective_bounds()
    seed = f"{subbasin_id}-{run_id}-{candidate_id}-{json.dumps(params, sort_keys=True)}"
    distance = 0.0
    for key, (low, high) in bounds.items():
        target = low + (high - low) * (0.25 + 0.5 * _unit(f"{subbasin_id}-target-{key}"))
        distance += ((params[key] - target) / (high - low)) ** 2
    distance = math.sqrt(distance / len(bounds))
    nse = max(-0.2, min(0.95, 0.9 - 1.6 * distance + (_unit(seed + "-nse") - 0.5) * 0.04))
    return {"NSE": round(nse, 4),
            "KGE": round(max(-0.3, min(0.95, nse - 0.08 + 0.13 * _unit(seed + "-kge"))), 4),
            "RMSE": round(900 - 260 * nse + (_unit(seed + "-rmse") - 0.5) * 24, 2),
            "PBIAS": round((_unit(seed + "-pbias") - 0.5) * 28, 2),
            "peak_ratio": round(0.85 + 0.3 * _unit(seed + "-peak"), 3),
            "lowflow_ratio": round(0.7 + 0.8 * _unit(seed + "-lowf"), 3)}


class StationExecutor:
    """One evaluation per station; no file caches. Subclasses implement evaluate() and input_files()."""

    def __init__(self, mode: str = "simulate"):
        if mode not in ("simulate", "real"):
            raise ValueError(f"Invalid mode: {mode}. Must be 'simulate' or 'real'.")
        self.mode = mode
        self.reference_phase = model_spec.active().first_phase
        self._vic_configs: Dict[str, Any] = {}  # read by the graph for VIC routing artifacts; none here
        self._stations: Dict[str, Dict[str, Any]] = {}
        self._audit = None
        self._fixed_land: Dict[str, str] = {}
        self._locks: Dict[str, threading.RLock] = {}
        self._configuration_lock = threading.RLock()

    # ---- configuration -------------------------------------------------------------
    def register_basin(self, subbasin_id: str, station: Dict[str, Any]) -> None:
        self._stations[subbasin_id] = dict(station)

    def validate_all(self) -> Dict[str, List[str]]:
        issues = {}
        for sid in self._stations:
            missing = [f"{label}: {path}" for label, path in self.input_files(sid).items()
                       if not Path(path).exists()]
            missing += self.validate_station(sid)
            if missing:
                issues[sid] = missing
        return issues

    def validate_station(self, subbasin_id: str) -> List[str]:
        return []

    def input_files(self, subbasin_id: str) -> Dict[str, str]:
        """Files whose contents identify this station's physical inputs."""
        return {}

    def configure_runtime_audit(self, output_root, enabled=True, retain_candidates=True, **options):
        with self._configuration_lock:
            root = Path(output_root).resolve()
            if self._audit is not None:
                if self._audit.root.parent != root:
                    raise ValueError("Executor audit root cannot change during a run")
                return self.get_accounting()
            self._audit = NativeAudit(root, enabled=enabled, retain_candidates=retain_candidates)
            self.output_root = root
        return self.get_accounting()

    def get_accounting(self):
        counts = dict.fromkeys(NativeAudit.COUNTERS, 0)
        if self._audit is not None:
            with self._audit.lock:
                counts = dict(self._audit.counts)
        return {**counts, "actual_routing_launches": counts["routing_launches"],
                "cache_preparation": counts["cache_preparation_attempts"], "mode": self.mode}

    def _lock(self, sid):
        with self._configuration_lock:
            return self._locks.setdefault(sid, threading.RLock())

    def _require_audit(self):
        if self._audit is None:
            self._audit = NativeAudit(Path.cwd(), enabled=False)
        return self._audit

    # ---- center references and fixed land-surface output -----------------------------
    def lookup_center_reference(self, subbasin_id, params, upstream_soil_info=None, upstream_routing_info=None):
        """No authenticated reuse of earlier evaluations for these models: always evaluate."""
        return None

    @staticmethod
    def _land_key(params, upstream_soil_info):
        spec = model_spec.active()
        value = {"land": {k: params[k] for k in spec.land_keys}, "upstream": json_safe(upstream_soil_info or [])}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def prepare_routing_cache(self, subbasin_id, params, upstream_soil_info=None, upstream_routing_info=None):
        """Entering the routing-only phase: the land-surface parameters are fixed from here on."""
        audit = self._require_audit()
        attempt = audit.start("cache_preparation", subbasin_id=subbasin_id, parameters_submitted=params,
                              mode=self.mode, upstream_soil=json_safe(upstream_soil_info or []))
        try:
            with self._lock(subbasin_id):
                require_execution_inputs(params, upstream_routing_info=upstream_routing_info,
                                         upstream_soil_info=upstream_soil_info)
                key = self._land_key(params, upstream_soil_info)
                status = {"status": "prepared_simulated" if self.mode == "simulate" else "prepared",
                          "subbasin_id": subbasin_id, "key": key, "native_calls": 0}
                if self.mode == "real":
                    status.update(self.prepare_fixed_land(subbasin_id, params, upstream_soil_info,
                                                          audit.callback(attempt)))
                self._fixed_land[subbasin_id] = key
            audit.finish(attempt, True, cache_status=status, effective_parameters=params)
            return status
        except Exception as error:
            self._fixed_land.pop(subbasin_id, None)
            audit.finish(attempt, False, error={"type": type(error).__name__, "message": str(error)})
            raise

    def prepare_fixed_land(self, subbasin_id, params, upstream_soil_info, event) -> Dict[str, Any]:
        return {}

    def clear_routing_cache(self, remove_flux=True):
        stations = sorted(self._fixed_land)
        self._fixed_land.clear()
        return {"status": "cleared", "basins": stations}

    # ---- evaluation ----------------------------------------------------------------
    def run(self, subbasin_id: str, run_id: int, candidate_id: int, params: Dict[str, float],
            phase_tag: str = "", log_path: str = "", upstream_routing_info: Optional[List[Any]] = None,
            upstream_soil_info: Optional[List[Any]] = None) -> Tuple[bool, Dict[str, float]]:
        audit = self._require_audit()
        attempt = audit.start("candidate", subbasin_id=subbasin_id, run_id=run_id, candidate_id=candidate_id,
                              phase_tag=phase_tag, mode=self.mode, parameters_submitted=params,
                              upstream_soil=json_safe(upstream_soil_info or []),
                              upstream_routing=json_safe(upstream_routing_info or []))
        valid = False
        cache_status = {"status": "inactive"}
        artifacts = []
        try:
            with self._lock(subbasin_id):
                require_execution_inputs(params, upstream_routing_info=upstream_routing_info,
                                         upstream_soil_info=upstream_soil_info)
                valid = True
                if subbasin_id in self._fixed_land:
                    if self._fixed_land[subbasin_id] != self._land_key(params, upstream_soil_info):
                        raise ValueError("Land-surface parameters changed in a routing-only evaluation")
                    cache_status = {"status": "simulated_cache_hit" if self.mode == "simulate" else "fixed_land"}
                    audit.event(attempt, "simulated_cache_hit" if self.mode == "simulate" else "cache_hit")
                if self.mode == "simulate":
                    ok, metrics = True, synthetic_metrics(subbasin_id, run_id, candidate_id, params)
                else:
                    upstream = self._upstream_parameters(upstream_soil_info, upstream_routing_info)
                    tag = phase_tag or f"round_{run_id}_c{candidate_id}"
                    log = log_path or str(audit.root / "logs" / (attempt["attempt_id"] + ".log"))
                    Path(log).parent.mkdir(parents=True, exist_ok=True)
                    # Stations of one topological level are evaluated in parallel threads, so the
                    # path belongs to this call and is never stored on the executor.
                    saved = None
                    if audit.enabled and audit.retain_candidates:
                        saved = audit.root / "candidates" / attempt["attempt_id"] / "discharge.csv"
                        saved.parent.mkdir(parents=True, exist_ok=True)
                    ok, metrics = self.evaluate(subbasin_id, run_id, candidate_id, dict(params), upstream,
                                                tag, log, audit.callback(attempt), discharge_file=saved)
                    if not ok:
                        metrics = {**nan_metrics(), **(metrics or {})}
                    if ok and saved is not None and saved.is_file():
                        # The simulated discharge behind these metrics, kept with the evaluation record.
                        from .native_audit import sha256_file
                        artifacts = [{"kind": "discharge", "saved": str(saved.relative_to(audit.root)),
                                      "sha256": sha256_file(saved), "bytes": saved.stat().st_size}]
                audit.finish(attempt, ok, metrics=metrics,
                             error=None if ok else {"type": "EvaluationFailure", "metrics": metrics},
                             effective_parameters=params, cache_status=cache_status,
                             **({"artifacts": artifacts} if artifacts else {}))
                return ok, metrics
        except Exception as error:
            metrics = {**nan_metrics(), "native_error" if valid else "parameter_error":
                       type(error).__name__ + ": " + str(error)}
            if not attempt.get("finished"):
                audit.finish(attempt, False, metrics=metrics,
                             error={"type": type(error).__name__, "message": str(error)},
                             effective_parameters=params if valid else None, cache_status=cache_status)
            return False, metrics

    def reuse_candidate(self, subbasin_id, run_id, candidate_id, params, phase_tag, source, metrics,
                        upstream_routing_info=None, upstream_soil_info=None):
        """Fill a candidate slot with the result of an identical evaluation of this round.

        The graph calls this instead of run() when a station's candidates of one round carry
        the same parameters: same station, same parameters, same upstream state, so the model
        would return the same discharge. See NativeAudit.reuse."""
        audit = self._require_audit()
        with self._lock(subbasin_id):
            require_execution_inputs(params, upstream_routing_info=upstream_routing_info,
                                     upstream_soil_info=upstream_soil_info)
            audit.reuse(source, metrics, params, subbasin_id=subbasin_id, run_id=run_id,
                        candidate_id=candidate_id, phase_tag=phase_tag, mode=self.mode,
                        parameters_submitted=params,
                        upstream_soil=json_safe(upstream_soil_info or []),
                        upstream_routing=json_safe(upstream_routing_info or []))

    @staticmethod
    def _upstream_parameters(upstream_soil_info, upstream_routing_info) -> Dict[str, Dict[str, float]]:
        """Accepted parameters of every station above the evaluated one, by station."""
        upstream: Dict[str, Dict[str, float]] = {}
        for record in list(upstream_soil_info or []) + list(upstream_routing_info or []):
            upstream.setdefault(station_of(record), {}).update(record.params)
        return upstream

    def evaluate(self, subbasin_id, run_id, candidate_id, params, upstream, tag, log_path, event,
                 discharge_file=None):
        """Run the real model once; return (ok, metrics). `upstream` maps station -> accepted parameters.

        `discharge_file`, when given, is where this evaluation's simulated discharge is kept with
        its execution record. Stations are evaluated in parallel: keep per-evaluation state in
        local variables, not on the executor."""
        raise NotImplementedError(type(self).__name__ + " has no real-mode evaluation")


def build_executor(config, worker_cfgs, output_root, mode):
    """Executor of the active model with every configured station registered."""
    name = model_spec.active().executor
    if name == "wflow":
        from .models.wflow import WflowStationExecutor as executor_class
    elif name == "swat":
        from .models.swat import SwatStationExecutor as executor_class
    elif name == "vic_cama_flood":
        from .models.vic_cama_flood import VicCamaStationExecutor as executor_class
    elif name == "command":
        from .models.command import CommandStationExecutor as executor_class
    else:
        raise ValueError("No station executor for " + name)
    executor = executor_class(mode=mode)
    executor.configure(config, worker_cfgs, output_root)
    if mode == "real":
        issues = executor.validate_all()
        if issues:
            raise RuntimeError("Model input validation failed: " + "; ".join(
                f"{sid}: {', '.join(missing)}" for sid, missing in sorted(issues.items())))
    return executor
