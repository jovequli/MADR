"""The calibration loop is independent of the hydrological model.

- VIC + Lohmann: a fixed offline run must send exactly the requests recorded in
  tests/golden/. A change of that fingerprint means the agents see something else.
- wflow_sbm, SWAT+, VIC + CaMa-Flood: the loop runs with each model's parameters,
  phases, prompt bundle and reply shape, and nothing of VIC appears in the requests.
- Real mode of a whole-basin model, with a stand-in for the model runner.
- WRF-Hydro through the command route with a stand-in runner: a water-year window from
  a restart state, and a run ended early by the plateau rule. With netCDF4 installed, the
  real runner is also driven on a small synthetic domain with a stand-in executable.
- Periods with dates, constant parameters, and the refusal of a basin-wide parameter
  calibrated per station.
- A model the package has never seen: one model file, one team configuration and a
  wrapper command (tests/toy_model/), run in real mode without any change in MADR/.
"""
import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lean_pipeline import FAKE, FORBIDDEN, MADR, ROOT, read_jsonl  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "golden" / "vic_routing_requests.json"
GOLDEN_RUN = ("--stations", "all", "--pipeline", "3:2:3,3:2:3,2:0:0")
# Words that belong to a rule table or to another model's prompt.
RULE_TABLE = ("Diagnostic:", "Primary Fix", "Calibration Order", "Common Adjustment", "→")
FOREIGN = {"wflow": ("binfilt", "soil_d2", "VIC", "velocity", "diffusivity", "ROUTING_ONLY"),
           "swat": ("binfilt", "soil_d2", "VIC", "velocity", "diffusivity", "ROUTING_ONLY"),
           "vic_cama_flood": ("velocity", "diffusivity", "ROUTING_ONLY"),
           "wrf_hydro": ("binfilt", "soil_d2", "VIC", "velocity", "diffusivity", "ROUTING_ONLY", "KsatHorFrac")}


def local_test(out, *extra):
    command = [sys.executable, "-B", str(MADR / "tools" / "local_test.py"), "--out", str(out),
               "--profile", "claude_cli", "--cli-binary", str(FAKE / "claude"), "--retry-delay", "0", *extra]
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "fake-token-for-tests"}
    return subprocess.run(command, capture_output=True, text=True, env=env, cwd=MADR)


def requests_of(out):
    return [r for r in read_jsonl(Path(out) / "llm_calls.jsonl") if r["event"] == "request"]


def fingerprint(out):
    digest = hashlib.sha256()
    rows = requests_of(out)
    for row in rows:
        digest.update(json.dumps([row["agent_id"], row["system"], row["messages"]], sort_keys=True).encode())
    summary = json.loads((Path(out) / "final_summary.json").read_text())
    return {"requests": len(rows), "requests_sha256": digest.hexdigest(),
            "mean_nse_history": summary["mean_nse_history"]}


class VicRoutingIsUnchanged(unittest.TestCase):
    def test_requests_match_the_recorded_fingerprint(self):
        """Regenerate after an intended prompt change:  python tests/test_models.py --write-golden"""
        with tempfile.TemporaryDirectory() as tmp:
            done = local_test(Path(tmp) / "run", *GOLDEN_RUN)
            self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
            self.assertEqual(fingerprint(Path(tmp) / "run"), json.loads(GOLDEN.read_text()))


class OtherModels(unittest.TestCase):
    def test_each_shipped_example_is_the_recommended_configuration(self):
        """Three components, no initial exploration; it runs as shipped for every model."""
        for name in FOREIGN:
            with self.subTest(model=name), tempfile.TemporaryDirectory() as tmp:
                shipped = json.loads((MADR / "configs" / (name + "_example.json")).read_text())
                self.assertIs(shipped["initial_exploration"]["enabled"], False)
                self.assertEqual(shipped["auxiliary_information"]["components"],
                                 ["stagnation_count", "coverage_directions", "step_rule"])
                self.assertNotIn("acceptance_rule", shipped)                     # the default: a tie is rejected
                self.assertEqual(shipped["llm_failure_policy"]["max_attempts"], 5)
                done = local_test(Path(tmp) / "run", "--team-config", name + "_example.json")
                self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
                self.assertIn("RESULT: PASS", done.stdout)
                rows = requests_of(Path(tmp) / "run")
                leader = [r for r in rows if "leader" in r["agent_id"]]
                self.assertTrue(leader)
                text = "\n".join(r["system"] + "\n".join(m["content"] for m in r["messages"]) for r in rows)
                self.assertIn("rounds_without_improvement", text)                # stagnation_count
                self.assertIn("After an accepted change", text)                  # step_rule
                self.assertNotIn("samples with the highest NSE", text)           # no exploration
                manifest = json.loads((Path(tmp) / "run" / "run_manifest.json").read_text())
                self.assertEqual(manifest["acceptance_rule"], "higher")
                self.assertIs(manifest["initial_exploration"]["enabled"], False)

    def test_each_model_runs_with_its_own_names(self):
        sys.path.insert(0, str(MADR))
        from scripts import model_spec
        for name, foreign in FOREIGN.items():
            with self.subTest(model=name), tempfile.TemporaryDirectory() as tmp:
                done = local_test(Path(tmp) / "run", "--team-config", name + "_example.json", "--aux", "R")
                self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
                self.assertIn("RESULT: PASS", done.stdout)
                spec = model_spec.get(name)
                rows = requests_of(Path(tmp) / "run")
                self.assertTrue(any("leader" in r["agent_id"] for r in rows))
                for row in rows:
                    text = row["system"] + "\n" + "\n".join(m["content"] for m in row["messages"])
                    for word in FORBIDDEN + RULE_TABLE + foreign:
                        self.assertNotIn(word, text, f"{word!r} in a {name} request of {row['agent_id']}")
                    for key in spec.keys:
                        self.assertIn(key, row["system"])
                # The exploration reaches the agents as its best samples, with the model's own parameter
                # names in the order of the model file; no mean and no label is made of them.
                summary = "\n".join(m["content"] for r in rows for m in r["messages"])
                explored = [key for key in spec.keys if key in spec.phases[spec.first_phase]]
                self.assertIn("samples with the highest NSE, each as NSE | " + ", ".join(explored) + ": ", summary)
                for word in ("parameter means", "geometric means", "good direction"):
                    self.assertNotIn(word, summary)
                config = json.loads(Path(str(Path(tmp) / "run") + "_team.json").read_text())
                for worker in config["workers"]:
                    for line in read_jsonl(Path(tmp) / "run" / f"{worker['subbasin_id']}_ledger.jsonl"):
                        self.assertEqual(set(line["params"]), set(spec.keys))

    def test_specifications_are_consistent(self):
        sys.path.insert(0, str(MADR))
        from scripts import model_spec
        from scripts.prompt_source import MODEL_SECTIONS, parse_bundle
        for name, spec in model_spec.SPECS.items():
            self.assertEqual(set(spec.example_bounds), set(spec.keys), name)
            self.assertEqual(set(spec.example_center), set(spec.keys), name)
            for key, (low, high) in spec.example_bounds.items():
                self.assertTrue(low <= spec.example_center[key] <= high, f"{name}.{key}")
            # One file per model: the specification and the two knowledge sections, nothing else.
            bundle = parse_bundle((MADR / "prompts" / "models" / (name + ".md")).read_text())
            self.assertEqual(set(bundle), {"model_spec", *MODEL_SECTIONS})
            for key in spec.keys:
                self.assertIn("- " + key, bundle["refined_worker_system"].replace("snomelt_max, snomelt_min", "- snomelt_max - snomelt_min"))
        framework = parse_bundle((MADR / "prompts" / "framework.md").read_text())
        for name in model_spec.get("vic_routing").keys + ("VIC", "ROUTING_ONLY"):
            self.assertFalse([section for section, text in framework.items() if name in text], name)

    def test_a_model_file_is_checked(self):
        sys.path.insert(0, str(MADR))
        from scripts import model_spec
        good = (Path(__file__).resolve().parent / "toy_model" / "toy.md").read_text()
        for broken, message in ((good.replace('"default": 0.3', '"default": 3'), "default inside the range"),
                                (good.replace('"routing_phase": "ROUTING"', '"routing_phase": "LAND"'), "routing_phase"),
                                (good.replace('"LAND": "land"', '"LAND": ["x"]'), "phase LAND"),
                                (good.replace('"executor": "command"', '"executor": "vic_routing"'), "vic_routing.md")):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "broken.md"
                path.write_text(broken)
                with self.assertRaises(ValueError) as raised:
                    model_spec.load(path)
                self.assertIn(message, str(raised.exception))


class WholeBasinRealMode(unittest.TestCase):
    def test_real_mode_with_a_stand_in_runner(self):
        sys.path.insert(0, str(MADR / "tools"))
        from linux_common import configure_provider
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            model = tmp / "model"
            model.mkdir()
            for name in ("sbm_config.toml", "staticmaps.nc"):
                (model / name).write_text("placeholder\n")
            cfg = json.loads((MADR / "configs" / "wflow_example.json").read_text())
            configure_provider(cfg, "claude_cli")
            upstream = {w["subbasin_id"]: [] for w in cfg["workers"]}
            for worker in cfg["workers"]:
                for downstream in worker["neighbors_downstream"]:
                    upstream[downstream].append(worker["subbasin_id"])
            def above(sid):
                return sorted({u for p in upstream[sid] for u in [p] + above(p)})
            (model / "upstream.json").write_text(json.dumps({sid: above(sid) for sid in upstream}))
            for agent in [cfg["leader"], *cfg["workers"]]:
                agent["extra_params"]["cli_binary"] = str(FAKE / "claude")
            for worker in cfg["workers"]:
                obs = tmp / (worker["subbasin_id"] + "_obs.txt")
                obs.write_text("placeholder\n")
                worker.update(obs_file=str(obs), wflow_model_dir=str(model), cell_ids=worker["cell_ids"][:5])
            cfg.update(wflow_model_dir=str(model), max_rounds=5, test_only=True)
            cfg["simulation_period"]["start_date"] = "1990-01-02"   # forcing that starts on 2 January
            cfg["phase_config"]["pipeline"] = [{"name": "WFLOW_SBM", "max_rounds": 5, "mc_rounds": 3,
                                                "mc_candidates": 2, "patience_rounds": None}]
            cfg["initial_exploration"].update(n_near=1, n_random=2)
            cfg["llm_failure_policy"]["retry_delay_sec"] = 0
            cfg.pop("output_root", None)
            (tmp / "team.json").write_text(json.dumps(cfg))
            env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "fake-token-for-tests", "PYTHONHASHSEED": "0",
                   "PYTHONPATH": str(MADR)}
            done = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("stub_model_run.py")),
                                   str(tmp / "team.json"), str(tmp / "run")], capture_output=True, text=True,
                                  env=env, cwd=MADR)
            self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
            summary = json.loads((tmp / "run" / "final_summary.json").read_text())
            self.assertTrue(summary["audit_complete"], json.dumps(summary)[:1500])
            self.assertEqual(summary["rounds_executed"], 5)
            selection = json.loads((tmp / "run" / "representative_result" / "selection.json").read_text())
            self.assertEqual(selection["mode"], "real")
            self.assertTrue(selection["upstream_vector_audit"]["consistent"])
            # One evaluation = candidate at the station, accepted values upstream, starting values elsewhere.
            calls = read_jsonl(model / "stub_calls.jsonl")
            center = cfg["initial_param_center"]
            # Dates, multipliers and their limits reach the runner as configured.
            self.assertEqual({tuple(c["dates"]) for c in calls},
                             {("1990-01-02", "2000-12-31", "1992-01-01", "2000-12-31")})
            self.assertEqual((calls[0]["change_types"]["N"], calls[0]["change_types"]["N_River"]), ("mult", "mult"))
            self.assertEqual(calls[0]["param_clamps"], {"N": [0.01, 1.0], "N_River": [0.015, 0.15]})
            outlet_first = [c for c in calls if c["evaluated"] == "nugesha"][0]   # headwater
            self.assertEqual(outlet_first["apply_order"], ["nuxia", "yangcun", "nugesha"])
            for call in calls:
                upstream_set = set(json.loads((model / "upstream.json").read_text())[call["evaluated"]])
                for sid, params in call["params"].items():
                    if sid != call["evaluated"] and sid not in upstream_set:
                        self.assertEqual(params, {k: float(v) for k, v in center.items()})
            # The headwater's accepted parameters reach the evaluations of the stations below it.
            ledger = read_jsonl(tmp / "run" / "nugesha_ledger.jsonl")
            accepted = [row["params"] for row in ledger]
            later = [c for c in calls if c["evaluated"] == "nuxia" and c["tag"].startswith("round_5")]
            self.assertTrue(later and all(c["params"]["nugesha"] in accepted for c in later))


TOY = Path(__file__).resolve().parent / "toy_model"


def toy_team(tmp, wrapper=None):
    """Team configuration of the toy model: two stations, observations made by the wrapper itself."""
    sys.path.insert(0, str(MADR / "tools"))
    from linux_common import configure_provider
    tmp = Path(tmp)
    base = json.loads((MADR / "configs" / "wflow_example.json").read_text())
    drop = ("model_combination", "wflow_model_dir", "wflow_run_cmd", "param_ranges", "initial_param_center",
            "initial_radius", "output_root")
    cfg = {key: value for key, value in base.items() if key not in drop}
    configure_provider(cfg, "claude_cli")
    llm = {key: cfg["workers"][0][key] for key in ("model", "provider", "max_tokens", "api_key_env",
           "timeout_sec", "memory_window", "max_retries", "retry_delay_sec", "base_url", "extra_params")}
    period = {"start_year": 2000, "end_year": 2002}
    truth = {"up": {"c": 0.55, "k": 12.0, "lag": 1}, "down": {"c": 0.4, "k": 20.0, "lag": 2}}
    for sid, above in (("up", []), ("down", ["up"])):   # observations: the wrapper run with known values
        request = tmp / f"truth_{sid}.json"
        request.write_text(json.dumps({"station": sid, "upstream_stations": above, "parameters": truth,
                                       "simulation_period": period}))
        subprocess.run([sys.executable, str(TOY / "run_toy.py"), str(request), str(tmp / f"obs_{sid}.csv")],
                       check=True)
    wrapper = wrapper or TOY / "run_toy.py"
    cfg.update(
        model_file=str(TOY / "toy.md"), run_name="toy", outlet_subbasin_id="down", test_only=True,
        run_command=f"{shlex.quote(sys.executable)} {shlex.quote(str(wrapper))} {{request}} {{output}}",
        simulation_period=period, warmup_period={"start_year": 2000, "end_year": 2000},
        evaluation_period={"start_year": 2001, "end_year": 2002}, max_rounds=6,
        workers=[{"agent_id": "worker_up", "subbasin_id": "up", "station_code": "UP", **copy.deepcopy(llm),
                  "obs_file": str(tmp / "obs_up.csv"), "neighbors_downstream": ["down"], "is_outlet": False},
                 {"agent_id": "worker_down", "subbasin_id": "down", "station_code": "DOWN",
                  **copy.deepcopy(llm), "obs_file": str(tmp / "obs_down.csv"), "neighbors_downstream": [],
                  "is_outlet": True}])
    cfg["leader"]["agent_id"] = "leader_down"
    cfg["phase_config"]["pipeline"] = [
        {"name": "LAND", "max_rounds": 3, "mc_rounds": 2, "mc_candidates": 2, "patience_rounds": None},
        {"name": "ROUTING", "max_rounds": 2, "mc_rounds": 0, "mc_candidates": 0, "patience_rounds": None},
        {"name": "JOINT", "max_rounds": 1, "mc_rounds": 0, "mc_candidates": 0, "patience_rounds": None}]
    # The core loop with an initial exploration shown as its best samples; the shipped example
    # (three components, no exploration) is run on the toy model by its own test below.
    cfg["initial_exploration"].update(enabled=True, n_near=1, n_random=3)
    cfg["auxiliary_information"] = {"components": ["exploration_samples"]}
    cfg["llm_failure_policy"]["retry_delay_sec"] = 0
    for agent in [cfg["leader"], *cfg["workers"]]:
        agent["extra_params"].update(cli_binary=str(FAKE / "claude"), cli_env_passthrough=["FAKE_CLI_MODE"])
    return cfg


def run_graph(cfg, folder, out, dry_run=False, **environment):
    """Start the calibration graph on a team configuration; returns (process, final summary)."""
    path = Path(folder) / (Path(out).name + "_team.json")
    path.write_text(json.dumps(cfg))
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "fake-token-for-tests", "PYTHONHASHSEED": "0", **environment}
    done = subprocess.run([sys.executable, "-B", "-m", "scripts.run_langgraph", "--team-config", str(path),
                           "--output-root", str(out), "--log-level", "WARNING"] + (["--dry-run"] if dry_run else []),
                          capture_output=True, text=True, env=env, cwd=MADR)
    summary_path = Path(out) / "final_summary.json"
    return done, (json.loads(summary_path.read_text()) if summary_path.is_file() else {})


class NewModelWithoutCodeChanges(unittest.TestCase):
    def test_the_recommended_configuration_runs_on_a_new_model(self):
        """Three components and no initial exploration, on a model that exists only as a model file and a command."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = toy_team(tmp)
            cfg["initial_exploration"]["enabled"] = False
            cfg["auxiliary_information"] = {"components": ["stagnation_count", "coverage_directions", "step_rule"]}
            done, summary = run_graph(cfg, tmp, tmp / "run")
            self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"])
            self.assertEqual((summary["mode"], summary["rounds_executed"]), ("real", 6))
            leader = [r["system"] for r in requests_of(tmp / "run") if "leader" in r["agent_id"]]
            self.assertTrue(leader and all("After 3 or more rounds without improvement at a station" in text
                                           for text in leader))

    def test_model_file_config_and_wrapper_are_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = toy_team(tmp)
            done, summary = run_graph(cfg, tmp, tmp / "run")
            problems = json.dumps({key: summary.get(key) for key in ("protocol_validation_errors", "trace_errors")})
            self.assertEqual(done.returncode, 0, problems + done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"], problems)
            self.assertEqual((summary["mode"], summary["rounds_executed"]), ("real", 6))
            usage = summary["llm_usage_accounting"]   # which CLI build answered, per attempt
            self.assertEqual(usage["cli_versions"], {"claude_cli 2.1.322 (Claude Code) (verified)": usage["attempts"]})
            self.assertEqual([row["to_phase"] for row in summary["phase_history"]], ["ROUTING", "JOINT"])
            history = summary["mean_nse_history"]
            self.assertGreaterEqual(max(history), history[0])  # the reservoir responds to the proposals
            # Ranges and starting values were inherited from the model file.
            saved = json.loads((tmp / "run" / "provenance" / "config.json").read_text())
            self.assertEqual(saved["param_ranges"]["k"], [1, 60])
            self.assertEqual(saved["initial_param_center"], {"c": 0.3, "k": 30.0, "lag": 0})
            rows = requests_of(tmp / "run")
            worker = next(r for r in rows if "worker" in r["agent_id"])
            self.assertIn("runoff?:{c?:number, k?:number}", worker["system"])
            self.assertIn("lag is a whole number of days.", worker["system"])
            self.assertIn("residence time", worker["system"])
            for row in rows:
                text = row["system"] + "\n" + "\n".join(m["content"] for m in row["messages"])
                for word in FORBIDDEN + ("binfilt", "soil_d2", "VIC", "velocity"):
                    self.assertNotIn(word, text)


class IdenticalCandidates(unittest.TestCase):
    def test_reuse_changes_no_request_and_no_result(self):
        """Deterministic model, every multi-candidate set repeats one proposal: with reuse the
        agents receive the same text, the run ends the same, and fewer models are started."""
        runs = {}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name, reuse in (("separate", False), ("reused", True)):
                cfg = toy_team(tmp)
                cfg["phase_config"]["pipeline"] = [
                    {"name": "LAND", "max_rounds": 4, "mc_rounds": 3, "mc_candidates": 3, "patience_rounds": None},
                    {"name": "ROUTING", "max_rounds": 2, "mc_rounds": 2, "mc_candidates": 2, "patience_rounds": None},
                    {"name": "JOINT", "max_rounds": 1, "mc_rounds": 0, "mc_candidates": 0, "patience_rounds": None}]
                cfg.update(max_rounds=7, reuse_identical_candidates=reuse)
                done, summary = run_graph(cfg, tmp, tmp / name, FAKE_CLI_MODE="same_proposals")
                problems = json.dumps({key: summary.get(key) for key in ("protocol_validation_errors", "trace_errors")})
                self.assertEqual(done.returncode, 0, problems + done.stdout[-1500:] + done.stderr[-1500:])
                self.assertTrue(summary["audit_complete"], problems)
                runs[name] = {"fingerprint": fingerprint(tmp / name), "summary": summary}
            # Rounds 2-3: three candidates, rounds 5-6: two; two stations; one evaluation per set.
            expected = 2 * 2 * (3 - 1) + 2 * 2 * (2 - 1)
            separate, reused = (runs[name]["summary"]["execution_accounting"] for name in ("separate", "reused"))
            self.assertEqual((separate["duplicate_candidate_reuses"], reused["duplicate_candidate_reuses"]),
                             (0, expected))
            self.assertEqual(separate["candidate_evaluations"], reused["candidate_evaluations"])  # slots, not runs
            self.assertEqual(separate["actual_vic_launches"] - reused["actual_vic_launches"], expected)
            self.assertEqual(runs["separate"]["fingerprint"], runs["reused"]["fingerprint"])
            for key in ("best_round", "best_mean_nse", "best_params_by_subbasin", "representative_metrics_by_subbasin",
                        "mean_nse_history", "outlet_nse_history"):
                self.assertEqual(runs["separate"]["summary"][key], runs["reused"]["summary"][key], key)
            self.assertTrue(runs["reused"]["summary"]["execution_budget"]["aligned"])
            # A reused slot has its own record, which names the evaluation it repeats and holds no model output.
            audit = tmp / "reused" / "native_audit"
            index = {tuple(json.loads(key)): attempt for key, attempt in
                     json.loads((audit / "candidate_index.json").read_text()).items()}
            slot = json.loads((audit / "candidates" / index[("up", 202, 2, "round_2_mc2_moderate")]
                               / "execution_record.json").read_text())
            first = json.loads((audit / "candidates" / index[("up", 201, 1, "round_2_mc1_conservative")]
                                / "execution_record.json").read_text())
            self.assertEqual(slot["candidate_reuse"]["source_attempt_id"], first["attempt_id"])
            self.assertEqual(slot["cache_status"], {"status": "duplicate_candidate_reused"})
            self.assertEqual((slot["metrics"], slot["effective_parameters"], slot["artifacts"]),
                             (first["metrics"], first["effective_parameters"], []))
            self.assertTrue(first["artifacts"])
            detail = json.loads((tmp / "reused" / "round_002" / "results" / "worker_up.json").read_text())["mc_detail"]
            self.assertEqual({row["candidate_id"]: row.get("evaluation_reused_from_candidate") for row in detail},
                             {1: None, 2: 1, 3: 1})

    def test_a_reused_slot_keeps_the_routing_output_of_its_source(self):
        """VIC + Lohmann keeps each candidate's routing output; the working directory is overwritten per run."""
        sys.path.insert(0, str(MADR))
        from types import SimpleNamespace
        from scripts.graph_nodes import _keep_candidate_routing
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            working = tmp / "work" / "s1_calibration_ai" / "current_run" / "routing_result"
            working.mkdir(parents=True)
            cfg, round_dir = SimpleNamespace(base_output_dir=str(tmp / "work")), tmp / "round_002"
            (working / "S1.day").write_text("flow of candidate 1\n")
            _keep_candidate_routing(round_dir, "s1", 1, "conservative", vic_cfg=cfg)
            (working / "S1.day").write_text("flow of candidate 2\n")
            _keep_candidate_routing(round_dir, "s1", 2, "moderate", vic_cfg=cfg)
            kept = _keep_candidate_routing(round_dir, "s1", 3, "bold", vic_cfg=cfg, reused=(1, "conservative"))
            self.assertEqual(kept, round_dir / "routing_result" / "s1" / "c3_bold")
            self.assertEqual((kept / "S1.day").read_text(), "flow of candidate 1\n")
            self.assertEqual((round_dir / "routing_result" / "s1" / "c2_moderate" / "S1.day").read_text(),
                             "flow of candidate 2\n")
            self.assertIsNone(_keep_candidate_routing(round_dir, "s1", 1, "x"))  # models without such files

    def test_the_switch_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = toy_team(tmp)
            cfg["reuse_identical_candidates"] = "yes"
            done, _ = run_graph(cfg, tmp, Path(tmp) / "run")
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("reuse_identical_candidates must be true or false", done.stdout + done.stderr)


class AcceptanceRule(unittest.TestCase):
    """"acceptance_rule": "higher" rejects a changed candidate whose NSE equals the center's."""

    @staticmethod
    def record(nse, params):
        return {"params": dict(params), "metrics": {"NSE": nse}, "ok": True, "upstream_context_id": "u",
                "executed_round_id": 3}

    def test_a_tie_is_accepted_only_under_not_lower(self):
        from scripts.execution_consistency import acceptance_rule, select_accepted
        center, moved = {"a": 1.0, "b": 2.0}, {"a": 1.5, "b": 2.0}

        def decide(nse, params, rule):
            candidate = self.record(nse, params)
            candidate["center_reference"] = self.record(0.5, center)
            accepted, chosen, _ = select_accepted(candidate, center, None, rule=rule)
            return accepted, chosen["params"]

        for rule in ("not_lower", "higher"):
            self.assertEqual(decide(0.6, moved, rule), (True, moved))
            self.assertEqual(decide(0.4, moved, rule), (False, center))
            self.assertEqual(decide(0.5, center, rule), (True, center))          # nothing changed: recorded as before
        self.assertEqual(decide(0.5, moved, "not_lower"), (True, moved))
        self.assertEqual(decide(0.5, moved, "higher"), (False, center))
        self.assertEqual(acceptance_rule({}), "higher")                          # the default
        self.assertEqual(acceptance_rule({"acceptance_rule": "not_lower"}), "not_lower")   # the rule of the manuscript
        for bad in ("0.001", True, None):
            with self.assertRaises(ValueError):
                acceptance_rule({"acceptance_rule": bad})
        with self.assertRaises(ValueError):
            decide(0.6, moved, "strict")

    def test_a_change_without_effect_is_kept_out_under_higher(self):
        """A model that ignores its parameters: every changed candidate is a tie."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            deaf = tmp / "deaf_wrapper.py"
            deaf.write_text(
                "import json, runpy, sys\n"
                "request = json.loads(open(sys.argv[1]).read())\n"
                "request['parameters'] = {sid: {'c': 0.3, 'k': 30.0, 'lag': 0} for sid in request['parameters']}\n"
                "sys.argv[1] += '.fixed'\n"
                "open(sys.argv[1], 'w').write(json.dumps(request))\n"
                f"runpy.run_path({str(TOY / 'run_toy.py')!r}, run_name='__main__')\n")
            for rule in ("not_lower", "higher"):
                cfg = toy_team(tmp, wrapper=deaf)
                if rule == "not_lower":                                          # "higher" is the default
                    cfg["acceptance_rule"] = rule
                done, summary = run_graph(cfg, tmp, tmp / rule)
                self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
                self.assertTrue(summary["audit_complete"])
                self.assertEqual(json.loads((tmp / rule / "run_manifest.json").read_text())["acceptance_rule"], rule)
                self.assertIn("ties rejected" if rule == "higher" else "ties accepted", done.stdout)
                compared = [d for d in (json.loads(path.read_text()) for path in
                                        sorted((tmp / rule).glob("round_*/center_references/*_acceptance.json")))
                            if d["reason"] == "candidate_nse_vs_same_background_center" and d["candidate"].get("center_reference")]
                changed = [d for d in compared if d["candidate"]["params"] != d["candidate"]["center_reference"]["params"]]
                self.assertTrue(changed, "the stand-in proposed no change")
                for d in changed:                                                # the model is deaf: all are ties
                    self.assertEqual(d["candidate"]["metrics"]["NSE"], d["candidate"]["center_reference"]["metrics"]["NSE"])
                    self.assertEqual(d["accepted"], rule == "not_lower", d["round_id"])
                for d in compared:
                    if d not in changed:
                        self.assertTrue(d["accepted"])                           # an unchanged candidate, as before
                centers = {d["candidate"]["subbasin_id"]: d["accepted_state"]["params"] for d in compared}   # the last of each station
                start = {"c": 0.3, "k": 30.0, "lag": 0}
                if rule == "higher":
                    self.assertEqual(centers, {"up": start, "down": start})      # nothing drifted
                else:
                    self.assertNotEqual(centers, {"up": start, "down": start})   # moved without any gain


class ParallelStations(unittest.TestCase):
    def test_each_station_keeps_its_own_discharge(self):
        """Two stations inside their model runs at the same time: every record keeps its own discharge."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            slow = tmp / "slow_wrapper.py"
            slow.write_text(
                "import json, runpy, sys, time\n"
                "time.sleep(1.2 if json.loads(open(sys.argv[1]).read())['station'] == 'up' else 0.0)\n"
                f"runpy.run_path({str(TOY / 'run_toy.py')!r}, run_name='__main__')\n")
            cfg = toy_team(tmp, wrapper=slow)
            from scripts import model_spec
            spec = model_spec.load(TOY / "toy.md")
            cfg["param_ranges"] = {k: list(v) for k, v in spec.example_bounds.items()}
            cfg["initial_param_center"] = dict(spec.example_center)
            (tmp / "team.json").write_text(json.dumps(cfg))
            done = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("parallel_stations_check.py")),
                                   str(tmp / "team.json"), str(tmp / "run")], capture_output=True, text=True, cwd=MADR)
            self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
            report = json.loads(done.stdout.strip().splitlines()[-1])
            for station in ("up", "down"):  # what the model writes for this station alone
                request = tmp / f"alone_{station}.json"
                request.write_text(json.dumps({"station": station, "upstream_stations": [],
                                               "parameters": {station: cfg["initial_param_center"]},
                                               "simulation_period": cfg["simulation_period"]}))
                subprocess.run([sys.executable, str(TOY / "run_toy.py"), str(request), str(tmp / f"alone_{station}.csv")],
                               check=True)
                own = hashlib.sha256((tmp / f"alone_{station}.csv").read_bytes()).hexdigest()
                row = report[station]
                self.assertTrue(row["ok"], row)
                self.assertEqual([(a["saved"], a["sha256"]) for a in row["artifacts"]],
                                 [(f"candidates/{row['attempt']}/discharge.csv", own)], station)
            self.assertNotEqual(report["up"]["NSE"], report["down"]["NSE"])


class SmallRules(unittest.TestCase):
    def test_a_worker_gets_only_its_own_exploration_line(self):
        sys.path.insert(0, str(MADR))
        from scripts.metric_evidence import station_statistics
        summary = "\n".join(["### Initial exploration: the samples with the highest NSE at each station",
                             "1: valid=50, NSE range=[0.1,0.9]; the 10 samples with the highest NSE, each as NSE | a: 0.9 | 1",
                             "10: valid=50, NSE range=[0.2,0.8]; the 10 samples with the highest NSE, each as NSE | a: 0.8 | 3",
                             "NSE: no valid exploration scores"])
        self.assertEqual(station_statistics(summary, "1"), summary.split("\n")[1])
        self.assertEqual(station_statistics(summary, "10"), summary.split("\n")[2])
        self.assertEqual(station_statistics(summary, "NSE"), "NSE: no valid exploration scores")
        self.assertEqual(station_statistics(summary, "a"), "")
        self.assertEqual(station_statistics("", "1"), "")

    def test_a_log_scale_parameter_is_explored_on_a_log_axis(self):
        import random
        sys.path.insert(0, str(MADR))
        from scripts import model_spec
        from scripts.initial_explorer import _generate_near_samples, _generate_random_samples
        self.assertEqual(model_spec.get("wflow").log_keys, ("KsatHorFrac", "KsatVer"))
        self.assertEqual(model_spec.get("wrf_hydro").log_keys, ("dksat", "lksatfac", "retdeprtfac", "MannN", "Coeff"))
        for name in ("vic_routing", "vic_cama_flood", "swat"):   # absolute values and percent changes
            self.assertEqual(model_spec.get(name).log_keys, (), name)
        ranges, center = {"a": (1.0, 1000.0), "b": (1.0, 1000.0)}, {"a": 100.0, "b": 100.0}
        random.seed(7)
        full = _generate_random_samples(ranges, ["a", "b"], center, 40, log_keys=("a",))
        share = lambda key, limit: sum(s[key] < limit for s in full) / len(full)
        self.assertAlmostEqual(share("a", 10), 1 / 3, delta=0.03)     # one decade of three
        self.assertAlmostEqual(share("a", 100), 2 / 3, delta=0.03)
        self.assertAlmostEqual(share("b", 100), 0.1, delta=0.03)      # linear: a tenth of the range
        near = _generate_near_samples(center, ranges, ["a", "b"], 400, log_keys=("a",))
        below = sum(s["a"] < 100 for s in near) / len(near)
        self.assertAlmostEqual(below, 0.5, delta=0.08)                # symmetric in the ratio to the center
        self.assertTrue(all(1.0 <= s[k] <= 1000.0 for s in full + near for k in "ab"))
        # The same seed gives a linear parameter the same values whether or not another one is logarithmic.
        random.seed(7)
        plain = _generate_random_samples({"b": (1.0, 1000.0)}, ["b"], center, 40)
        random.seed(7)
        mixed = _generate_random_samples({"b": (1.0, 1000.0)}, ["b"], center, 40, log_keys=("a",))
        self.assertEqual([s["b"] for s in plain], [s["b"] for s in mixed])
        toy = (TOY / "toy.md").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            for text, message in (
                    (toy.replace('"range": [0, 5], "default": 0}', '"range": [0, 5], "default": 0, "scale": "log"}'),
                     "log scale needs a range above zero"),
                    (toy.replace('"default": 0.3}', '"default": 0.3, "scale": "cubic"}'), "scale must be linear or log"),
                    (toy.replace('"default": 0.3}', '"default": 0.3, "unit": "mm"}'), "optional: scale")):
                path = Path(tmp) / "model.md"
                path.write_text(text)
                with self.assertRaises(ValueError) as raised:
                    model_spec.load(path)
                self.assertIn(message, str(raised.exception))
            path.write_text(toy.replace('"range": [1, 60], "default": 30.0}', '"range": [1, 60], "default": 30.0, "scale": "log"}'))
            self.assertEqual(model_spec.load(path).log_keys, ("k",))


class DatedPeriods(unittest.TestCase):
    def test_years_dates_and_refusals(self):
        import datetime as dt
        sys.path.insert(0, str(MADR))
        from scripts.execution_protocol import period_dates, validate_periods
        years = {"simulation_period": {"start_year": 1981, "end_year": 1990},
                 "warmup_period": {"start_year": 1981, "end_year": 1982},
                 "evaluation_period": {"start_year": 1983, "end_year": 1990}}
        self.assertEqual(validate_periods(years), (1983, 1990))
        self.assertEqual(period_dates(years), (dt.date(1981, 1, 1), dt.date(1990, 12, 31),
                                               dt.date(1983, 1, 1), dt.date(1990, 12, 31)))
        late_start = {"simulation_period": {"start_year": 1999, "end_year": 2003, "start_date": "1999-01-02"},
                      "warmup_period": {"start_year": 1999, "end_year": 1999},
                      "evaluation_period": {"start_year": 2000, "end_year": 2003}}
        self.assertEqual(period_dates(late_start)[:3], (dt.date(1999, 1, 2), dt.date(2003, 12, 31), dt.date(2000, 1, 1)))
        window = {"start_year": 2019, "end_year": 2024, "start_date": "2019-10-01", "end_date": "2024-09-30"}
        water_years = {"simulation_period": dict(window), "warmup_period": {}, "evaluation_period": dict(window)}
        self.assertEqual(validate_periods(water_years), (2019, 2024))
        self.assertEqual(period_dates(water_years), (dt.date(2019, 10, 1), dt.date(2024, 9, 30)) * 2)
        for change, message in (
                ({"warmup_period": {"start_year": 2019, "end_year": 2019}}, "warmup_period must be {}"),
                ({"simulation_period": {**window, "start_year": 2018}}, "must be the years of its dates"),
                ({"evaluation_period": {**window, "start_date": "2019-09-30"}}, "lie inside the simulation"),
                ({"evaluation_period": {**window, "start_date": "2019-13-01"}}, "Invalid date")):
            with self.assertRaises(ValueError) as raised:
                validate_periods({**water_years, **change})
            self.assertIn(message, str(raised.exception))
        with self.assertRaises(ValueError) as raised:   # a warm-up that does not end the day before the evaluation
            validate_periods({**late_start, "warmup_period": {"start_year": 1999, "end_year": 2000}})
        self.assertIn("Warmup must be the span", str(raised.exception))


class _Recorder:
    """Stand-in for a whole-basin runner inside one process: records the parameters it is given."""
    calls = []

    class WorkerSpec:
        def __init__(self, **fields):
            self.__dict__.update(fields)

    @classmethod
    def run_once_batched(cls, base_cfg, run_id, per_worker_params, worker_specs, **_):
        import datetime as dt
        cls.calls.append({"params": per_worker_params, "change_types": base_cfg.change_types})
        first = dt.date.fromisoformat(base_cfg.start_date)
        days = [(first + dt.timedelta(days=i)).isoformat()
                for i in range((dt.date.fromisoformat(base_cfg.end_date) - first).days + 1)]
        series = {s.subbasin_id: {day: 10.0 + (i % 30) for i, day in enumerate(days)} for s in worker_specs}
        return True, {}, series, series


class SwatParameters(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(MADR))
        from scripts import model_spec
        self.model_spec = model_spec
        model_spec.reset()

    tearDown = setUp

    def executor(self, cfg):
        from scripts.models.swat import SwatStationExecutor
        self.model_spec.activate(cfg)
        executor = SwatStationExecutor(mode="real")
        executor.runner = _Recorder
        executor.configure(cfg, cfg["workers"], "unused")
        return executor

    def test_a_constant_parameter_is_written_for_every_station(self):
        cfg = json.loads((MADR / "configs" / "swat_example.json").read_text())
        cfg["fixed_parameters"] = {"surlag": 4.0}
        executor = self.executor(cfg)
        _Recorder.calls.clear()
        center = executor.default_center
        ok, metrics = executor.evaluate("tangnaihai", 1, 1, {**center, "cn2": 5.0}, {}, "t", "log", lambda *a, **k: None)
        self.assertTrue(ok, metrics)
        call = _Recorder.calls[-1]
        self.assertEqual({sid: values["surlag"] for sid, values in call["params"].items()},
                         {"tangnaihai": 4.0, "lanzhou": 4.0})
        self.assertEqual(call["params"]["tangnaihai"]["cn2"], 5.0)
        self.assertEqual(call["params"]["lanzhou"]["cn2"], center["cn2"])       # not upstream: starting value
        self.assertEqual(call["change_types"]["bf_max"], "pctchg")           # the adapter can still write it
        keys = self.model_spec.get("swat").keys
        self.assertEqual(len(keys), 15)
        self.assertFalse({"ovn", "bf_max"} & set(keys))                      # not in the shipped model file (docs/models.md)
        for fixed, message in (({"cn2": 1.0}, "fixed_parameters"), ({"unknown": 1.0}, "fixed_parameters"),
                               ({"surlag": "4"}, "fixed_parameters")):
            self.model_spec.reset()
            with self.assertRaises(ValueError) as raised:
                self.executor({**cfg, "fixed_parameters": fixed})
            self.assertIn(message, str(raised.exception))

    def test_a_basin_wide_parameter_is_not_calibrated_per_station(self):
        text = (MADR / "prompts" / "models" / "swat.md").read_text()
        row = '"cn2": {"kind": "land", "group": "params", "decimals": 2, "range": [-50, 50], "default": 0.0},'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "swat_with_surlag.md"
            path.write_text(text.replace(row, row + '\n    "surlag": {"kind": "land", "group": "params", '
                                                    '"decimals": 2, "range": [0.05, 24], "default": 4.0},'))
            cfg = json.loads((MADR / "configs" / "swat_example.json").read_text())
            for key in ("model_combination", "param_ranges", "initial_param_center", "initial_radius"):
                cfg.pop(key)
            cfg["model_file"] = str(path)
            with self.assertRaises(ValueError) as raised:
                self.executor(cfg)
            self.assertIn("one value for the whole basin", str(raised.exception))


class WrfHydroThroughTheCommand(unittest.TestCase):
    def team(self, tmp, pipeline):
        """wrf_hydro_example.json with the stand-in runner: five nested gauges, water years from a restart."""
        import datetime as dt
        sys.path.insert(0, str(MADR / "tools"))
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from linux_common import configure_provider
        from stub_wrfhydro_runner import observed
        cfg = json.loads((MADR / "configs" / "wrf_hydro_example.json").read_text())
        case = json.loads((MADR / "configs" / "wrf_hydro_case.example.json").read_text())
        configure_provider(cfg, "claude_cli")
        case.update(calib_template_dir=str(tmp), forcing_dir=str(tmp), scratch_dir=str(tmp / "scratch"))
        (tmp / "case.json").write_text(json.dumps(case))
        days = [dt.date(2019, 10, 1) + dt.timedelta(days=i) for i in range(1826)]
        for worker in cfg["workers"]:
            obs = tmp / f"obs_{worker['subbasin_id']}.csv"
            obs.write_text("date,Q_m3s\n" + "".join(f"{d.isoformat()},{observed(d):.4f}\n" for d in days))
            worker["obs_file"] = str(obs)
        wrapper = MADR / "scripts" / "models" / "wrfhydro_command.py"
        cfg.update(test_only=True, max_rounds=sum(p["max_rounds"] for p in pipeline),
                   run_command=f"{shlex.quote(sys.executable)} -B {shlex.quote(str(wrapper))} --case "
                               f"{shlex.quote(str(tmp / 'case.json'))} --request {{request}} --output {{output}} "
                               "--workdir {workdir} --runner stub_wrfhydro_runner")
        cfg["phase_config"]["pipeline"] = pipeline
        cfg["initial_exploration"].update(n_near=0, n_random=2)
        cfg["llm_failure_policy"]["retry_delay_sec"] = 0
        cfg.pop("output_root", None)
        for agent in [cfg["leader"], *cfg["workers"]]:
            agent["extra_params"]["cli_binary"] = str(FAKE / "claude")
        return cfg

    def test_water_years_from_a_restart_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = self.team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 4, "mc_rounds": 2, "mc_candidates": 2,
                                   "patience_rounds": None}])
            done, summary = run_graph(cfg, tmp, tmp / "run", PYTHONPATH=str(Path(__file__).resolve().parent))
            problems = json.dumps({key: summary.get(key) for key in ("protocol_validation_errors", "trace_errors")})
            self.assertEqual(done.returncode, 0, problems + done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"], problems)
            self.assertEqual((summary["mode"], summary["rounds_executed"]), ("real", 4))
            calls = [row for path in (tmp / "scratch").glob("*/stub_wrfhydro_calls.jsonl") for row in read_jsonl(path)]
            self.assertTrue(calls)
            center = cfg["initial_param_center"]
            for call in calls:
                self.assertEqual(call["dates"], ["2019-10-01", "2024-09-30"])
                self.assertEqual(call["restarts"], ["RESTART.2019100100_DOMAIN1", "HYDRO_RST.2019-10-01_00:00_DOMAIN1"])
                self.assertEqual(call["apply_order"], ["01435000", "01434017", "01434498", "0143400680", "01434025"])
                self.assertEqual((call["change_types"]["bexp"], call["change_types"]["slope"]), ("mult", "absval"))
                self.assertEqual(set(call["params"]), {w["subbasin_id"] for w in cfg["workers"]})
            # A headwater is evaluated with starting values at every other station.
            for call in (c for c in calls if c["evaluated"] == "01434025"):
                for sid, params in call["params"].items():
                    if sid != "01434025":
                        self.assertEqual(params, {k: float(v) for k, v in center.items()})
            # The outlet's later evaluations carry accepted parameters of the stations above it.
            accepted = [row["params"] for row in read_jsonl(tmp / "run" / "01434025_ledger.jsonl")]
            later = [c for c in calls if c["evaluated"] == "01435000" and c["tag"].startswith("round_4")]
            self.assertTrue(later and all(c["params"]["01434025"] in accepted for c in later))
            # Scored on the stated dates: 1 October 2019 to 29 September 2024, the last complete local day.
            scored = {row["metrics"]["n_scored_days"] for row in read_jsonl(tmp / "run" / "01435000_ledger.jsonl")}
            self.assertEqual(scored, {1826})
            # The agents see the dated periods and the WRF-Hydro knowledge, nothing of another model.
            rows = requests_of(tmp / "run")
            self.assertTrue(any("2019-10-01" in r["system"] for r in rows))
            leader = next(r for r in rows if "leader" in r["agent_id"])
            self.assertIn("bexp, dksat and smcmax before slope", leader["system"])

    def test_missing_observation_days_keep_the_hydrograph_statistics(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = self.team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 3, "mc_rounds": 0, "mc_candidates": 0,
                                   "patience_rounds": None}])
            obs = Path(next(w for w in cfg["workers"] if w["subbasin_id"] == "01435000")["obs_file"])
            lines = obs.read_text().splitlines()
            obs.write_text("\n".join(line for i, line in enumerate(lines) if i not in (200, 201, 900)) + "\n")
            done, summary = run_graph(cfg, tmp, tmp / "run", PYTHONPATH=str(Path(__file__).resolve().parent))
            problems = json.dumps({key: summary.get(key) for key in ("protocol_validation_errors", "trace_errors")})
            self.assertEqual(done.returncode, 0, problems + done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"], problems)
            names = ("peak_timing_bias_days", "peak_magnitude_bias_pct", "recession_k_ratio", "baseflow_index_bias_pct")
            for row in read_jsonl(tmp / "run" / "01435000_ledger.jsonl"):
                metrics = row["metrics"]
                self.assertEqual((metrics["diagnostic_status"], metrics["n_scored_days"], metrics["n_observation_gaps"]),
                                 ("temporal_signatures_on_days_with_observations", 1823, 2))
                self.assertTrue(all(metrics[name] == metrics[name] for name in names), metrics)
            complete = next(iter(read_jsonl(tmp / "run" / "01434025_ledger.jsonl")))["metrics"]
            self.assertEqual((complete["diagnostic_status"], complete["n_scored_days"]),
                             ("complete_daily_observations", 1826))
            self.assertNotIn("n_observation_gaps", complete)
            # The agent of the station with gaps is told which case it is and gets the four statistics.
            texts = [json.dumps(r["messages"]) for r in requests_of(tmp / "run") if "01435000" in r["agent_id"]]
            told = [text for text in texts if "temporal_signatures_on_days_with_observations" in text]
            self.assertTrue(told and all("recession_k_ratio" in text for text in told))

    def test_exploration_samples_are_made_once_and_reused(self):
        """A run without LLM makes the samples; a calibration takes them after the identity check."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            here = str(Path(__file__).resolve().parent)
            first = self.team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 2, "mc_rounds": 0, "mc_candidates": 0,
                                     "patience_rounds": None}])
            first["initial_exploration"]["enabled"] = True
            first["auxiliary_information"] = {"components": ""}
            done, summary = run_graph(first, tmp, tmp / "explore", dry_run=True, PYTHONPATH=here)
            self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"])
            receipt = json.loads((tmp / "explore" / "exploration_receipt.json").read_text())
            self.assertEqual((receipt["mode"], receipt["evaluation_requests"]), ("fresh", 10))   # 5 stations, 2 samples
            self.assertEqual({r["model_requested"].split("-")[0] for r in requests_of(tmp / "explore")}, {"dry"})   # no LLM
            second = self.team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 3, "mc_rounds": 2, "mc_candidates": 2,
                                      "patience_rounds": None}])
            second["initial_exploration"].update(enabled=True, mode="reuse", source=str(tmp / "explore"))
            second["auxiliary_information"] = {"components": "R"}
            done, summary = run_graph(second, tmp, tmp / "run", PYTHONPATH=here)
            self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"])
            receipt = json.loads((tmp / "run" / "exploration_receipt.json").read_text())
            self.assertEqual((receipt["mode"], receipt["source"]["kind"], receipt["evaluation_requests"]),
                             ("reuse", "verified_reuse", 0))
            self.assertEqual(summary["execution_budget"]["expected"]["exploration"], 0)
            # Other observations are another problem: the samples are refused before round 1.
            obs = Path(second["workers"][0]["obs_file"])
            lines = obs.read_text().splitlines()
            obs.write_text("\n".join(lines[:50] + [lines[50].split(",")[0] + ",1.2345"] + lines[51:]) + "\n")
            done, summary = run_graph(second, tmp, tmp / "refused", PYTHONPATH=here)
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse(summary)
            self.assertIn("differ", done.stdout + done.stderr)

    def test_a_plateau_ends_the_run_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = self.team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 9, "mc_rounds": 2, "mc_candidates": 2,
                                   "patience_rounds": 2, "patience_min_delta": 0.5}])
            done, summary = run_graph(cfg, tmp, tmp / "run", PYTHONPATH=str(Path(__file__).resolve().parent))
            problems = json.dumps({key: summary.get(key) for key in ("protocol_validation_errors", "trace_errors")})
            self.assertEqual(done.returncode, 0, problems + done.stdout[-1500:] + done.stderr[-1500:])
            self.assertTrue(summary["audit_complete"], problems)
            # Rounds 1-2 are the start and the multi-candidate round; rounds 3 and 4 do not improve the
            # mean NSE by 0.5; round 5 confirms the selected state and the run ends.
            self.assertEqual(summary["rounds_executed"], 5)
            self.assertTrue(summary["early_final_confirmation"])
            self.assertEqual(len(summary["mean_nse_history"]), 5)


class DailyScoring(unittest.TestCase):
    def series(self):
        import datetime as dt
        import math
        days = [dt.date(2001, 1, 1) + dt.timedelta(days=i) for i in range(3 * 365)]
        def flow(i, shift, scale):   # a seasonal wave with a flood every 45 days and its recession
            since = (i - shift) % 45
            return 20 + 10 * math.sin(i / 58.0) + scale * 200 * math.exp(-since / 6.0)
        observed = {day: flow(i, 0, 1.0) for i, day in enumerate(days)}
        simulated = {day: flow(i, 2, 1.2) for i, day in enumerate(days)}   # two days late, peaks 20% higher
        return days, observed, simulated

    def test_gaps_keep_the_four_hydrograph_statistics(self):
        sys.path.insert(0, str(MADR))
        from scripts import vic_runner
        from scripts.execution_protocol import score_period
        from scripts.models.scoring import BRIDGED_STATUS, score_daily
        days, observed, simulated = self.series()
        names = ("peak_timing_bias_days", "peak_magnitude_bias_pct", "recession_k_ratio", "baseflow_index_bias_pct")
        complete = score_daily(observed, simulated, days[0], days[-1])
        self.assertEqual(complete, score_period(observed, simulated, days[0], days[-1]))   # no gap: unchanged
        self.assertEqual(complete["diagnostic_status"], "complete_daily_observations")
        self.assertEqual(complete["peak_timing_bias_days"], 2.0)
        gapped = dict(observed)
        for index in (100, 101, 102, 400, 700, 701):   # three gaps, six days; one value is a missing-data code
            del gapped[days[index]]
        gapped[days[900]] = -99.0
        plain = score_period(gapped, simulated, days[0], days[-1])
        self.assertFalse(any(name in plain for name in names))            # the shared scoring omits them
        metrics = score_daily(gapped, simulated, days[0], days[-1])
        self.assertEqual({k: v for k, v in metrics.items() if k in plain and k != "diagnostic_status"},
                         {k: v for k, v in plain.items() if k != "diagnostic_status"})
        self.assertEqual((metrics["diagnostic_status"], metrics["n_observation_gaps"], metrics["n_scored_days"]),
                         (BRIDGED_STATUS, 4, len(days) - 7))
        kept = [day for day in days if day in gapped and gapped[day] >= 0]
        obs, sim = [gapped[day] for day in kept], [simulated[day] for day in kept]
        self.assertEqual(metrics["recession_k_ratio"], vic_runner._recession_k_ratio(sim, obs))
        for name in names:   # seven missing days of 1095 hardly move the statistics
            self.assertTrue(metrics[name] == metrics[name], name)
            self.assertAlmostEqual(metrics[name], complete[name], delta=max(0.5, abs(complete[name]) * 0.05), msg=name)

    def test_vic_and_lohmann_are_scored_by_the_same_function(self):
        """A VIC + Lohmann station with missing observation days keeps the four statistics too."""
        import inspect
        sys.path.insert(0, str(MADR))
        from scripts import vic_runner
        source = inspect.getsource(vic_runner.run_once)
        self.assertIn("score_daily(obs, sim, start_date, end_date)", source)
        self.assertNotIn("score_period(", source)

    def test_one_evaluation_without_an_llm(self):
        """tools/check_model.py on the WRF-Hydro example with the stand-in runner."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg = WrfHydroThroughTheCommand().team(tmp, [{"name": "WRF_HYDRO", "max_rounds": 2, "mc_rounds": 0,
                                                          "mc_candidates": 0, "patience_rounds": None}])
            (tmp / "team.json").write_text(json.dumps(cfg))
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)}
            done = subprocess.run([sys.executable, "-B", str(MADR / "tools" / "check_model.py"), "--team-config",
                                   str(tmp / "team.json"), "--workdir", str(tmp / "check")],
                                  capture_output=True, text=True, env=env, cwd=MADR)
            self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
            self.assertIn("model run: ok", done.stdout)
            self.assertIn('"n_scored_days": 1826', done.stdout)
            self.assertIn("evaluated station: 01435000", done.stdout)
            # A missing observation file is reported before any model run.
            cfg["workers"][0]["obs_file"] = str(tmp / "absent.csv")
            (tmp / "team.json").write_text(json.dumps(cfg))
            done = subprocess.run([sys.executable, "-B", str(MADR / "tools" / "check_model.py"), "--team-config",
                                   str(tmp / "team.json")], capture_output=True, text=True, env=env, cwd=MADR)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("obs_file", done.stdout + done.stderr)


try:
    import netCDF4  # noqa: F401
    HAVE_NETCDF = True
except ImportError:
    HAVE_NETCDF = False

# Stand-in for wrfhydro.exe: reads the patched namelist, records the parameter fields it was given and
# writes one channel file per hour, as the model does.
FAKE_WRFHYDRO = '''#!{python}
import datetime as dt, json, os, re
import netCDF4, numpy as np
text = open("namelist.hrldas").read()
value = lambda key: re.search(r"^\\s*" + key + r"\\s*=\\s*(\\S+)", text, re.M).group(1).strip('"')
start = dt.datetime(int(value("START_YEAR")), int(value("START_MONTH")), int(value("START_DAY")))
fields = {{}}
for name, keys in (("soil_properties.nc", ("bexp", "smcmax", "dksat", "slope")),
                   ("Fulldom_hires.nc", ("RETDEPRTFAC", "LKSATFAC")), ("GWBUCKPARM.nc", ("Coeff", "Zmax", "Expon")),
                   ("Route_Link.nc", ("n",))):
    with netCDF4.Dataset("DOMAIN/" + name) as ds:
        for key in keys:
            fields[key] = np.asarray(ds.variables[key][:]).reshape(-1).round(6).tolist()
with open(os.environ["FAKE_WRFHYDRO_RECORD"], "w") as stream:
    json.dump({{"fields": fields, "kday": int(value("KDAY")), "restart": value("RESTART_FILENAME_REQUESTED"),
               "hydro_restart": re.search(r"RESTART_FILE\\s*=\\s*\'([^\']+)\'", open("hydro.namelist").read()).group(1),
               "forcing": os.path.isdir("FORCING"), "tables": sorted(f for f in os.listdir(".") if f.endswith(".TBL"))}},
              stream)
for hour in range(1, 24 * int(value("KDAY")) + 1):
    stamp = start + dt.timedelta(hours=hour)
    with netCDF4.Dataset(stamp.strftime("%Y%m%d%H%M") + ".CHANOBS_DOMAIN1", "w") as ds:
        ds.createDimension("feature_id", 2)
        ds.createVariable("feature_id", "i8", ("feature_id",))[:] = [101, 202]
        ds.createVariable("streamflow", "f8", ("feature_id",))[:] = [10.0 + stamp.hour, 20.0 + stamp.day]
print("The model finished successfully")
'''


@unittest.skipUnless(HAVE_NETCDF, "needs netCDF4")
class WrfHydroFiles(unittest.TestCase):
    def test_the_command_drives_the_runner_on_a_small_domain(self):
        """The real runner with a stand-in executable: template copy, parameter fields per station,
        namelists, launch, hourly output to local days, and the output file of the command."""
        import netCDF4
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            template = tmp / "template"
            (template / "DOMAIN").mkdir(parents=True)
            (tmp / "forcing").mkdir()
            with netCDF4.Dataset(template / "DOMAIN" / "soil_properties.nc", "w") as ds:
                for name, size in (("Time", 1), ("soil_layers_stag", 2), ("south_north", 2), ("west_east", 3)):
                    ds.createDimension(name, size)
                for key, base in (("bexp", 4.0), ("smcmax", 0.4), ("dksat", 1e-5)):
                    ds.createVariable(key, "f8", ("Time", "soil_layers_stag", "south_north", "west_east"))[:] = base
                ds.createVariable("slope", "f8", ("Time", "south_north", "west_east"))[:] = 0.1
            with netCDF4.Dataset(template / "DOMAIN" / "Fulldom_hires.nc", "w") as ds:
                ds.createDimension("y", 2), ds.createDimension("x", 4)
                ds.createVariable("RETDEPRTFAC", "f8", ("y", "x"))[:] = 1.0
                ds.createVariable("LKSATFAC", "f8", ("y", "x"))[:] = 1000.0
            with netCDF4.Dataset(template / "DOMAIN" / "GWBUCKPARM.nc", "w") as ds:
                ds.createDimension("BasinDim", 3)
                for key, base in (("Coeff", 0.5), ("Zmax", 50.0), ("Expon", 3.0)):
                    ds.createVariable(key, "f8", ("BasinDim",))[:] = base
            with netCDF4.Dataset(template / "DOMAIN" / "Route_Link.nc", "w") as ds:
                ds.createDimension("feature_id", 4)
                ds.createVariable("link", "i8", ("feature_id",))[:] = [101, 102, 202, 203]
                ds.createVariable("n", "f8", ("feature_id",))[:] = [0.05, 0.06, 0.07, 0.08]
            (template / "DOMAIN" / "geo_em.nc").write_text("static\n")
            (template / "namelist.hrldas").write_text(
                'START_YEAR  = 2003\nSTART_MONTH = 10\nSTART_DAY   = 01\nSTART_HOUR  = 00\nSTART_MIN   = 00\n'
                'KDAY = 1827\nRESTART_FILENAME_REQUESTED = "RESTART.2003100100_DOMAIN1"\nINDIR = "./OLD"\n')
            (template / "hydro.namelist").write_text("RESTART_FILE = 'HYDRO_RST.2003-10-01_00:00_DOMAIN1'\n")
            (template / "SOILPARM.TBL").write_text("table\n")
            for name in ("RESTART.2019100100_DOMAIN1", "HYDRO_RST.2019-10-01_00:00_DOMAIN1"):
                (template / name).write_text("restart\n")
            exe = template / "wrfhydro.exe"
            exe.write_text(FAKE_WRFHYDRO.format(python=sys.executable))
            exe.chmod(0o755)
            mpirun = tmp / "mpirun"
            mpirun.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            mpirun.chmod(0o755)
            # "down" contains "up": land cells 0-5 and 3-5, routing cells 0-7 and 4-7, buckets 0-2 and 2.
            case = {"calib_template_dir": str(template), "forcing_dir": str(tmp / "forcing"),
                    "restart_lsm": "RESTART.2019100100_DOMAIN1", "restart_hydro": "HYDRO_RST.2019-10-01_00:00_DOMAIN1",
                    "scratch_dir": str(tmp / "scratch"), "mpirun_exe": str(mpirun), "nproc": 1,
                    "stations": {
                        "down": {"feature_id": 101, "reach_ids": [101, 102, 202, 203], "cell_ids": [0, 1, 2, 3, 4, 5],
                                 "fine_cell_ids": [0, 1, 2, 3, 4, 5, 6, 7], "bucket_ids": [0, 1, 2], "downstream": []},
                        "up": {"feature_id": 202, "reach_ids": [202, 203], "cell_ids": [3, 4, 5],
                               "fine_cell_ids": [4, 5, 6, 7], "bucket_ids": [2], "downstream": ["down"]}}}
            (tmp / "case.json").write_text(json.dumps(case))
            start = {"bexp": 1.0, "smcmax": 1.0, "dksat": 1.0, "slope": 0.5, "lksatfac": 300.0, "retdeprtfac": 40.0,
                     "MannN": 1.0, "Zmax": 130.0, "Expon": 4.5, "Coeff": 0.003}
            candidate = {**start, "bexp": 1.5, "dksat": 4.0, "slope": 0.9, "lksatfac": 5000.0, "MannN": 2.0,
                         "Zmax": 200.0}
            window = {"start_year": 2019, "end_year": 2019, "start_date": "2019-10-01", "end_date": "2019-10-04"}
            request = {"station": "up", "upstream_stations": [], "parameters": {"up": candidate},
                       "default_parameters": start, "simulation_period": window,
                       "evaluation_period": {**window, "end_date": "2019-10-03"}, "run_id": 7, "tag": "round_2_c1"}
            workdir = tmp / "run" / "model_scratch" / "up_7_1"
            workdir.mkdir(parents=True)
            (workdir / "request.json").write_text(json.dumps(request))
            command = [sys.executable, "-B", str(MADR / "scripts" / "models" / "wrfhydro_command.py"),
                       "--case", str(tmp / "case.json"), "--request", str(workdir / "request.json"),
                       "--output", str(workdir / "discharge.csv"), "--workdir", str(workdir)]
            env = {**os.environ, "FAKE_WRFHYDRO_RECORD": str(tmp / "record.json")}
            done = subprocess.run(command, capture_output=True, text=True, env=env, cwd=workdir)
            self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
            record = json.loads((tmp / "record.json").read_text())
            fields = {key: np.array(value) for key, value in record["fields"].items()}
            # Namelists: the request's window and the case's restart files.
            self.assertEqual((record["kday"], record["restart"], record["hydro_restart"], record["forcing"]),
                             (4, "RESTART.2019100100_DOMAIN1", "HYDRO_RST.2019-10-01_00:00_DOMAIN1", True))
            self.assertEqual(record["tables"], ["SOILPARM.TBL"])
            # Multipliers on the station's own cells, both soil layers; "down" keeps the starting values.
            self.assertEqual(fields["bexp"].reshape(2, 6).tolist(), [[4.0, 4.0, 4.0, 6.0, 6.0, 6.0]] * 2)
            self.assertEqual(fields["dksat"].reshape(2, 6)[0].round(8).tolist(), [1e-5] * 3 + [4e-5] * 3)
            self.assertEqual(fields["smcmax"].tolist(), [0.4] * 12)
            # Values that replace the model's: land grid, routing grid, buckets.
            self.assertEqual(fields["slope"].tolist(), [0.5, 0.5, 0.5, 0.9, 0.9, 0.9])
            self.assertEqual(fields["LKSATFAC"].tolist(), [300.0] * 4 + [5000.0] * 4)
            self.assertEqual(fields["RETDEPRTFAC"].tolist(), [40.0] * 8)
            self.assertEqual(fields["Zmax"].tolist(), [130.0, 130.0, 200.0])
            self.assertEqual(fields["Coeff"].tolist(), [0.003] * 3)
            # Channel roughness multiplied on the station's own reaches.
            self.assertEqual(fields["n"].tolist(), [0.05, 0.06, 0.14, 0.16])
            # Daily means over days of UTC-5; the last day of the run is incomplete and absent.
            lines = (workdir / "discharge.csv").read_text().splitlines()
            self.assertEqual([line.split(",")[0] for line in lines[1:]], ["2019-10-01", "2019-10-02", "2019-10-03"])
            hours = [(dt_hour + 5) for dt_hour in range(24)]   # local day 1 = 05:00 on day 1 to 04:00 on day 2, UTC
            expected = sum(20.0 + (1 if hour < 24 else 2) for hour in hours) / 24
            self.assertAlmostEqual(float(lines[1].split(",")[1]), expected, places=5)
            # The run directory is removed; the copied template stays for the next evaluation.
            left = sorted(path.name for path in (tmp / "scratch").rglob("*") if path.is_dir())
            self.assertFalse([name for name in left if name.startswith("wrfhydro_run")], left)
            # An evaluation period that includes the incomplete last day is refused with a clear message.
            request["evaluation_period"] = dict(window)
            (workdir / "request.json").write_text(json.dumps(request))
            done = subprocess.run(command, capture_output=True, text=True, env=env, cwd=workdir)
            self.assertEqual(done.returncode, 1)
            self.assertIn("lacks 1 day(s) of the evaluation period, first 2019-10-04", done.stderr)


if __name__ == "__main__":
    if "--write-golden" in sys.argv:
        with tempfile.TemporaryDirectory() as folder:
            result = local_test(Path(folder) / "run", *GOLDEN_RUN)
            assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
            GOLDEN.write_text(json.dumps(fingerprint(Path(folder) / "run"), indent=2) + "\n")
            print("wrote", GOLDEN)
    else:
        unittest.main()
