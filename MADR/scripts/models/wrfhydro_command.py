#!/usr/bin/env python3
"""Run WRF-Hydro for one evaluation of the calibration loop.

WRF-Hydro is driven through the general "executor": "command" route (command.py), so the
loop has no WRF-Hydro code. The team configuration names this script:

    "model_combination": "wrf_hydro",
    "run_command": "python -B /path/to/MADR/scripts/models/wrfhydro_command.py --case /path/to/case.json --request {request} --output {output} --workdir {workdir}",
    "run_timeout_sec": 18000

The request file (command.py) gives the evaluated station, its candidate, the accepted
parameters of the stations above it and the starting values for all other stations. This
script writes every station's parameters into a private copy of the mutable domain files,
runs the model once and writes the evaluated station's daily discharge to {output}.

case.json holds everything about the WRF-Hydro set-up:

    calib_template_dir   read-only directory with DOMAIN/, namelist.hrldas, hydro.namelist,
                         the *.TBL files, wrfhydro.exe and the two restart files
    forcing_dir          directory with the forcing files
    restart_lsm          name of the land-surface restart file in calib_template_dir
    restart_hydro        name of the hydro restart file in calib_template_dir
    stations             {station: {"feature_id": channel feature at the gauge,
                                    "reach_ids": [...], "cell_ids": [...], "fine_cell_ids": [...],
                                    "bucket_ids": [...], "downstream": [stations below it],
                                    "extra_feature_ids": [...] (optional)}}
                         reach_ids, cell_ids (land grid), fine_cell_ids (routing grid) and
                         bucket_ids list everything that drains to the gauge; a station inside
                         another keeps its units and the outer station loses them
    scratch_dir          optional; where run directories are made (default: next to {workdir})
    mpirun_exe, nproc    optional; default "mpirun" and 1
    param_clamps         optional; {parameter: [low, high]} applied after a multiplier

How a parameter is written (CHANGE_TYPES): bexp, smcmax, dksat and MannN multiply the model's
own maps or reach values; slope, lksatfac, retdeprtfac, Zmax, Expon and Coeff replace them.
The simulation runs from 00:00 UTC of the start date of simulation_period in the request to
00:00 UTC of the day after its end date. Hourly channel output is averaged over days of UTC-5
(fixed in wrfhydro_runner.py), and only days with all 24 hours are kept. The last day of the
simulation period is therefore never complete: end the evaluation period one day before the
simulation period (configs/wrf_hydro_example.json). The output holds the complete days; every
day of the evaluation period must be among them.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

CHANGE_TYPES = {"bexp": "mult", "smcmax": "mult", "dksat": "mult", "MannN": "mult", "refkdt": "absval",
                "slope": "absval", "lksatfac": "absval", "retdeprtfac": "absval", "Zmax": "absval",
                "Expon": "absval", "Coeff": "absval"}
_CASE_KEYS = ("calib_template_dir", "forcing_dir", "restart_lsm", "restart_hydro", "stations")
_STATION_LISTS = ("reach_ids", "cell_ids", "fine_cell_ids", "bucket_ids")


def outer_first(downstream):
    """Stations ordered from the outlet upward: the order in which the runner removes inner units."""
    order, remaining = [], set(downstream)
    while remaining:
        ready = sorted(s for s in remaining if not (set(downstream[s]) & remaining))
        if not ready:
            raise ValueError("Cyclic basin topology in case file")
        order += ready
        remaining -= set(ready)
    return order


def period(request, key="simulation_period"):
    span = request[key]
    start = dt.date.fromisoformat(span["start_date"]) if span.get("start_date") else dt.date(span["start_year"], 1, 1)
    end = dt.date.fromisoformat(span["end_date"]) if span.get("end_date") else dt.date(span["end_year"], 12, 31)
    return start, end


def check_case(case):
    missing = [key for key in _CASE_KEYS if not case.get(key)]
    if missing:
        raise ValueError("case file lacks " + ", ".join(missing))
    for sid, station in case["stations"].items():
        if not station.get("feature_id"):
            raise ValueError(f"case file: station {sid} needs feature_id")
        empty = [key for key in _STATION_LISTS if not station.get(key)]
        if empty:
            raise ValueError(f"case file: station {sid} has no " + ", ".join(empty))
        if set(station.get("downstream", [])) - set(case["stations"]):
            raise ValueError(f"case file: station {sid} names an unknown downstream station")


def station_parameters(case, request):
    """Parameters of every station of the case for this run."""
    station = request["station"]
    if station not in case["stations"] or set(request["parameters"]) - set(case["stations"]):
        raise ValueError("The request names a station that the case file does not define")
    values = {sid: dict(request["default_parameters"]) for sid in case["stations"]}
    for sid, given in request["parameters"].items():
        values[sid] = dict(given)
    unknown = sorted({key for given in values.values() for key in given} - set(CHANGE_TYPES))
    if unknown:
        raise ValueError("No rule for writing parameter(s): " + ", ".join(unknown))
    return values


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", required=True)
    parser.add_argument("--request", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--workdir", default=".")
    parser.add_argument("--runner", default="scripts.models.wrfhydro_runner",
                        help="module with run_once_batched and WorkerSpec (tests pass a stand-in)")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    runner = importlib.import_module(args.runner)

    case = json.loads(Path(args.case).expanduser().read_text(encoding="utf-8"))
    request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    check_case(case)
    values = station_parameters(case, request)
    station = request["station"]
    start, end = period(request)
    workdir = Path(args.workdir).resolve()
    # One directory per calibration run, so the copied template is reused by its later evaluations.
    scratch = Path(case.get("scratch_dir") or workdir.parent).expanduser().resolve() / (
        "wrfhydro_" + hashlib.sha1(str(workdir.parent).encode()).hexdigest()[:12])
    scratch.mkdir(parents=True, exist_ok=True)

    specs = [runner.WorkerSpec(
        subbasin_id=sid, hru_fids=[int(x) for x in row["reach_ids"]], obs_file="",
        start_date=start.isoformat(), end_date=end.isoformat(), gauge_id=str(sid),
        feature_id=int(row["feature_id"]), extra_feature_ids=[int(x) for x in row.get("extra_feature_ids", [])],
        cell_ids=[int(x) for x in row["cell_ids"]], fine_cell_ids=[int(x) for x in row["fine_cell_ids"]],
        bucket_ids=[int(x) for x in row["bucket_ids"]]) for sid, row in case["stations"].items()]
    base = SimpleNamespace(
        basin_name=station, base_output_dir=str(scratch),
        calib_template_dir=str(Path(case["calib_template_dir"]).expanduser()),
        forcing_dir=str(Path(case["forcing_dir"]).expanduser()),
        start_date=start.isoformat(), end_date=end.isoformat(),
        restart_lsm=case["restart_lsm"], restart_hydro=case["restart_hydro"],
        mpirun_exe=str(case.get("mpirun_exe", "mpirun")), nproc=int(case.get("nproc", 1)),
        change_types=dict(CHANGE_TYPES), param_clamps=dict(case.get("param_clamps") or {}))
    order = outer_first({sid: list(row.get("downstream", [])) for sid, row in case["stations"].items()})
    log = workdir / "wrfhydro.log"
    ok, _metrics, simulated, _observed = runner.run_once_batched(
        base_cfg=base, run_id=int(request["run_id"]), per_worker_params=values, worker_specs=specs,
        apply_order=order, phase_tag=str(request["tag"]), log_path=str(log), cleanup=True)
    if log.is_file():
        print(log.read_text(encoding="utf-8", errors="replace")[-6000:])
    if not ok:
        print("WRF-Hydro run failed; see the log above", file=sys.stderr)
        return 1
    series = simulated.get(station, {})
    first, last = period(request, "evaluation_period")
    scored = [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]
    missing = [day.isoformat() for day in scored if day.isoformat() not in series]
    if missing:
        print(f"Simulated discharge of {station} lacks {len(missing)} day(s) of the evaluation period, "
              f"first {missing[0]}, last {missing[-1]}", file=sys.stderr)
        return 1
    Path(args.output).write_text("date,discharge_m3s\n" + "".join(
        f"{day},{series[day]:.6f}\n" for day in sorted(series)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
