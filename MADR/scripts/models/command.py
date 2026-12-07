"""Run any hydrological model through an external command.

This executor needs no code in this package for a new model. The team configuration
names a command; for every evaluation the loop writes a request file, runs the
command and reads the simulated discharge it wrote.

Team configuration
    "run_command":     command line; these names in braces are replaced:
                       {request}  path of the request file (JSON, see below)
                       {output}   path where the command must write the discharge
                       {station}  the evaluated station
                       {workdir}  an empty directory for this evaluation (also the working directory)
    "run_timeout_sec": optional, default 3600
    per worker: "obs_file" (observed discharge) and optionally its own "run_command"

Request file
    {"station": "b", "upstream_stations": ["a"],
     "parameters": {"b": {...candidate...}, "a": {...accepted...}},
     "default_parameters": {...starting values, for stations not listed...},
     "simulation_period": {...}, "evaluation_period": {...}, "run_id": 301, "tag": "round_3_c1"}

Discharge files (the command's output and obs_file)
    Text, one day per line: an ISO date and a discharge value separated by a comma,
    semicolon, tab or spaces. Lines that do not start with a date are ignored.
    The output must cover every day of the evaluation period.

Periods are whole calendar years unless the configuration states start_date or
end_date (execution_protocol.period_dates); the request carries the period
objects of the configuration unchanged.

A station's discharge may depend on its own parameters and on those of the listed
upstream stations, never on the others; the acceptance test relies on that.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from ..execution_protocol import normalize, period_dates
from ..model_executors import StationExecutor
from .scoring import score_daily

_LINE = re.compile(r"\s*(\d{4}-\d{2}-\d{2})[T ,;\t]+\s*([-+0-9.eE]+|nan|NaN)\s*$")


def read_series(path):
    """ISO date -> value from a simple text table; unparseable lines and non-numbers are skipped."""
    series = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        match = _LINE.match(line.split("#", 1)[0])
        if not match:
            continue
        try:
            value = float(match.group(2))
        except ValueError:
            continue
        if value == value:  # not NaN
            series[dt.date.fromisoformat(match.group(1))] = value
    return series


class CommandStationExecutor(StationExecutor):
    def configure(self, config, worker_cfgs, output_root):
        self.simulation = config["simulation_period"]
        self.evaluation = config["evaluation_period"]
        _, _, self.eval_first, self.eval_last = period_dates(config)
        self.timeout = float(config.get("run_timeout_sec", 3600))
        self.default_center = normalize(config["initial_param_center"], config["param_ranges"])
        self.scratch = Path(output_root) / "model_scratch"
        for worker in worker_cfgs:
            command = worker.get("run_command", config.get("run_command", ""))
            self.register_basin(worker["subbasin_id"], {"obs_file": worker.get("obs_file", ""), "command": command})

    def validate_station(self, subbasin_id):
        command = self._stations[subbasin_id]["command"]
        if not isinstance(command, str) or "{request}" not in command or "{output}" not in command:
            return ["run_command must be a command line containing {request} and {output}"]
        return []

    def input_files(self, subbasin_id):
        return {"obs_file": self._stations[subbasin_id]["obs_file"]}

    def evaluate(self, subbasin_id, run_id, candidate_id, params, upstream, tag, log_path, event,
                 discharge_file=None):
        station = self._stations[subbasin_id]
        workdir = self.scratch / f"{subbasin_id}_{run_id}_{candidate_id}_{tag}".replace("/", "_")
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True)
        request = workdir / "request.json"
        output = discharge_file or workdir / "discharge.csv"
        request.write_text(json.dumps({
            "station": subbasin_id, "upstream_stations": sorted(upstream),
            "parameters": {subbasin_id: params, **upstream}, "default_parameters": self.default_center,
            "simulation_period": self.simulation, "evaluation_period": self.evaluation,
            "run_id": run_id, "tag": tag}, indent=2))
        values = {"request": str(request), "output": str(output), "station": subbasin_id, "workdir": str(workdir)}
        command = [part.format(**values) for part in shlex.split(station["command"])]
        event("vic_launched", model="command")  # counted as one model launch by the audit
        try:
            with open(log_path, "a", encoding="utf-8") as log:
                log.write("command: " + " ".join(shlex.quote(part) for part in command) + "\n")
                log.flush()
                done = subprocess.run(command, cwd=workdir, stdout=log, stderr=subprocess.STDOUT,
                                      timeout=self.timeout, stdin=subprocess.DEVNULL)
            if done.returncode != 0:
                return False, {"native_error": f"run_command exited with status {done.returncode}; see {log_path}"}
            if not Path(output).is_file():
                return False, {"native_error": "run_command wrote no discharge file at {output}"}
            metrics = score_daily(read_series(station["obs_file"]), read_series(output),
                                  self.eval_first, self.eval_last)
            return True, metrics
        except subprocess.TimeoutExpired:
            return False, {"native_error": f"run_command exceeded {self.timeout:g} s"}
        finally:
            if discharge_file is not None:
                # The discharge is kept with the evaluation record, whose execution_record.json lists the parameters.
                shutil.rmtree(workdir, ignore_errors=True)
