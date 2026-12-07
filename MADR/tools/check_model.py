#!/usr/bin/env python3
"""Run the hydrological model of a team configuration once, without any LLM call.

    python -B tools/check_model.py --team-config TEAM.json [--station ID] [--workdir DIR]

One real evaluation of one station (default: the outlet) with the configured starting
parameters at every station. It checks what a calibration needs before it is started: the
model file and the configuration agree, the input files exist, the model runs, its output
covers the evaluation period and the observations can be read. It prints the metrics the
agents would see for that evaluation and the time the model run took.

For models other than VIC + Lohmann (wflow_sbm, SWAT+, VIC + CaMa-Flood, and models run
through a command such as WRF-Hydro). Nothing is written next to the configuration; the run directory is
--workdir (default: a new temporary directory, kept and named in the output).
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--team-config", required=True)
    parser.add_argument("--station", help="station to evaluate (default: outlet_subbasin_id)")
    parser.add_argument("--workdir", help="directory for the model run (default: a new temporary directory)")
    args = parser.parse_args()
    from scripts import model_spec
    from scripts.execution_protocol import normalize, period_dates, runtime_context
    from scripts.model_executors import build_executor

    cfg = json.loads(Path(args.team_config).expanduser().read_text(encoding="utf-8"))
    spec = model_spec.activate(cfg)
    if spec.vic_lohmann:
        parser.exit(2, "VIC + Lohmann is prepared and checked by tools/run_madr.py\n")
    runtime_context(cfg)
    station = args.station or cfg.get("outlet_subbasin_id")
    stations = [worker["subbasin_id"] for worker in cfg["workers"]]
    if station not in stations:
        parser.exit(2, f"Unknown station {station!r}; configured: {', '.join(stations)}\n")
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="madr_check_"))
    workdir.mkdir(parents=True, exist_ok=True)
    sim_first, sim_last, eval_first, eval_last = period_dates(cfg)
    print(f"model: {spec.name} ({spec.title}), {len(spec.keys)} parameters; stations: {', '.join(stations)}")
    print(f"simulation {sim_first} to {sim_last}; evaluation {eval_first} to {eval_last}; "
          f"evaluated station: {station}; run directory: {workdir}", flush=True)
    executor = build_executor(cfg, cfg["workers"], str(workdir), "real")   # refuses missing input files
    center = normalize(cfg["initial_param_center"], cfg["param_ranges"])
    log = workdir / "check_model.log"
    started = time.time()
    try:
        ok, metrics = executor.evaluate(station, 0, 0, dict(center), {}, "check", str(log), lambda *a, **k: None)
    except Exception as error:   # an adapter may report a failed step by raising
        ok, metrics = False, {"error": type(error).__name__ + ": " + str(error)}
    elapsed = time.time() - started
    print(f"model run: {'ok' if ok else 'FAILED'} in {elapsed:.0f} s; log: {log}")
    if not ok:
        print(json.dumps(metrics, indent=2, default=str))
        if log.is_file():
            print(log.read_text(encoding="utf-8", errors="replace")[-4000:])
        return 1
    shown = ("NSE", "KGE", "PBIAS", "RMSE", "peak_ratio", "lowflow_ratio", "peak_timing_bias_days",
             "peak_magnitude_bias_pct", "recession_k_ratio", "baseflow_index_bias_pct", "n_scored_days",
             "n_observation_gaps", "evaluation_start", "evaluation_end", "diagnostic_status")
    print(json.dumps({key: metrics[key] for key in shown if key in metrics}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
