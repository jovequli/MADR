"""Stand-in for scripts/models/wrfhydro_runner in tests of scripts/models/wrfhydro_command.py.

Same interface (WorkerSpec, run_once_batched). The daily discharge of a station falls with the
distance of its own parameters from a fixed point; every call is recorded in
<base_output_dir>/stub_wrfhydro_calls.jsonl. Like the runner, it returns no value for the last
day of the simulation period (that local day is incomplete when the model stops).
"""
import datetime as dt
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

# Parameter -> (value the stand-in responds best to, width of its range).
TARGETS = {"bexp": (1.4, 1.5), "smcmax": (1.05, 0.4), "dksat": (3.0, 9.8), "slope": (0.3, 1.0),
           "lksatfac": (1000.0, 9990.0), "retdeprtfac": (5.0, 19999.9), "MannN": (1.5, 9.9),
           "Zmax": (80.0, 240.0), "Expon": (3.0, 7.0), "Coeff": (0.01, 0.0999)}


@dataclass
class WorkerSpec:
    subbasin_id: str
    hru_fids: List[int]
    obs_file: str
    start_date: str = ""
    end_date: str = ""
    gauge_id: str = ""
    feature_id: int = 0
    extra_feature_ids: List[int] = field(default_factory=list)
    cell_ids: List[int] = field(default_factory=list)
    fine_cell_ids: List[int] = field(default_factory=list)
    bucket_ids: List[int] = field(default_factory=list)


def observed(day):
    return 100 + 60 * math.sin(day.timetuple().tm_yday / 58.0)


def run_once_batched(base_cfg, run_id, per_worker_params, worker_specs, apply_order, phase_tag, log_path,
                     output_csv_paths=None, change_types=None, cleanup=True):
    start, end = dt.date.fromisoformat(base_cfg.start_date), dt.date.fromisoformat(base_cfg.end_date)
    days = [start + dt.timedelta(days=i) for i in range((end - start).days)]
    simulated = {}
    for spec in worker_specs:
        own = per_worker_params[spec.subbasin_id]
        miss = sum(abs(own[key] - target) / span for key, (target, span) in TARGETS.items()) / len(TARGETS)
        simulated[spec.subbasin_id] = {d.isoformat(): observed(d) * (1 + 1.5 * miss) + 40 * miss for d in days}
    with (Path(base_cfg.base_output_dir) / "stub_wrfhydro_calls.jsonl").open("a") as stream:
        stream.write(json.dumps({
            "evaluated": base_cfg.basin_name, "run_id": run_id, "tag": phase_tag, "apply_order": apply_order,
            "params": per_worker_params, "dates": [base_cfg.start_date, base_cfg.end_date],
            "restarts": [base_cfg.restart_lsm, base_cfg.restart_hydro], "nproc": base_cfg.nproc,
            "change_types": base_cfg.change_types,
            "units": {s.subbasin_id: [s.feature_id, s.hru_fids, s.cell_ids, s.fine_cell_ids, s.bucket_ids]
                      for s in worker_specs}}) + "\n")
    Path(log_path).write_text("stand-in WRF-Hydro run\n")
    return True, {}, simulated, {}
