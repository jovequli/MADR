"""Evaluate two stations at the same time through one executor (real mode, command executor).

usage: parallel_stations_check.py <team config> <output root>

Stations of one topological level are evaluated in parallel threads. The wrapper named in
the team configuration is slow for station "up" and fast for "down", so "down" starts and
finishes while "up" is still running. Prints, per station, the evaluation record's saved
discharge and its hash; the test compares them with what each station's own run produces.
"""
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "MADR"))

from scripts import model_spec  # noqa: E402
from scripts.execution_protocol import normalize  # noqa: E402
from scripts.model_executors import build_executor  # noqa: E402

config = json.loads(Path(sys.argv[1]).read_text())
out = Path(sys.argv[2])
model_spec.activate(config)
executor = build_executor(config, config["workers"], out, "real")
executor.configure_runtime_audit(out)
center = normalize(config["initial_param_center"], config["param_ranges"])
results = {}


def evaluate(station):
    results[station] = executor.run(station, 101, 1, dict(center), phase_tag="round_1_c1",
                                    upstream_routing_info=[], upstream_soil_info=[])


threads = [threading.Thread(target=evaluate, args=(station,)) for station in ("up", "down")]
threads[0].start()
time.sleep(0.3)  # "up" is inside its model run when "down" starts
threads[1].start()
for thread in threads:
    thread.join()

index = json.loads((out / "native_audit" / "candidate_index.json").read_text())
report = {}
for key, attempt in index.items():
    station = json.loads(key)[0]
    record = json.loads((out / "native_audit" / "candidates" / attempt / "execution_record.json").read_text())
    report[station] = {"ok": results[station][0], "NSE": results[station][1].get("NSE"), "attempt": attempt,
                       "artifacts": record.get("artifacts", [])}
print(json.dumps(report))
