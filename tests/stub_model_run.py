"""Run the graph in real mode with a stand-in for the wflow_sbm runner.

usage: stub_model_run.py <team config> <output root>

The stand-in honours the runner's interface (scripts/models/wflow_runner.run_once_batched)
and returns daily discharge that depends on a station's own parameters and on the
parameters of the stations above it. Everything else is the normal real-mode path:
evaluation audit, upstream identities, center references, acceptance, budget audit and
the export of the representative result.
"""
import csv
import datetime as dt
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "MADR"))
# Parameter -> (value the stand-in responds best to, width of its range).
TARGETS = {"KsatHorFrac": (300.0, 999.0), "KsatVer": (2.0, 9.75), "f": (1.2, 1.5), "SoilThickness": (1.3, 1.5),
           "N": (1.2, 1.5), "N_River": (0.9, 1.5), "TT": (0.5, 5.0), "Cfmax": (3.0, 4.5)}


@dataclass
class WorkerSpec:
    subbasin_id: str
    hru_fids: List[int]
    obs_file: str
    start_date: str = ""
    end_date: str = ""
    gauge_id: int = 0


def run_once_batched(base_cfg, run_id, per_worker_params, worker_specs, apply_order, phase_tag, log_path,
                     output_csv_paths=None, change_types=None, cleanup=True):
    upstream_of = json.loads(Path(base_cfg.wflow_model_dir, "upstream.json").read_text())
    start, end = dt.date.fromisoformat(base_cfg.start_date), dt.date.fromisoformat(base_cfg.end_date)
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    simulated, observed, metrics = {}, {}, {}
    for spec in worker_specs:
        sid = spec.subbasin_id
        # Distance of the station's own and its upstream stations' parameters from a fixed point.
        involved = [sid] + upstream_of[sid]
        miss = sum(abs(per_worker_params[s][key] - target) / span for s in involved
                   for key, (target, span) in TARGETS.items()) / (len(involved) * len(TARGETS))
        obs = {d.isoformat(): 100 + 60 * math.sin(d.timetuple().tm_yday / 58.0) for d in days}
        sim = {day: value * (1 + 1.5 * miss) + 40 * miss for day, value in obs.items()}
        simulated[sid], observed[sid], metrics[sid] = sim, obs, {}
        if output_csv_paths and output_csv_paths.get(sid):
            with open(output_csv_paths[sid], "w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["date", "Q_sim_m3s", "Q_obs_m3s"])
                writer.writerows((day, round(sim[day], 4), round(obs[day], 4)) for day in sorted(sim))
    with Path(base_cfg.wflow_model_dir, "stub_calls.jsonl").open("a") as stream:
        stream.write(json.dumps({"evaluated": base_cfg.basin_name, "run_id": run_id, "tag": phase_tag,
                                 "apply_order": apply_order, "params": per_worker_params,
                                 "dates": [base_cfg.start_date, base_cfg.end_date, base_cfg.eval_start_date,
                                           base_cfg.eval_end_date],
                                 "change_types": base_cfg.change_types,
                                 "param_clamps": getattr(base_cfg, "param_clamps", None)}) + "\n")
    return True, metrics, simulated, observed


def main():
    from scripts.models import wflow
    wflow.WflowStationExecutor.runner = sys.modules[__name__]
    sys.argv = ["run_langgraph", "--team-config", sys.argv[1], "--output-root", sys.argv[2], "--log-level", "WARNING"]
    from scripts.run_langgraph import main as run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
