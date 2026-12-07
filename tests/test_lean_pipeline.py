"""End-to-end checks of the calibration pipeline with simulated hydrology and a fake CLI.

They run the real graph (exploration, three phases, multi-candidate rounds,
acceptance, Leader review, final confirmation) and then read what was actually
sent to the model. Run from the repository root:

    python -m unittest discover -s tests -v
"""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MADR = ROOT / "MADR"
FAKE = Path(__file__).resolve().parent / "fake_cli"
sys.path.insert(0, str(MADR))

# Code-generated judgements that must never reach an agent: labels, diagnoses,
# suggested directions, stagnation counters and the weighted composite score.
FORBIDDEN = (
    "code_diagnostic_hypotheses", "Diag hints", "Diagnosis:", "previous_diagnosis",
    "current_reference_diagnosis", "improvement_trend", "rounds_without_improvement",
    "stagnation", "is_stagnant", "stagnant", "global_trend_heuristic", "cross_station_hypotheses",
    "timing_status", "recession_status", "responsibility", "VIC priority", "Routing priority",
    "good direction", "historical_rule_fallback", "J_total", "J_weights", "consistency_weight",
)
# worker_state and rule_worker_strategy are SADR's code Worker (see TestSADR).
REMOVED_MODULES = ("rule_diagnostics", "cross_station_rules", "historical_policy", "worker_diagnostics",
                   "leader_coordinator", "diagnostic_evidence")


def run_local(out, *extra, env=None, stations="all", pipeline="3:2:3,3:2:3,2:0:0"):
    command = [sys.executable, "-B", str(MADR / "tools" / "local_test.py"), "--out", str(out),
               "--profile", "claude_cli", "--cli-binary", str(FAKE / "claude"),
               "--stations", stations, "--pipeline", pipeline, "--retry-delay", "0", *extra]
    environment = {**os.environ, **(env or {})}
    environment.setdefault("CODEX_HOME", str(Path(out).parent / "codex_home"))
    environment.setdefault("CLAUDE_CODE_OAUTH_TOKEN", "fake-token-for-tests")
    return subprocess.run(command, capture_output=True, text=True, env=environment, cwd=MADR)


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


class LeanPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "run"
        cls.done = run_local(cls.out)
        cls.requests = ([r for r in read_jsonl(cls.out / "llm_calls.jsonl") if r["event"] == "request"]
                        if (cls.out / "llm_calls.jsonl").is_file() else [])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_run_passes_every_check(self):
        self.assertEqual(self.done.returncode, 0, self.done.stdout[-3000:] + self.done.stderr[-3000:])
        self.assertIn("RESULT: PASS", self.done.stdout)

    def test_no_code_generated_judgement_reaches_an_agent(self):
        self.assertGreater(len(self.requests), 40)
        for request in self.requests:
            text = request["system"] + "\n" + "\n".join(m["content"] for m in request["messages"])
            for word in FORBIDDEN:
                self.assertNotIn(word, text, f"{word!r} in a request of {request['agent_id']}")

    def test_agents_still_receive_measurements(self):
        leader = next(r for r in self.requests if "leader" in r["agent_id"] and '"round_id":3' in r["messages"][0]["content"])
        worker = next(r for r in self.requests if "worker" in r["agent_id"])
        leader_text, worker_text = leader["messages"][0]["content"], worker["messages"][0]["content"]
        for key in ('"NSE"', '"PBIAS"', '"peak_ratio"', '"lowflow_ratio"', '"recession_k_ratio"',
                    "historical_best_observed_NSE", "nse_delta", "mean_NSE", "outlet_NSE"):
            self.assertIn(key, leader_text)
        for key in ('"NSE"', '"PBIAS"', "historical_best_observed_NSE", "## exploration", "## history",
                    "samples with the highest NSE, each as NSE |"):
            self.assertIn(key, worker_text)
        # The history table keeps one basin-wide value for every round: the plain mean NSE.
        table = leader_text.split("## history\n", 1)[1]
        self.assertIn("R|mean_NSE|", table)

    def test_removed_mechanisms_are_gone(self):
        for name in REMOVED_MODULES:
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module("scripts." + name)
        config = json.loads((MADR / "configs" / "MADR_90round.json").read_text())
        for key in ("diagnostic_protocol", "objective_weights"):
            self.assertNotIn(key, config)
        self.assertEqual(config["method"], "MADR")

    def test_final_summary_uses_mean_nse(self):
        summary = json.loads((self.out / "final_summary.json").read_text())
        self.assertTrue(summary["audit_complete"])
        self.assertNotIn("online_best_global_j_total", summary)
        self.assertIsInstance(summary["best_mean_nse"], float)

    def test_the_token_summary_counts_cli_usage_and_the_harness_overhead(self):
        """tools/summarize_token_usage.py on a run made through a CLI: its usage records and the measured overhead."""
        sys.path.insert(0, str(MADR / "tools"))
        import contextlib
        import io
        import summarize_token_usage
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            result = summarize_token_usage.main([str(self.out)])
        run = next(iter(result["runs"].values()))
        attempts = [a for a in run["attempts"] if a["usage"] is not None]
        self.assertGreater(len(attempts), 40)
        self.assertEqual({a["provider"] for a in attempts}, {"claude_cli"})
        self.assertEqual(run["totals"]["usage_unknown_attempts"], 0)
        probe = json.loads((self.out / "provenance" / "cli_harness_overhead.json").read_text())["models"]
        (key, item), = run["cli_harness_overhead"]["models"].items()
        per_call = probe[key]["harness_overhead_input_tokens_upper_bound"]
        self.assertEqual(item["input_tokens_per_call_upper_bound"], per_call)
        self.assertEqual(item["attempts_with_reported_input"], len(attempts))
        self.assertEqual(item["estimated_harness_input_tokens"], per_call * len(attempts))
        self.assertEqual(item["reported_input_tokens"], run["totals"]["known_token_sums"]["input_tokens"])
        self.assertIn("CLI harness overhead (" + key + ")", printed.getvalue())


class HoldCenterFallback(unittest.TestCase):
    def test_failed_calls_hold_the_accepted_center(self):
        for mode, kind in (("error", "transport"), ("garbage", "parse")):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "run"
                done = run_local(out, "--cli-env-passthrough", "FAKE_CLI_MODE", env={"FAKE_CLI_MODE": mode},
                                 stations="xixian,wangjiaba", pipeline="2:2:2,2:1:2,2:0:0")
                self.assertIn("all scheduled rounds executed", done.stdout, done.stdout[-2000:] + done.stderr[-2000:])
                summary = json.loads((out / "final_summary.json").read_text())
                self.assertTrue(summary["audit_complete"])
                from scripts.recovery_accounting import summarize_recovery
                recovery = summarize_recovery(out)
                self.assertTrue(recovery["degraded"])
                self.assertEqual(set(recovery["failure_kind_counts"]), {kind})
                self.assertEqual(set(recovery["replacement_source_counts"]) - {"hold_center", "neutral_fallback"}, set())
                # No proposal was ever usable, so every station still has its initial parameters.
                config = json.loads(Path(str(out) + "_team.json").read_text())
                for worker in config["workers"]:
                    rows = read_jsonl(out / f"{worker['subbasin_id']}_ledger.jsonl")
                    self.assertTrue(all(row["params"] == rows[0]["params"] for row in rows))


if __name__ == "__main__":
    unittest.main()
