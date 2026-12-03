#!/usr/bin/env python3
"""Exactly one SCE-UA plus one NSGA-II job, each capped at seven model workers."""
import os
for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"
import argparse
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from baseline.execution import save_new_json
from baseline.pipeline import validate_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--config", default=str(Path(__file__).with_name("run_config.json")))
    parser.add_argument("--smoke-receipt")
    parser.add_argument("--output-name", default="experiments_01")
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    work = Path(args.work_root).resolve()
    staged = json.loads((work / "staged_manifest.json").read_text())
    if Path(staged["work_root"]).resolve() != work:
        parser.error("Work-root differs from the prepared manifest")
    root = (work / args.output_name).resolve()
    if work not in root.parents:
        parser.error("Output must be new and inside work-root")
    config = json.loads(Path(args.config).read_text())
    validate_config(config)
    if not args.mock and not args.smoke_receipt:
        parser.error("Pass the successful real-model smoke receipt")
    root.mkdir(parents=True, exist_ok=False)
    save_new_json(root / "launch.json", {"config": config, "algorithms_parallel": 2,
                  "max_total_model_processes": 2 * config["workers_per_algorithm"], "mock": args.mock})
    processes, streams = {}, []
    try:
        for algorithm in ("sceua", "nsga2"):
            command = [sys.executable, "-B", str(Path(__file__).with_name("run_one.py")),
                       "--work-root", str(work), "--config", str(Path(args.config).resolve()),
                       "--algorithm", algorithm, "--output", str(root / algorithm)]
            if args.mock:
                command.append("--mock")
            else:
                command += ["--smoke-receipt", str(Path(args.smoke_receipt).resolve())]
            stream = (root / (algorithm + ".log")).open("xb")
            streams.append(stream)
            processes[algorithm] = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT)
            print(f"Started {algorithm}, PID={processes[algorithm].pid}, log={stream.name}", flush=True)
        while any(p.poll() is None for p in processes.values()):
            time.sleep(2)
    except BaseException:
        for process in processes.values():
            if process.poll() is None:
                # SIGINT lets each algorithm close its pool and terminate active models.
                process.send_signal(signal.SIGINT)
        for process in processes.values():
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.terminate()
        raise
    finally:
        for stream in streams:
            stream.close()
    status = {name: process.returncode for name, process in processes.items()}
    save_new_json(root / "exit_status.json", status)
    print(json.dumps(status), flush=True)
    return 0 if all(code == 0 for code in status.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
