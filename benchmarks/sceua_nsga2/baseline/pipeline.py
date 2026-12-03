"""Sequential station DAG and independent-seed pipeline for one algorithm."""
from __future__ import annotations

import hashlib
import json
import platform
import sys
from pathlib import Path

from . import common_protocol as cp
from .execution import (EvaluationService, context_for, digest, discard_fixed_flux,
                        export_selected_fields,
                        prepare_fixed_flux, save_new_json, validate_fixed_flux)
from .optimizers import optimize

ORDER = ("XX", "JJJ", "ZK", "WJB", "BB")


def runtime_environment():
    import numpy
    import pymoo
    return {"python": sys.version, "platform": platform.platform(),
            "numpy": numpy.__version__, "pymoo": pymoo.__version__}


def require_real_runtime(staged):
    env = runtime_environment()
    if platform.system() != "Linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        raise ValueError("Archived executables require a Linux x86_64 host")
    if staged.get("mock") or not staged.get("preflight", {}).get("linux_static_host_checks_passed"):
        raise ValueError("Prepare this work directory on Linux without --allow-non-linux first")
    if sys.version_info[:2] < (3, 12) or env["numpy"] != "2.3.5" or env["pymoo"] != "0.6.1.6":
        raise ValueError("Use Python >=3.12 (tested 3.12) and the locked numpy/pymoo requirements")
    return env


def derived_seed(master, algorithm, station, phase):
    data = f"{master}|{algorithm}|{station}|{phase}".encode()
    return int.from_bytes(hashlib.sha256(data).digest()[:4], "big")


def source_fingerprint(bundle):
    files = {}
    for pattern in ("*.py", "baseline/**/*.py"):
        for path in Path(bundle).glob(pattern):
            files[str(path.relative_to(bundle))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest(files)


def validate_config(config):
    if config["max_algorithms_parallel"] != 2:
        raise ValueError("This launcher runs exactly two algorithm jobs")
    if config["simulation_period"] != [1980, 1990] or config["evaluation_period"] != [1981, 1990]:
        raise ValueError("This frozen package requires simulation 1980–1990 / evaluation 1981–1990")
    if config["station_order"] != list(ORDER):
        raise ValueError("Unexpected station order")
    if config["cache_enabled"] or config["automatic_retries"] != 0:
        raise ValueError("This version uses no cache and no automatic retries")
    if not 1 <= config["workers_per_algorithm"] <= 7:
        raise ValueError("At most seven model processes per algorithm")
    if not config["seeds"] or len(config["seeds"]) != len(set(config["seeds"])):
        raise ValueError("Independent seeds must be nonempty and distinct")
    if config["vic_budget_per_station"] < 91 or config["routing_budget_per_station"] < 15:
        raise ValueError("Budgets must accommodate the frozen initial SCE populations")
    if config["nsga_objectives"] != ["1-NSE", "abs(PBIAS)"]:
        raise ValueError("Unexpected NSGA objective set")
    if config["nsga_representative"] != "highest_NSE_in_final_Pareto_front":
        raise ValueError("Unexpected NSGA representative rule")
    if config["initial_population_nsga_vic"] != "one_default_plus_90_random":
        raise ValueError("Unexpected NSGA VIC initialization")
    if config["initial_population_nsga_routing"] != "15_library_random":
        raise ValueError("Unexpected NSGA routing initialization")


def _selected(result):
    selected = result.get("selected_record")
    if not selected or not selected.get("ok"):
        raise RuntimeError("Optimizer returned no valid selected candidate")
    cp.require_effective(selected["effective_params"])
    return selected


def run_algorithm(staged, config, algorithm, output_root, *, mock=False):
    validate_config(config)
    if algorithm not in ("sceua", "nsga2"):
        raise ValueError("Unknown algorithm")
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=False)
    save_new_json(root / "run_manifest.json", {"algorithm": algorithm, "config": config,
                  "staged_manifest_sha256": digest(staged), "protocol": cp.protocol_description(),
                  "source_fingerprint": source_fingerprint(Path(__file__).resolve().parents[1]),
                  "runtime_environment": runtime_environment(), "mock": mock,
                  "input_policy": "shared archived files are read-only; every output is isolated"})
    completed = []
    for seed in config["seeds"]:
        repeat_root = root / f"seed_{seed}"
        repeat_root.mkdir()
        vic_best, routing_best = {}, {}
        for phase in ("vic", "routing"):
            for station in ORDER:
                ancestors = cp.upstream_closure(station)
                budget = config["vic_budget_per_station" if phase == "vic" else "routing_budget_per_station"]
                fixed = None
                flux = None
                if phase == "vic":
                    upstream = {s: vic_best[s]["effective_params"] for s in ancestors}
                else:
                    fixed = vic_best[station]["effective_params"]
                    vic_upstream = {s: vic_best[s]["effective_params"] for s in ancestors}
                    flux = prepare_fixed_flux(staged, config, algorithm, seed, station, fixed,
                                              vic_upstream, repeat_root / "fixed_flux" / station, mock)
                    validate_fixed_flux(flux, staged, algorithm, seed, station, fixed, vic_upstream)
                    upstream = {s: routing_best[s]["effective_params"] for s in ancestors}
                phase_dir = repeat_root / phase / station
                context = context_for(staged, config, algorithm, seed, station, phase, phase_dir,
                                      upstream, fixed, flux, mock)
                names = cp.SOIL_KEYS if phase == "vic" else cp.KEYS[6:]
                bounds = {key: cp.EFFECTIVE_BOUNDS[key] for key in names}
                initial = {key: cp.INITIAL[key] for key in names}
                print(f"START {algorithm} seed={seed} {phase}/{station} budget={budget}", flush=True)
                with EvaluationService(context, config["workers_per_algorithm"], budget) as service:
                    result = optimize(algorithm, phase, bounds, initial,
                                      derived_seed(seed, algorithm, station, phase), budget,
                                      service.evaluate_many, workers=config["workers_per_algorithm"])
                    selected = _selected(result)
                    if result.get("actual_evaluations", service.count) != service.count:
                        raise ValueError("Optimizer/evaluator accounting mismatch")
                export_selected_fields(context, selected, phase_dir / "selected")
                save_new_json(phase_dir / "optimizer_summary.json", result)
                if phase == "vic":
                    vic_best[station] = selected
                else:
                    routing_best[station] = selected
                    discard_fixed_flux(flux)
                print(f"DONE {algorithm} seed={seed} {phase}/{station} "
                      f"NSE={selected['metrics']['NSE']:.6f} attempts={service.count}", flush=True)
        summary = {"algorithm": algorithm, "seed": seed, "mock": mock,
                   "vic_selected": vic_best, "final_routing_selected": routing_best,
                   "protocol_sha256": cp.protocol_hash()}
        save_new_json(repeat_root / "summary.json", summary)
        completed.append({"seed": seed, "summary": str(repeat_root / "summary.json")})
    save_new_json(root / "completed.json", {"algorithm": algorithm, "repeats": completed, "mock": mock})
    return completed


def run_smoke(staged, config, output_root, *, mock=False):
    """Default candidates at all five stations, including routing-only flux reuse."""
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=False)
    initial = cp.normalize(cp.INITIAL)
    summaries = []
    for station in ORDER:
        upstream = {s: initial for s in cp.upstream_closure(station)}
        flux = None
        for phase in ("vic", "routing"):
            if phase == "routing":
                flux = prepare_fixed_flux(staged, config, "smoke", 0, station, initial, upstream,
                                          root / "fixed_flux" / station, mock)
                validate_fixed_flux(flux, staged, "smoke", 0, station, initial, upstream)
            context = context_for(staged, config, "smoke", 0, station, phase,
                                  root / phase / station, upstream,
                                  initial if phase == "routing" else None, flux, mock)
            keys = cp.SOIL_KEYS if phase == "vic" else cp.KEYS[6:]
            with EvaluationService(context, 1, 1) as service:
                record = service.evaluate_many([[initial[key] for key in keys]])[0]
            if not record["ok"]:
                raise RuntimeError(f"Smoke failed at {phase}/{station}: {record.get('failure')}")
            if phase == "routing":
                discard_fixed_flux(flux)
            summaries.append({"station": station, "phase": phase, "record": record})
            print(f"SMOKE PASS {phase}/{station}", flush=True)
    receipt = {"ok": True, "mock": mock, "staged_manifest_sha256": digest(staged),
               "source_fingerprint": source_fingerprint(Path(__file__).resolve().parents[1]),
               "protocol_sha256": cp.protocol_hash(), "results": summaries,
               "runtime_environment": runtime_environment(),
               "real_model_calls": {"vic": 0 if mock else 10, "routing": 0 if mock else 10}}
    save_new_json(root / "smoke_receipt.json", receipt)
    return receipt
