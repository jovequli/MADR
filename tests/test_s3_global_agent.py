"""Offline run of the single global-agent comparison (S3) with simulated hydrology.

The real entry needs Linux, VIC and prepared inputs. This test drives the same
`execute` loop with the simulate executor and the fake CLI, so the request,
validation, hold-on-failure and summary paths are exercised without a model.
"""
import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MADR = ROOT / "MADR"
FAKE = Path(__file__).resolve().parent / "fake_cli"
sys.path.insert(0, str(MADR / "tools"))
sys.path.insert(0, str(MADR))


def load_s3():
    spec = importlib.util.spec_from_file_location("s3_run", ROOT / "ablations" / "S3_single_global_agent" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def simulated_config(s3, out, evaluations=5):
    from linux_common import expected_provider_profile
    source = json.loads((MADR / "configs" / "MADR_90round.json").read_text())
    cfg = {key: copy.deepcopy(source[key]) for key in s3.PHYSICAL_FIELDS}
    keep = ("xixian", "wangjiaba")
    cfg["workers"] = [w for w in cfg["workers"] if w["subbasin_id"] in keep]
    for worker in cfg["workers"]:
        worker["neighbors_downstream"] = [d for d in worker.get("neighbors_downstream", []) if d in keep]
        worker["is_outlet"] = not worker["neighbors_downstream"]
        code = worker.get("station_code", worker["subbasin_id"])
        template = Path(out).parent / "inputs" / code / "rout_template"
        template.mkdir(parents=True, exist_ok=True)
        (template / f"{code}_direc.txt").write_text("placeholder for simulate mode\n")
        soil = template.parent / "soil_base"
        soil.write_text("placeholder for simulate mode\n")
        worker.update(rout_template_dir=str(template), soil_base=str(soil))
    cfg["outlet_subbasin_id"] = "wangjiaba"
    profile = expected_provider_profile("claude_cli")
    profile["extra_params"]["cli_binary"] = str(FAKE / "claude")
    policy = s3.validate_policy(source["llm_failure_policy"])
    policy["retry_delay_sec"] = 0
    cfg.update(protocol=s3.PROTOCOL, run_name="s3_offline", global_evaluations=evaluations, history_window=3,
               random_seed=1, llm_failure_policy=policy, agent=profile, output_root=str(out))
    return cfg


def simulate_executor(s3, cfg):
    executor = s3.VICExecutor("simulate")
    executor.configure_runtime_audit(cfg["output_root"], enabled=True, retain_candidates=True,
                                     center_reference_cache=False)
    return executor


class SingleGlobalAgent(unittest.TestCase):
    def run_once(self, mode=None):
        s3 = load_s3()
        with tempfile.TemporaryDirectory() as tmp:
            previous = {k: os.environ.get(k) for k in ("FAKE_CLI_MODE", "CODEX_HOME", "CLAUDE_CODE_OAUTH_TOKEN")}
            os.environ["CODEX_HOME"] = str(Path(tmp) / "codex_home")
            os.environ.setdefault("CLAUDE_CODE_OAUTH_TOKEN", "fake-token-for-tests")
            if mode:
                os.environ["FAKE_CLI_MODE"] = mode
            try:
                cfg = simulated_config(s3, Path(tmp) / "results")
                if mode:
                    cfg["agent"]["extra_params"]["cli_env_passthrough"] = ["FAKE_CLI_MODE"]
                summary = s3.execute(cfg, simulate_executor(s3, cfg), s3.make_client(cfg))
                rows = [json.loads(line) for line in (Path(tmp) / "results" / "evaluations.jsonl").read_text().splitlines()]
            finally:
                for key, value in previous.items():
                    os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        return summary, rows

    def test_proposals_are_evaluated(self):
        summary, rows = self.run_once()
        self.assertTrue(summary["audit_complete"])
        self.assertFalse(summary["degraded"])
        self.assertEqual(summary["evaluations_completed"], 5)
        self.assertEqual(summary["recorded_global_agent_calls"], 4)
        self.assertEqual([row["proposal_source"] for row in rows], ["initial_default"] + ["global_agent"] * 4)
        self.assertIsInstance(summary["best_mean_nse"], float)

    def test_failed_calls_repeat_a_known_vector(self):
        summary, rows = self.run_once("garbage")
        self.assertTrue(summary["degraded"])
        self.assertEqual([row["proposal_source"] for row in rows], ["initial_default"] + ["neutral_failure_repeat"] * 4)
        self.assertTrue(all(row["parameters"] == rows[0]["parameters"] for row in rows))


if __name__ == "__main__":
    unittest.main()
