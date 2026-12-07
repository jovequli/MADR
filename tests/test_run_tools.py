"""The two tools for a finished run: the convergence plot and the run archiver.

Both are run on the directory of a short simulated calibration. The files that only a real
VIC + Lohmann run leaves behind (routing series by round, working directories, flux cache)
are added by hand with made-up content, so that the archiver's rules for them are exercised.
"""
import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lean_pipeline import MADR, read_jsonl, run_local  # noqa: E402

sys.path.insert(0, str(MADR))
from scripts import archive_run, plot_convergence  # noqa: E402

try:
    import matplotlib  # noqa: F401
except ImportError:
    matplotlib = None


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def files_of(root):
    return {str(p.relative_to(root)): sha(p) for p in sorted(Path(root).rglob("*")) if p.is_file() and not p.is_symlink()}


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        code = function(*args)
    return code, printed.getvalue()


class RunTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.finished = Path(cls.tmp.name) / "run"
        done = run_local(cls.finished, stations="xixian,wangjiaba", pipeline="3:2:3,2:0:0,1:0:0")
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
        cls.summary = json.loads((cls.finished / "final_summary.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    # ---- convergence plot -------------------------------------------------------------
    def test_the_plotted_lines_are_the_accepted_states(self):
        data = plot_convergence.collect(self.finished)
        self.assertEqual(sorted(data), ["wangjiaba", "xixian"])
        rounds = self.summary["rounds_executed"]
        self.assertEqual({station: sorted(by_round) for station, by_round in data.items()},
                         {station: list(range(1, rounds + 1)) for station in data})
        # Independent source: the mean station NSE the run itself recorded for every round.
        for index, recorded in enumerate(self.summary["mean_nse_history"]):
            mean = sum(data[station][index + 1]["accepted"] for station in data) / len(data)
            self.assertAlmostEqual(mean, recorded, places=12)
        self.assertEqual(plot_convergence.mean_history(self.finished, data),
                         {i + 1: v for i, v in enumerate(self.summary["mean_nse_history"])})
        # Rejected candidates: every evaluated candidate whose parameters are not the accepted ones.
        for station in data:
            for round_id in range(1, rounds + 1):
                record = json.loads((self.finished / f"round_{round_id:03d}" / "results" / f"worker_{station}.json").read_text())
                candidates = record.get("mc_detail") or ([record["proposal_result"]] if record.get("proposal_result") else [])
                expected = sum(1 for c in candidates if c["params"] != record["result"]["params"])
                self.assertEqual(len(data[station][round_id]["rejected"]), expected, (station, round_id))
        self.assertTrue(any(data[s][r]["rejected"] for s in data for r in data[s]))

    def test_without_matplotlib_the_plot_is_skipped(self):
        saved = {name: sys.modules.get(name) for name in ("matplotlib", "matplotlib.pyplot")}
        sys.modules["matplotlib"] = None   # makes "import matplotlib" raise ImportError
        try:
            with self.assertLogs(plot_convergence.logger, level="WARNING"):
                self.assertIsNone(plot_convergence.plot_run(self.finished, Path(self.tmp.name) / "never.png"))
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.assertFalse((Path(self.tmp.name) / "never.png").exists())
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir(exist_ok=True)
        with self.assertLogs(plot_convergence.logger, level="WARNING"):
            code, text = quiet(plot_convergence.main, ["--run-dir", str(empty)])
        self.assertEqual(code, 1)

    @unittest.skipIf(matplotlib is None, "needs matplotlib")
    def test_the_plot_is_written_at_the_end_of_a_run_and_on_request(self):
        written = self.finished / "convergence.png"            # by scripts.run_langgraph at the end of the run
        self.assertEqual(written.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        other = Path(self.tmp.name) / "again.png"
        code, text = quiet(plot_convergence.main, ["--run-dir", str(self.finished), "--out", str(other)])
        self.assertEqual(code, 0)
        self.assertGreater(other.stat().st_size, 10_000)

    # ---- archiver ---------------------------------------------------------------------
    def copy_with_working_files(self, name):
        """A copy of the run with the files a real VIC + Lohmann run would also have left."""
        run = Path(self.tmp.name) / name
        shutil.copytree(self.finished, run)
        series = "\n".join(f"1981 1 {day} {day * 1.5:.3f}" for day in range(1, 29)) + "\n"
        for folder in ("round_002/routing_result/xixian/c1_conservative", "round_003/routing_result/xixian",
                       "round_003/center_references/routing_result/wangjiaba"):
            (run / folder).mkdir(parents=True)
            for extension in ("day", "day_mm", "month", "month_mm", "year", "year_mm", "end_of_month", "uh_s"):
                (run / folder / f"XIXIA.{extension}").write_text(series)
        for folder in ("xixian_calibration_ai/current_run/vic_result", "routing_cache/xixian/flux",
                       "model_scratch/logs", "provenance/__pycache__"):
            (run / folder).mkdir(parents=True)
            (run / folder / "file.txt").write_text("working file\n")
        (run / "round_002" / ".DS_Store").write_text("x")
        outside = Path(self.tmp.name) / f"{name}_outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("outside the run directory\n")
        os.symlink(outside, run / "link_to_outside")
        return run, outside, series

    def test_archiving_a_finished_run(self):
        run, outside, series = self.copy_with_working_files("archived")
        before = files_of(run)
        code, plan = quiet(archive_run.main, ["--run-dir", str(run)])
        self.assertEqual(code, 0)
        self.assertIn("Plan only: nothing was changed", plan)
        self.assertEqual(files_of(run), before)                                   # the default changes nothing
        for name in ("xixian_calibration_ai/", "routing_cache/", "model_scratch/", "provenance/__pycache__/"):
            self.assertIn("    " + name, plan)
        self.assertIn("symbolic link left alone: link_to_outside", plan)

        code, text = quiet(archive_run.main, ["--run-dir", str(run), "--apply"])
        self.assertEqual(code, 0, text)
        after = files_of(run)
        # Working directories, caches and derived series are gone; the daily series are gzipped with the same content.
        for name in ("xixian_calibration_ai", "routing_cache", "model_scratch", "provenance/__pycache__", "round_002/.DS_Store"):
            self.assertFalse((run / name).exists(), name)
        routing = sorted(name for name in after if "routing_result" in name)
        self.assertEqual(len(routing), 9)                                         # 3 folders x (.day.gz, .day_mm.gz, .uh_s)
        self.assertEqual({name.rsplit("XIXIA.", 1)[1] for name in routing}, {"day.gz", "day_mm.gz", "uh_s"})
        with gzip.open(run / "round_003/routing_result/xixian/XIXIA.day.gz", "rt") as stream:
            self.assertEqual(stream.read(), series)
        # The checkpoint database is replaced by a compact compressed copy that still opens.
        self.assertFalse((run / "langgraph_checkpoints.db").exists())
        compact = Path(self.tmp.name) / "compact.db"
        with gzip.open(run / "langgraph_checkpoints.vacuum.db.gz") as source:
            compact.write_bytes(source.read())
        connection = sqlite3.connect(compact)
        try:
            self.assertGreater(connection.execute("select count(*) from checkpoints").fetchone()[0], 0)
        finally:
            connection.close()
        # Everything else is byte for byte what the run wrote.
        def touched(name):
            return (name.startswith(("xixian_calibration_ai/", "routing_cache/", "model_scratch/", "langgraph_checkpoints"))
                    or "/routing_result/" in name or "/__pycache__/" in name or name.endswith(".DS_Store"))
        kept = {name: digest for name, digest in before.items() if not touched(name)}
        self.assertGreater(len(kept), 100)
        for name in ("llm_calls.jsonl", "final_summary.json", "run_manifest.json", "xixian_ledger.jsonl",
                     "round_002/results/worker_xixian.json", "provenance/config.json",
                     "provenance/scripts/routing_cache.py"):      # a kept file that is merely named like a cache
            self.assertIn(name, kept)
        self.assertEqual({name: after.get(name) for name in kept}, kept)
        self.assertEqual(set(after) - set(kept) - set(routing),
                         {"RETENTION.md", "SHA256SUMS", "langgraph_checkpoints.vacuum.db.gz"})
        # The checksum file lists every remaining file, and nothing outside the run was touched.
        listed = dict(reversed(line.split("  ", 1)) for line in (run / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(listed, {name: digest for name, digest in after.items() if name != "SHA256SUMS"})
        self.assertTrue((run / "link_to_outside").is_symlink())
        self.assertEqual((outside / "keep.txt").read_text(), "outside the run directory\n")
        self.assertIn("Size after:", (run / "RETENTION.md").read_text())
        self.assertLess(sum(p.stat().st_size for p in run.rglob("*") if p.is_file()), 0.5 * sum(
            p.stat().st_size for p in self.finished.rglob("*") if p.is_file()))
        # The plot and the token summary still read the archived directory.
        self.assertEqual(plot_convergence.collect(run), plot_convergence.collect(self.finished))
        sys.path.insert(0, str(MADR / "tools"))
        import summarize_token_usage
        _, _ = quiet(summarize_token_usage.main, [str(run)])

    def test_options_and_refusals(self):
        run, _, _ = self.copy_with_working_files("options")
        code, text = quiet(archive_run.main, ["--run-dir", str(run), "--apply", "--keep-checkpoints", "--keep-aggregates"])
        self.assertEqual(code, 0, text)
        self.assertTrue((run / "langgraph_checkpoints.db").exists())
        self.assertTrue((run / "round_003/routing_result/xixian/XIXIA.month").exists())
        self.assertTrue((run / "round_003/routing_result/xixian/XIXIA.day.gz").exists())

        # Not a run directory; a run that has not finished; a run whose audit is incomplete.
        code, text = quiet(archive_run.main, ["--run-dir", str(Path(self.tmp.name)), "--apply"])
        self.assertEqual(code, 2)
        self.assertIn("no run_manifest.json", text)
        for name, change, reason in (
                ("unfinished", lambda r: (r / "final_summary.json").unlink(), "has not finished"),
                ("incomplete", lambda r: (r / "final_summary.json").write_text(json.dumps(
                    {**self.summary, "audit_complete": False})), "does not say audit_complete")):
            run, _, _ = self.copy_with_working_files(name)
            change(run)
            before = files_of(run)
            code, text = quiet(archive_run.main, ["--run-dir", str(run), "--apply"])
            self.assertEqual(code, 3)
            self.assertIn(reason, text)
            self.assertEqual(files_of(run), before)
            code, text = quiet(archive_run.main, ["--run-dir", str(run), "--apply", "--force"])
            self.assertEqual(code, 0, text)
            self.assertFalse((run / "xixian_calibration_ai").exists())
        # Without the record of the LLM calls the checkpoint database is the only one: it stays.
        run, _, _ = self.copy_with_working_files("no_calls")
        (run / "llm_calls.jsonl").unlink()
        code, text = quiet(archive_run.main, ["--run-dir", str(run), "--apply"])
        self.assertEqual(code, 0, text)
        self.assertIn("KEPT: llm_calls.jsonl is missing or empty", text)
        self.assertTrue((run / "langgraph_checkpoints.db").exists())


if __name__ == "__main__":
    unittest.main()
