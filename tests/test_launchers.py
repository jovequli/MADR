"""The launch files shipped with the package pass validation (no model, no LLM, no input files)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MADR = ROOT / "MADR"


def validate(script, *arguments, cwd=ROOT):
    return subprocess.run([sys.executable, "-B", str(script), *arguments], capture_output=True, text=True, cwd=cwd)


class Launchers(unittest.TestCase):
    def test_shipped_launch_files_validate(self):
        for name in ("MADR_run.json", "MADR_smoke_run.json", "SADR_run.json"):
            done = validate(MADR / "tools" / "run_madr.py", "--config", str(MADR / "configs" / name),
                            "--action", "validate", cwd=MADR)
            self.assertEqual(done.returncode, 0, name + done.stderr[-800:])
        done = validate(ROOT / "ablations" / "run_ablation.py", "--config",
                        str(ROOT / "ablations" / "examples" / "MADR_ablation_example.json"), "--action", "validate")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        done = validate(ROOT / "ablations" / "run_ablation.py", "--config",
                        str(ROOT / "ablations" / "examples" / "SADR_ablation_example.json"), "--action", "validate")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        done = validate(ROOT / "ablations" / "S3_single_global_agent" / "run.py", "validate")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])

    def test_model_id_can_be_set_in_the_launch_file(self):
        launch = json.loads((MADR / "configs" / "MADR_run.json").read_text())
        for profile in ("anthropic_cached", "claude_cli", "codex_cli"):
            with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
                path = Path(tmp) / "launch.json"
                path.write_text(json.dumps({**launch, "api_profile": profile, "model": "some-new-model-1",
                                            "settings_file": "../settings.json", "team_config": "../MADR_recommended.json"}))
                done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
                self.assertEqual(done.returncode, 0, profile + done.stderr[-800:])
                shown = json.loads(done.stdout)
                self.assertIn("some-new-model-1", json.dumps(shown))

    def test_candidate_reuse_is_a_checked_team_setting(self):
        team = json.loads((MADR / "configs" / "MADR_recommended.json").read_text())
        launch = json.loads((MADR / "configs" / "MADR_run.json").read_text())
        for value, accepted in ((False, True), (True, True), ("no", False)):
            with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
                (Path(tmp) / "team.json").write_text(json.dumps({**team, "reuse_identical_candidates": value}))
                path = Path(tmp) / "launch.json"
                path.write_text(json.dumps({**launch, "settings_file": "../settings.json", "team_config": "team.json"}))
                done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
                self.assertEqual(done.returncode == 0, accepted, str(value) + done.stderr[-800:])
                if accepted:
                    self.assertEqual(json.loads(done.stdout)["resolved_config"]["reuse_identical_candidates"], value)

    def test_the_initial_exploration_is_stated_by_the_team_configuration(self):
        """The shipped launch file runs the recommended configuration, which has no initial exploration."""
        launch = json.loads((MADR / "configs" / "MADR_run.json").read_text())
        self.assertNotIn("exploration", launch)
        cases = (("../MADR_recommended.json", {}, True, 0),                               # no exploration
                 ("../MADR_recommended.json", {"exploration": {"mode": "fresh"}}, False, None),
                 ("../MADR_90round.json", {"exploration": {"mode": "fresh"}}, True, 250),  # 50 samples at 5 stations
                 ("../MADR_90round.json", {}, False, None))                              # fresh or reuse must be chosen
        for team, extra, accepted, samples in cases:
            with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
                path = Path(tmp) / "launch.json"
                path.write_text(json.dumps({**launch, **extra, "settings_file": "../settings.json", "team_config": team}))
                done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
                self.assertEqual(done.returncode == 0, accepted, team + str(extra) + done.stderr[-800:])
                if accepted:
                    shown = json.loads(done.stdout)
                    self.assertEqual(shown["budget"]["exploration_information_evaluations"], samples)
                    self.assertEqual(shown["resolved_config"]["initial_exploration"]["enabled"], samples > 0)

    def test_other_models_are_sent_to_run_model(self):
        with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
            path = Path(tmp) / "launch.json"
            path.write_text(json.dumps({"schema_version": 1, "settings_file": "../settings.json",
                                        "team_config": "../wflow_example.json", "run_name": "x",
                                        "api_profile": "anthropic_cached"}))
            done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("tools/run_model.py", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
