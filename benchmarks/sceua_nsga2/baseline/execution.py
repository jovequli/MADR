"""Common isolated VIC/routing evaluator. Only new run directories are writable."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import math
import multiprocessing as mp
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from . import common_protocol as cp
from .historical_core import vic_runner as vr

_CONTEXT = None
_WORKER_ID = None
_ACTIVE_PROCESS = None


def clean_json(obj):
    if isinstance(obj, dict):
        return {str(k): clean_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean_json(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if hasattr(obj, "item"):
        return clean_json(obj.item())
    return obj


def json_bytes(obj):
    return (json.dumps(clean_json(obj), ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode()


def save_new_json(path, obj):
    with Path(path).open("xb") as stream:
        stream.write(json_bytes(obj))


LOG_TAIL_BYTES = 64 * 1024


def keep_log_tail(path, keep=LOG_TAIL_BYTES):
    """Model stdout is huge (VIC ~100 MB per run); a failure only needs its end."""
    path = Path(path)
    if not path.exists() or path.stat().st_size <= keep:
        return
    with path.open("rb") as stream:
        stream.seek(-keep, os.SEEK_END)
        tail = stream.read()
    path.write_bytes(b"[log truncated to last %d bytes]\n" % keep + tail)


def digest(obj):
    return hashlib.sha256(json_bytes(obj)).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def paths_for(staged):
    soils, directions = {}, {}
    for code, station in staged["stations"].items():
        soils[code] = station["soil_base"]
        direction = vr.find_direc_in_template(station["rout_template_dir"])
        if not direction:
            raise ValueError("Missing staged direction for " + code)
        directions[code] = direction
    return soils, directions


def context_for(staged, config, algorithm, seed, station, phase, phase_dir,
                upstream, fixed_vic=None, flux_source=None, mock=False):
    soils, directions = paths_for(staged)
    expected = cp.upstream_closure(station)
    if set(upstream) != expected:
        raise ValueError("Upstream state must cover the exact recursive upstream set")
    for params in upstream.values():
        cp.require_effective(params)
    if phase == "routing":
        if fixed_vic is None or not flux_source:
            raise ValueError("Routing requires this seed's VIC selection and prepared flux")
        cp.require_effective(fixed_vic)
    cp.owner_map(station, soils)
    context = {"staged": staged, "config": config, "algorithm": algorithm,
               "seed": int(seed), "station": station, "phase": phase,
               "phase_dir": str(Path(phase_dir).resolve()), "upstream": upstream,
               "fixed_vic": fixed_vic, "flux_source": flux_source,
               "soils": soils, "directions": directions, "mock": bool(mock),
               "protocol_sha256": cp.protocol_hash()}
    context["context_hash"] = digest(context)
    return context


def effective_parameters(context, vector):
    phase = context["phase"]
    keys = cp.SOIL_KEYS if phase == "vic" else cp.KEYS[6:]
    if len(vector) != len(keys):
        raise ValueError("Wrong candidate dimension")
    raw = {**(cp.INITIAL if phase == "vic" else context["fixed_vic"]),
           **dict(zip(keys, map(float, vector)))}
    effective = cp.normalize(raw)
    if phase == "routing":
        for key in cp.SOIL_KEYS:
            if effective[key] != context["fixed_vic"][key]:
                raise ValueError("Routing altered frozen VIC parameters")
    return effective


def _stop_worker(signum, frame):
    global _ACTIVE_PROCESS
    if _ACTIVE_PROCESS is not None and _ACTIVE_PROCESS.poll() is None:
        try:
            os.killpg(_ACTIVE_PROCESS.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    raise SystemExit(128 + signum)


def _worker_init(context, queue):
    global _CONTEXT, _WORKER_ID
    _CONTEXT, _WORKER_ID = context, queue.get()
    for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"
    signal.signal(signal.SIGTERM, _stop_worker)


def append_event(path, event):
    if path is None:
        return
    with Path(path).open("a") as stream:
        stream.write(json.dumps({"time_unix": time.time(), **event}, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def run_binary(command, cwd, log_path, timeout, *, event_path=None, kind=None, on_started=None):
    global _ACTIVE_PROCESS
    with Path(log_path).open("ab") as log:
        log.write(("COMMAND: " + repr(command) + "\n").encode())
        log.flush()
        append_event(event_path, {"event": "model_launch_requested", "kind": kind})
        try:
            _ACTIVE_PROCESS = subprocess.Popen(command, cwd=str(cwd), stdout=log,
                                                stderr=subprocess.STDOUT, start_new_session=True)
        except Exception as exc:
            append_event(event_path, {"event": "model_launch_failed", "kind": kind, "error": type(exc).__name__})
            raise
        try:
            append_event(event_path, {"event": "model_started", "kind": kind, "pid": _ACTIVE_PROCESS.pid})
            if on_started is not None:
                on_started()
            result = _ACTIVE_PROCESS.wait(timeout=timeout)
        except BaseException:
            if _ACTIVE_PROCESS.poll() is None:
                os.killpg(_ACTIVE_PROCESS.pid, signal.SIGKILL)
                _ACTIVE_PROCESS.wait()
            raise
        finally:
            try:
                append_event(event_path, {"event": "model_finished", "kind": kind,
                                         "returncode": _ACTIVE_PROCESS.returncode})
            finally:
                _ACTIVE_PROCESS = None
    if result != 0:
        raise RuntimeError("Model exited with status " + str(result))


def _write_inputs(context, effective, current):
    soil = current / "soil.txt"
    all_params = {**context["upstream"], context["station"]: effective}
    soil_record = cp.write_composite_soil(context["station"], context["soils"], all_params, soil)
    velocity, diffusivity = current / "velocity.txt", current / "diffusivity.txt"
    routing_record = cp.write_composite_routing(context["station"], context["directions"], all_params,
                                               velocity, diffusivity, soils=context["soils"])
    return soil, velocity, diffusivity, {"soil": soil_record, "routing": routing_record,
                                       "velocity_sha256": file_sha(velocity),
                                       "diffusivity_sha256": file_sha(diffusivity)}


def _simulate_mock(context, effective, current):
    """Test-only deterministic discharge; never accepted as a real smoke receipt."""
    obs = vr.read_obs(context["staged"]["stations"][context["station"]]["obs_file"],
                      dt.date(1980, 1, 1), dt.date(1990, 12, 31))
    offset = sum((effective[k] - cp.INITIAL[k]) ** 2 /
                 (cp.EFFECTIVE_BOUNDS[k][1] - cp.EFFECTIVE_BOUNDS[k][0]) ** 2 for k in cp.KEYS)
    out = current / "mock.day"
    start, end = dt.date(1980, 1, 1), dt.date(1990, 12, 31)
    with out.open("w") as stream:
        for i in range((end - start).days + 1):
            day = start + dt.timedelta(days=i)
            q = obs.get(day, 10 + i % 17)
            q = q if math.isfinite(q) and q >= 0 else 10 + i % 17
            stream.write(f"{day.year} {day.month} {day.day} {q * (1 + .1 * offset) + .05 * offset:.9f}\n")
    return out


def _evaluate_task(task):
    context, wid = _CONTEXT, _WORKER_ID
    eval_id, vector = task
    start = time.monotonic()
    phase_dir = Path(context["phase_dir"])
    worker_root = phase_dir / "scratch" / f"worker_{wid}"
    worker_root.mkdir(parents=True, exist_ok=True)
    current = worker_root / "current"
    if current.exists():
        shutil.rmtree(current)
    current.mkdir()
    log_path = phase_dir / "logs" / f"eval_{eval_id:06d}.log"
    event_path = phase_dir / "events" / f"eval_{eval_id:06d}.jsonl"
    append_event(event_path, {"event": "attempt_started", "evaluation_id": eval_id, "mock": context["mock"]})
    record = {"evaluation_id": eval_id, "raw_vector": list(map(float, vector)),
              "ok": False, "metrics": {}, "effective_params": None,
              "context_hash": context["context_hash"], "cache_hit": False,
              "call_counts": {"vic": 0, "routing": 0}, "artifacts": {},
              "mock": context["mock"]}
    try:
        effective = effective_parameters(context, vector)
        record["effective_params"] = effective
        soil, velocity, diffusivity, fields = _write_inputs(context, effective, current)
        record["executed_fields"] = fields
        cfg = context["config"]
        station = context["staged"]["stations"][context["station"]]
        if context["mock"]:
            day_file = _simulate_mock(context, effective, current)
            record["mock_call_counts"] = {"vic": int(context["phase"] == "vic"), "routing": 1}
        else:
            if context["phase"] == "vic":
                vic_result = current / "vic_result"
                vic_result.mkdir()
                global_path = current / "global_param.txt"
                vr.write_global_param(station["global_base"], str(global_path), str(soil), str(vic_result))
                run_binary([context["staged"]["models"]["vic_exe"], "-g", str(global_path)],
                           current, log_path, cfg["vic_timeout_seconds"], event_path=event_path, kind="vic",
                           on_started=lambda: record["call_counts"].__setitem__("vic", 1))
                flux = current / "vic_for_routing"
                vr.preprocess_vic_output(str(vic_result), str(flux))
            else:
                flux = Path(context["flux_source"])
                if not flux.is_dir():
                    raise FileNotFoundError("Fixed VIC flux is missing; no full-VIC fallback allowed")
            routing_result = current / "routing_result"
            rout_dir = Path(vr.prepare_routing_dir(
                str(current), str(flux), str(routing_result), 1980, 1990,
                station["rout_template_dir"], "huaihe_fluxes_",
                {"velocity": effective["velocity"], "diffusivity": effective["diffusivity"]}))
            # The historical helper sets template references. Replace its generated
            # grids with the already validated common composite fields in this scratch dir.
            direction = Path(vr.find_direc_in_template(str(rout_dir)))
            prefix = direction.name.removesuffix("_direc.txt")
            shutil.copyfile(velocity, rout_dir / (prefix + "_veloc.txt"))
            shutil.copyfile(diffusivity, rout_dir / (prefix + "_diff.txt"))
            if file_sha(rout_dir / (prefix + "_veloc.txt")) != fields["velocity_sha256"]:
                raise ValueError("Routing velocity copy mismatch")
            if file_sha(rout_dir / (prefix + "_diff.txt")) != fields["diffusivity_sha256"]:
                raise ValueError("Routing diffusivity copy mismatch")
            run_binary([context["staged"]["models"]["rout_exe"], "rout_global.txt"],
                       rout_dir, log_path, cfg["routing_timeout_seconds"], event_path=event_path, kind="routing",
                       on_started=lambda: record["call_counts"].__setitem__("routing", 1))
            day_name = vr.find_day_file(str(routing_result))
            if not day_name:
                raise FileNotFoundError("Routing produced no discharge file")
            day_file = Path(day_name)
        obs = vr.read_obs(station["obs_file"], dt.date(1981, 1, 1), dt.date(1990, 12, 31))
        sim = vr.read_sim_day(str(day_file), dt.date(1981, 1, 1), dt.date(1990, 12, 31))
        score = cp.score_period(obs, sim, dt.date(1981, 1, 1), dt.date(1990, 12, 31))
        archive = phase_dir / "discharge" / f"eval_{eval_id:06d}.day.gz"
        with day_file.open("rb") as src, archive.open("xb") as target:
            with gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as gz:
                shutil.copyfileobj(src, gz)
        record.update(ok=True, metrics=score.pop("metrics"), evaluation_window=score)
        record["artifacts"] = {"day_gz": str(archive), "day_gz_sha256": file_sha(archive)}
    except Exception as exc:
        record["failure"] = {"type": type(exc).__name__, "message": str(exc)}
        with log_path.open("a") as stream:
            stream.write("EVALUATION FAILED: " + repr(exc) + "\n")
    # Keep only inputs (ledger record), discharge archive and events. Full model logs and
    # scratch VIC/routing outputs are discarded on success; a failure keeps its log tail
    # and scratch for diagnosis until this worker's next attempt.
    if record["ok"]:
        log_path.unlink(missing_ok=True)
        shutil.rmtree(current, ignore_errors=True)
    else:
        keep_log_tail(log_path)
    record["elapsed_seconds"] = time.monotonic() - start
    append_event(event_path, {"event": "attempt_finished", "evaluation_id": eval_id, "ok": record["ok"]})
    return clean_json(record)


class EvaluationService:
    """One algorithm's pool; no nested pools or unbounded model fanout."""
    def __init__(self, context, workers, budget):
        if not 1 <= workers <= 7 or budget < 1:
            raise ValueError("Invalid workers or budget")
        self.context, self.workers, self.budget = context, workers, budget
        self.count = 0
        self.calls = {"vic": 0, "routing": 0}
        self.failures = 0
        self.recorded = 0
        self.root = Path(context["phase_dir"])
        self.root.mkdir(parents=True, exist_ok=False)
        for name in ("logs", "discharge", "scratch", "events"):
            (self.root / name).mkdir()
        save_new_json(self.root / "context.json", context)
        self.ledger = (self.root / "evaluations.jsonl").open("x")
        mpc = mp.get_context("spawn")
        self.queue = mpc.Queue()
        for i in range(workers):
            self.queue.put(i)
        self.pool = mpc.Pool(workers, initializer=_worker_init, initargs=(context, self.queue))

    def evaluate_many(self, vectors):
        vectors = list(vectors)
        if self.count + len(vectors) > self.budget:
            raise RuntimeError("Hard evaluation budget would be exceeded")
        tasks = []
        for vector in vectors:
            self.count += 1  # Failure still consumes the submitted attempt.
            tasks.append((self.count, vector))
        workers_at_start = list(self.pool._pool)
        future = self.pool.map_async(_evaluate_task, tasks)
        limit = ((len(tasks) + self.workers - 1) // self.workers) * (
            self.context["config"]["vic_timeout_seconds"] + self.context["config"]["routing_timeout_seconds"] + 120)
        deadline = time.monotonic() + limit
        while True:
            try:
                records = future.get(timeout=1)
                break
            except mp.TimeoutError:
                if any(worker.exitcode is not None for worker in workers_at_start):
                    raise RuntimeError("Model worker exited unexpectedly; incomplete batch retained in events")
                if time.monotonic() > deadline:
                    raise TimeoutError("Evaluation batch timeout; incomplete batch retained in events")
        for record in records:
            self.recorded += 1
            self.failures += not record["ok"]
            for key in self.calls:
                self.calls[key] += record["call_counts"][key]
            self.ledger.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        self.ledger.flush()
        return records

    def close(self, error=False):
        if error:
            self.pool.terminate()
        else:
            self.pool.close()
        self.pool.join()
        self.queue.close()
        self.ledger.close()
        for worker_dir in (self.root / "scratch").glob("*"):
            try:
                worker_dir.rmdir()  # only empty dirs; a failed attempt's scratch stays
            except OSError:
                pass
        try:
            (self.root / "scratch").rmdir()
        except OSError:
            pass
        events = []
        damaged_events = 0
        for path in (self.root / "events").glob("*.jsonl"):
            for line in path.read_text().splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    damaged_events += 1
        started = {kind: sum(e.get("event") == "model_started" and e.get("kind") == kind for e in events)
                   for kind in self.calls}
        requested = sum(e.get("event") == "model_launch_requested" for e in events)
        known_launch_outcomes = sum(e.get("event") in ("model_started", "model_launch_failed") for e in events)
        save_new_json(self.root / "accounting.json", {"attempts": self.count,
                      "hard_budget": self.budget, "failures": self.failures,
                      "cache_hits": 0, "automatic_retries": 0,
                      "records_returned": self.recorded, "unaccounted_attempts": self.count - self.recorded,
                      "model_launch_requests": requested, "unknown_launch_outcomes": requested - known_launch_outcomes,
                      "real_model_calls": started, "ledger_confirmed_model_calls": self.calls,
                      "call_count_complete": not error and self.recorded == self.count and damaged_events == 0
                                             and requested == known_launch_outcomes,
                      "damaged_event_lines": damaged_events, "mock": self.context["mock"]})

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        self.close(error=kind is not None)


def prepare_fixed_flux(staged, config, algorithm, seed, station, effective, upstream, destination, mock=False):
    """One explicitly accounted VIC-only call using this run's selected soil field."""
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=False)
    soils, _ = paths_for(staged)
    for p in [effective, *upstream.values()]:
        cp.require_effective(p)
    if set(upstream) != cp.upstream_closure(station):
        raise ValueError("Wrong fixed flux upstream state")
    field = cp.write_composite_soil(station, soils, {**upstream, station: effective}, root / "soil.txt")
    context = {"algorithm": algorithm, "seed": seed, "station": station,
               "effective_params": effective, "upstream": upstream,
               "protocol_sha256": cp.protocol_hash(), "staged_manifest_sha256": digest(staged),
               "soil_field": field, "mock": mock}
    save_new_json(root / "context.json", context)
    flux = root / "flux"
    started = time.monotonic()
    call_count = {"vic": 0}
    try:
        if mock:
            flux.mkdir()
        else:
            vic_result = root / "vic_result"
            vic_result.mkdir()
            vr.write_global_param(staged["stations"][station]["global_base"], str(root / "global.txt"),
                                  str(root / "soil.txt"), str(vic_result))
            run_binary([staged["models"]["vic_exe"], "-g", str(root / "global.txt")], root,
                       root / "vic.log", config["vic_timeout_seconds"], event_path=root / "model_events.jsonl", kind="vic",
                       on_started=lambda: call_count.__setitem__("vic", 1))
            vr.preprocess_vic_output(str(vic_result), str(flux))
            # Keep the processed flux required by routing; raw VIC output is reproducible.
            shutil.rmtree(vic_result)
            (root / "vic.log").unlink(missing_ok=True)
        expected_coords = cp.read_soil(soils[station])
        if not mock:
            expected_files = {f"huaihe_fluxes_{lat / 1000:.4f}_{lon / 1000:.4f}" for lat, lon in expected_coords}
            missing = expected_files - {p.name for p in flux.iterdir()}
            if missing:
                raise ValueError("Fixed flux missing files: " + str(sorted(missing)[:5]))
        manifest = {"context": context, "flux_dir": str(flux),
                    "files": {p.name: file_sha(p) for p in sorted(flux.iterdir()) if p.is_file()},
                    "vic_calls": call_count["vic"], "routing_calls": 0, "ok": True,
                    "budget_class": "fixed_flux_preparation_outside_candidate_budget",
                    "elapsed_seconds": time.monotonic() - started}
        save_new_json(root / "flux_manifest.json", manifest)
    except Exception as exc:
        keep_log_tail(root / "vic.log")
        save_new_json(root / "flux_failure.json", {"vic_calls": call_count["vic"], "ok": False, "error": repr(exc)})
        raise
    return str(flux)


def discard_fixed_flux(flux_dir):
    """Drop the bulky processed flux once its routing phase is done; the manifest stays."""
    shutil.rmtree(flux_dir, ignore_errors=True)


def validate_fixed_flux(flux_dir, staged, algorithm, seed, station, fixed_vic, upstream):
    manifest = json.loads((Path(flux_dir).parent / "flux_manifest.json").read_text())
    context = manifest["context"]
    expected = {"algorithm": algorithm, "seed": seed, "station": station,
                "effective_params": fixed_vic, "upstream": upstream,
                "protocol_sha256": cp.protocol_hash(), "staged_manifest_sha256": digest(staged)}
    if any(context.get(key) != value for key, value in expected.items()):
        raise ValueError("Fixed flux belongs to different algorithm/seed/parameters/protocol/input")
    for name, expected_sha in manifest["files"].items():
        if file_sha(Path(flux_dir) / name) != expected_sha:
            raise ValueError("Fixed flux content changed")
    return manifest


def export_selected_fields(context, selected, destination):
    if not selected.get("ok"):
        raise ValueError("Failed candidate cannot be selected")
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=False)
    _, _, _, fields = _write_inputs(context, selected["effective_params"], root)
    save_new_json(root / "selection.json", {"selected_record": selected,
                  "executed_fields": fields, "context_hash": context["context_hash"]})
    return fields
