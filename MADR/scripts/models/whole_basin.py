"""Station evaluations for models that simulate the whole basin in one run (wflow_sbm, SWAT+).

The model applies each station's parameters to that station's own spatial units
(grid cells or HRUs; an inner station keeps its units, an outer station loses
the units of every station inside it). A station's discharge depends only on
its own units and those of the stations above it, so one evaluation is one
model run with the candidate here, the accepted parameters upstream and the
configured starting values everywhere else.

That holds only for parameters written per spatial unit. A parameter the model
keeps once for the whole basin (SWAT+ surlag) would be taken from one station
and change the discharge of all others, so it must not be calibrated per
station. "fixed_parameters": {"name": value} in the team configuration writes
such a parameter with one constant value in every run.

Periods are whole calendar years unless the configuration states start_date or
end_date (execution_protocol.period_dates).
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

from .. import model_spec
from ..execution_protocol import normalize, period_dates
from ..model_executors import StationExecutor
from .scoring import score_daily

MONTHLY_STATUS = "monthly_observations_daily_signatures_omitted"


class WholeBasinExecutor(StationExecutor):
    runner = None            # module with run_once_batched and WorkerSpec
    unit_field = ""          # worker field listing the station's spatial units
    change_types: Dict[str, str] = {}  # every parameter the adapter can write -> how it is written
    launch_event = "vic_launched"  # counted as one native model launch by the audit

    def configure(self, config, worker_cfgs, output_root):
        self.config = config
        self.sim_first, self.sim_last, self.eval_first, self.eval_last = period_dates(config)
        calibrated = set(model_spec.active().keys)
        unknown = sorted(calibrated - set(self.change_types))
        if unknown:
            raise ValueError(type(self).__name__ + " cannot write parameter(s): " + ", ".join(unknown))
        self.fixed = dict(config.get("fixed_parameters") or {})
        wrong = sorted(k for k, v in self.fixed.items()
                       if k in calibrated or k not in self.change_types
                       or isinstance(v, bool) or not isinstance(v, (int, float)))
        if wrong:
            raise ValueError("fixed_parameters must be numbers for parameters the adapter can write and the "
                             "model file does not calibrate: " + ", ".join(wrong))
        # Starting values for stations that do not influence the evaluated gauge.
        self.default_center = normalize(config["initial_param_center"], config["param_ranges"])
        downstream = {w["subbasin_id"]: list(w.get("neighbors_downstream", [])) for w in worker_cfgs}
        order, remaining = [], set(downstream)
        while remaining:  # downstream stations first: the runner's "outer first" order
            ready = sorted(s for s in remaining if not (set(downstream[s]) & remaining))
            if not ready:
                raise ValueError("Cyclic basin topology")
            order += ready
            remaining -= set(ready)
        self.apply_order = order
        self.scratch = str(Path(output_root) / "model_scratch")
        for worker in worker_cfgs:
            self.register_basin(worker["subbasin_id"], {**self.station_fields(config, worker),
                                                        "obs_file": worker.get("obs_file", "")})

    def station_fields(self, config, worker) -> Dict[str, Any]:
        raise NotImplementedError

    def base_config(self, station) -> SimpleNamespace:
        raise NotImplementedError

    def validate_station(self, subbasin_id: str) -> List[str]:
        return [] if self._stations[subbasin_id].get("units") else [self.unit_field + ": empty"]

    def worker_specs(self):
        return [self.runner.WorkerSpec(
            subbasin_id=sid, hru_fids=list(station["units"]), obs_file=station["obs_file"],
            start_date=self.sim_first.isoformat(), end_date=self.sim_last.isoformat(),
            **self.spec_extras(station)) for sid, station in self._stations.items()]

    def spec_extras(self, station) -> Dict[str, Any]:
        return {}

    def evaluate(self, subbasin_id, run_id, candidate_id, params, upstream, tag, log_path, event,
                 discharge_file=None):
        per_station = {sid: dict(self.default_center) for sid in self._stations}
        for station, values in upstream.items():
            per_station[station].update(values)
        per_station[subbasin_id] = params
        if self.fixed:
            per_station = {sid: {**values, **self.fixed} for sid, values in per_station.items()}
        base = self.base_config(self._stations[subbasin_id])
        base.basin_name = subbasin_id
        base.base_output_dir = self.scratch
        base.start_date = self.sim_first.isoformat()
        base.end_date = self.sim_last.isoformat()
        base.eval_start_date = self.eval_first.isoformat()
        base.eval_end_date = self.eval_last.isoformat()
        event(self.launch_event, model=type(self).__name__)
        ok, metrics, simulated, observed = self.runner.run_once_batched(
            base_cfg=base, run_id=run_id, per_worker_params=per_station, worker_specs=self.worker_specs(),
            apply_order=self.apply_order, phase_tag=tag, log_path=log_path, cleanup=True,
            output_csv_paths={subbasin_id: str(discharge_file)} if discharge_file is not None else None)
        if not ok:
            return False, {}
        return True, self.score(simulated.get(subbasin_id, {}), observed.get(subbasin_id, {}),
                                metrics.get(subbasin_id, {}))

    def score(self, simulated, observed, runner_metrics):
        """Daily observations: the shared scoring (scoring.score_daily). Monthly: the runner's monthly statistics."""
        if observed and all(str(day).endswith("-01") for day in observed):
            keep = ("NSE", "KGE", "RMSE", "PBIAS", "peak_ratio", "lowflow_ratio")
            metrics = {key: runner_metrics[key] for key in keep if key in runner_metrics}
            metrics.update(evaluation_start=self.eval_first.isoformat(), evaluation_end=self.eval_last.isoformat(),
                           n_scored_days=None, diagnostic_status=MONTHLY_STATUS)
            return metrics
        parse = dt.date.fromisoformat
        return score_daily({parse(day): value for day, value in observed.items()},
                           {parse(day): value for day, value in simulated.items()},
                           self.eval_first, self.eval_last)
