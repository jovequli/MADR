"""Auxiliary information: the optional components of MADR/scripts/auxiliary.

- All off is the core loop. That is covered elsewhere: the request fingerprint in
  test_models.py and the list of words that must not reach an agent in test_lean_pipeline.py.
- A-F on: the requests equal those of the manuscript version of MADR, whose fingerprint
  tests/make_manuscript_golden.py recorded from that code.
- One component on: only its own material appears, and the rest is still archived.
- G and H (coverage): their counts equal a count made from other files of the same run.
- K (network effects): the two parts add up to each station's NSE change and to the
  change of the mean NSE. L (assessment memory): the Leader gets back what it returned.
- Configuration, launch files and the effort override.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_manuscript_golden import GOLDEN, fingerprint, read_jsonl, run_lean  # noqa: E402
from test_launchers import MADR, validate  # noqa: E402

sys.path.insert(0, str(MADR))
sys.path.insert(0, str(MADR / "tools"))

# What each component puts into a request: (in the Leader's requests, in the Workers' requests).
MARKS = {
    "A": (('"improvement_trend"', '"is_stagnant"', "After 3+ stagnant rounds"),
          ("If stagnant 3+ rounds",)),
    "F": (("good direction (association hypothesis)",), ("good direction (association hypothesis)",)),
    "B": (("Diagnosis: ", "Reasoning: ", '"timing_status"', "## Interpret the supplied diagnostics"),
          ("## current_reference_diagnosis", "diagnosis bound to the current measured proposal reference",
           '"previous_diagnostic_evaluation"')),
    "C": (("Diag hints: ", "Code suggestions may be accepted, rejected or revised."), ()),
    "D": (("## cross_station_hypotheses",), ()),
    "E": (('"J_total"', '"J_weights"', "R|J|", "Use the configured global score and station NSE;"), ()),
    "H": (('"direction_columns"', '"NSE_gain_alone"'), ('"direction_columns"', '"NSE_gain_alone"')),
    "I": (("ask for the same direction again, with a larger step",),
          ("test the same direction again, with a larger step",)),
    "M": (('"rounds_without_improvement_scope"', "After 3 or more rounds without improvement at a station"),
          ("After 3 or more rounds without improvement, consider",)),
    "R": (("the samples with the highest NSE at each station",), ("samples with the highest NSE, each as NSE |",)),
}


def texts(out):
    """(all Leader request text, all Worker request text) of a run."""
    rows = [r for r in read_jsonl(Path(out) / "llm_calls.jsonl") if r["event"] == "request"]
    join = lambda who: "\n".join(r["system"] + "\n" + "\n".join(m["content"] for m in r["messages"])
                                 for r in rows if who in r["agent_id"])
    return join("leader"), join("worker")


class Components(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.runs = {}
        for letters in ("ABCDEF", "AF", "C", "ADEF", "A", "AFHI", "FHIM", "HIMR"):
            out = Path(cls.tmp.name) / letters
            done = run_lean(out, letters)
            assert done.returncode == 0, letters + done.stdout[-2000:] + done.stderr[-2000:]
            cls.runs[letters] = out

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_components_reproduce_the_manuscript_requests(self):
        recorded = json.loads(GOLDEN.read_text())
        found = fingerprint(self.runs["ABCDEF"])
        self.assertEqual(found, {key: recorded[key] for key in found})

    def test_a_component_shows_only_its_own_material(self):
        for letters, out in self.runs.items():
            leader, worker = texts(out)
            for letter, (in_leader, in_worker) in MARKS.items():
                for mark in in_leader:
                    self.assertEqual(mark in leader, letter in letters, f"{letters}: {mark!r} in Leader requests")
                for mark in in_worker:
                    self.assertEqual(mark in worker, letter in letters, f"{letters}: {mark!r} in Worker requests")

    def test_a_cross_station_hypothesis_needs_its_source_component(self):
        full, _ = texts(self.runs["ABCDEF"])
        without_rules, _ = texts(self.runs["ADEF"])
        # A parameter cluster is built from the rule hints of several headwaters.
        self.assertIn("Multiple headwaters", full)
        self.assertNotIn("Multiple headwaters", without_rules)
        self.assertIn('"global_trend_heuristic"', without_rules)
        for word in ("Diag hints", "Diagnosis:", "current_reference_diagnosis"):
            self.assertNotIn(word, without_rules)

    def test_hidden_material_is_still_archived(self):
        out = self.runs["AF"]
        manifest = json.loads((out / "run_manifest.json").read_text())
        self.assertEqual(manifest["auxiliary_information"]["letters"], "AF")
        hints = 0
        for path in sorted(out.glob("round_*/process_trace/round_context.json")):
            row = json.loads(path.read_text())
            self.assertIn("J_total", row["auxiliary"])
            self.assertIn("insights", row["auxiliary"]["coordination_result"])
            for report in row["station_reports"]:
                record = report["auxiliary"]
                self.assertIn("stagnation_count", record["ledger_summary"])
                hints += len(record["diagnosis"]["recommendations"])
        self.assertGreater(hints, 0, "the rule table gave no hint in the whole run")
        # The form of the exploration summary that was not sent is archived next to the one that was.
        forms = json.loads((out / "exploration_summary_forms.json").read_text())
        self.assertEqual(sorted(forms), ["directions", "sent_to_agents", "top_samples"])
        self.assertEqual(forms["sent_to_agents"], "directions")
        self.assertIn("samples with the highest NSE, each as NSE |", forms["top_samples"])
        leader, worker = texts(out)
        self.assertNotIn("samples with the highest NSE", leader + worker)

    def test_coverage_counts_equal_a_count_from_other_files(self):
        """The archived coverage record against the result and acceptance files, which it does not read."""
        COLUMNS = ("rounds_tried", "rounds_accepted", "NSE_gain_of_accepted_moves",
                   "lowest_value_evaluated", "highest_value_evaluated")
        for letters in ("A", "AF"):                        # without and with the initial exploration
            out = self.runs[letters]
            expected, last = {}, 0
            for folder in sorted(out.glob("round_[0-9]*")):
                number = int(folder.name.split("_")[1])
                context = folder / "process_trace" / "round_context.json"
                if not context.is_file():
                    continue
                last = number
                for path in sorted((folder / "results").glob("worker_*.json")):
                    saved = json.loads(path.read_text())
                    station = saved["subbasin_id"]
                    table = expected.setdefault(station, {})
                    decision = json.loads((folder / "center_references" / f"{station}_acceptance.json").read_text())
                    candidate = decision["candidate"]
                    reference = candidate.get("center_reference") or {}
                    center = reference.get("params")
                    tried = [row["params"] for row in saved.get("mc_detail") or []] or [candidate["params"]]
                    for values in tried + ([center] if center else []):
                        for name, value in values.items():
                            row = table.setdefault(name, [0, 0, 0.0, value, value])
                            row[3], row[4] = min(row[3], value), max(row[4], value)
                    if not center:
                        continue
                    for name in {n for values in tried for n in values if values[n] != center[n]}:
                        table[name][0] += 1
                    if decision["accepted"]:
                        for name in [n for n in center if candidate["params"][n] != center[n]]:
                            table[name][1] += 1
                            table[name][2] += candidate["metrics"]["NSE"] - reference["metrics"]["NSE"]
                archived = {report["subbasin_id"]: report["auxiliary"]["coverage"]
                            for report in json.loads(context.read_text())["station_reports"]}
                for station, table in expected.items():
                    record = archived[station]
                    self.assertEqual(record["through_round_id"], number)
                    self.assertEqual({name: [round(v, 4) if i == 2 else v for i, v in enumerate(row)]
                                      for name, row in table.items()},
                                     {name: [entry[column] for column in COLUMNS]
                                      for name, entry in record["parameters"].items()}, f"{letters} {station} round {number}")
            self.assertGreater(last, 8)
            self.assertTrue(any(row[1] for table in expected.values() for row in table.values()), "no accepted move")

    def test_the_step_rule_is_a_section_of_its_own(self):
        leader, worker = texts(self.runs["AFHI"])
        self.assertNotIn("ask for the same direction", worker)
        self.assertNotIn("test the same direction again", leader)
        # The rule is a section of its own between the model file's text and the output contract.
        self.assertRegex(leader, r"\n\n## Search and review rules\nAfter an accepted change[^\n]*\n\n## Output contract")
        self.assertRegex(worker, r"\n\n## Search and review rules\nAfter an accepted change[^\n]*\n\n## Output contract")
        for letters in ("A", "AF"):                        # without the step rule: no rule section
            self.assertNotIn("## Search and review rules", "".join(texts(self.runs[letters])))

    def test_direction_counts_equal_a_count_from_other_files(self):
        """coverage_directions against the result and acceptance files, which it does not read."""
        from scripts.auxiliary.coverage import DIRECTION_COLUMNS
        for letters in ("AFHI", "A"):                      # shown, and archived only
            out = self.runs[letters]
            expected, checked = {}, 0
            for folder in sorted(out.glob("round_[0-9]*")):
                context = folder / "process_trace" / "round_context.json"
                if not context.is_file():
                    continue
                for path in sorted((folder / "results").glob("worker_*.json")):
                    saved = json.loads(path.read_text())
                    station = saved["subbasin_id"]
                    table = expected.setdefault(station, {})
                    decision = json.loads((folder / "center_references" / f"{station}_acceptance.json").read_text())
                    candidate = decision["candidate"]
                    reference = candidate.get("center_reference") or {}
                    center = reference.get("params")
                    if not center:
                        continue
                    way = lambda name, values: ("decrease" if values[name] < center[name] else "increase")
                    tried = [row["params"] for row in saved.get("mc_detail") or []] or [candidate["params"]]
                    for name, direction in {(n, way(n, v)) for v in tried for n in v if v[n] != center[n]}:
                        table.setdefault((name, direction), [0, 0, 0.0])[0] += 1
                    if decision["accepted"]:
                        moved = [n for n in center if candidate["params"][n] != center[n]]
                        for name in moved:
                            row = table.setdefault((name, way(name, candidate["params"])), [0, 0, 0.0])
                            row[1] += 1
                            if len(moved) == 1:
                                row[2] += candidate["metrics"]["NSE"] - reference["metrics"]["NSE"]
                archived = {report["subbasin_id"]: report["auxiliary"]["coverage"]["parameters"]
                            for report in json.loads(context.read_text())["station_reports"]}
                for station, parameters in archived.items():
                    for name, entry in parameters.items():
                        for direction in ("decrease", "increase"):
                            row = expected.get(station, {}).get((name, direction), [0, 0, 0.0])
                            self.assertEqual([entry[direction][c] for c in DIRECTION_COLUMNS],
                                             [row[0], row[1], round(row[2], 4)],
                                             f"{letters} {station} {name} {direction} {folder.name}")
                            checked += 1
                        self.assertEqual(entry["rounds_tried"] >= max(entry[d]["rounds_tried"] for d in ("decrease", "increase")), True)
            self.assertGreater(checked, 500)
            self.assertTrue(any(row[1] for table in expected.values() for row in table.values()), "no accepted move")

    def test_directions_are_shown_for_the_parameters_that_may_change(self):
        out = self.runs["AFHI"]
        rows = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "request"]
        reviews = self.leader_requests("AFHI")
        self.assertNotIn("## parameter_coverage", reviews[max(reviews)]["messages"][-1]["content"], "terminal review")
        seen = 0
        for row in rows:
            text, context = row["messages"][-1]["content"], row["context"]
            if "## parameter_coverage\n" not in text:
                continue
            legend, _, table = text.split("## parameter_coverage\n")[1].split("\n\n## ")[0].partition("\n")
            table = json.loads(table)
            self.assertEqual(table["direction_columns"], ["rounds_tried", "rounds_accepted", "NSE_gain_alone"])
            leader = "leader" in row["agent_id"]
            number = context["round_id"] if leader else context["round_id"] - 1
            self.assertIn(f"through round {number},", legend)
            if number < 1:
                continue
            reports = json.loads((out / f"round_{number:03d}" / "process_trace" / "round_context.json").read_text())["station_reports"]
            archived = {r["subbasin_id"]: r["auxiliary"]["coverage"]["parameters"] for r in reports}
            shown = table["stations"] if leader else {context["subbasin_id"]: table["parameters"]}
            for station, parameters in shown.items():
                for name, entry in parameters.items():
                    record = archived[station][name]
                    self.assertEqual(entry, {**{d: [record[d][c] for c in table["direction_columns"]]
                                                for d in ("decrease", "increase")},
                                             "range": [record["lowest_value_evaluated"], record["highest_value_evaluated"]]})
                    seen += 1
        self.assertGreater(seen, 300)

    def leader_requests(self, letters):
        return {r["context"]["round_id"]: r for r in read_jsonl(self.runs[letters] / "llm_calls.jsonl")
                if r["event"] == "request" and "leader" in r["agent_id"]}

    def test_stagnation_count_is_the_count_of_stagnation_without_the_labels(self):
        """stagnation_count against stagnation: the same numbers, no trend label and no stagnation mark."""
        counts = {}
        for letters in ("AFHI", "FHIM"):
            leader, _ = texts(self.runs[letters])
            self.assertIn('"rounds_without_improvement"', leader)
            rows = {}
            for number, request in self.leader_requests(letters).items():
                state = json.loads(request["messages"][-1]["content"].split("## state\n")[1].split("\n\n## ")[0])
                rows[number] = {name: row.get("rounds_without_improvement") for name, row in state["stations"].items()}
                for row in state["stations"].values():
                    self.assertEqual("improvement_trend" in row, letters == "AFHI")
                    self.assertEqual("is_stagnant" in row.get("round_summary", {}), letters == "AFHI")
            counts[letters] = rows
        # The stub's replies do not depend on the wording, so the two runs follow one trajectory.
        self.assertEqual(counts["AFHI"], counts["FHIM"])
        self.assertTrue(any(value for rows in counts["FHIM"].values() for value in rows.values()))

    def test_the_exploration_samples_are_the_best_ones_with_their_values(self):
        """exploration_samples: measured rows, best first, in the order of the model file; a Worker gets its own line."""
        from scripts.metric_evidence import exploration_top_samples, station_statistics, TOP_SAMPLES
        results = {"up": {"all_results": [{"nse": 0.1 * i, "params": {"b": i, "a": 10 - i, "fixed": 3}} for i in range(12)]
                          + [{"nse": 9, "ok": False, "params": {"a": 0, "b": 0, "fixed": 3}}]},
                   "down": {"all_results": []}}
        text = exploration_top_samples(results, order=("a", "b", "fixed"))
        line = station_statistics(text, "up")
        self.assertTrue(line.startswith("up: valid=12, NSE range=[0,1.1]; the 10 samples with the highest NSE, "
                                        "each as NSE | a, b: 1.1 | -1, 11; 1 | 0, 10; "), line)
        self.assertEqual(len(line.split(": ", 2)[2].split("; ")), TOP_SAMPLES)
        self.assertNotIn("fixed", line)
        self.assertEqual(station_statistics(text, "down"), "down: no valid exploration scores")
        out = self.runs["HIMR"]
        forms = json.loads((out / "exploration_summary_forms.json").read_text())
        self.assertEqual(forms["sent_to_agents"], "top_samples")
        first = self.leader_requests("HIMR")[1]["messages"][-1]["content"]
        self.assertIn(forms["top_samples"], first)
        best = json.loads((out / "initial_exploration.json").read_text())
        for name, entry in best.items():
            row = station_statistics(forms["top_samples"], name)
            scores = [float(part.split(" | ")[0]) for part in row.split(": ", 2)[2].split("; ")]
            self.assertEqual(scores, sorted(scores, reverse=True))
            self.assertAlmostEqual(scores[0], entry["best_nse"], places=3)
        self.assertEqual(json.loads((self.runs["AF"] / "exploration_summary_forms.json").read_text())["sent_to_agents"],
                         "directions")

    def test_the_exploration_is_optional_and_reaches_the_agents_in_two_forms(self):
        from scripts import auxiliary, prompt_source
        base = {"initial_exploration": {"enabled": True, "n_near": 1, "n_random": 2}}
        with_form = lambda letters, enabled=True: {"initial_exploration": {**base["initial_exploration"], "enabled": enabled},
                                                   "auxiliary_information": {"components": letters}}
        self.assertEqual(auxiliary.check_exploration(with_form("HIMR")), "exploration_samples")
        self.assertEqual(auxiliary.check_exploration(with_form("AF")), "exploration_directions")
        self.assertIsNone(auxiliary.check_exploration(with_form("HIM", enabled=False)))
        self.assertIsNone(auxiliary.check_exploration({}))
        # A dry run calls no LLM: the run that only makes the samples needs no form.
        self.assertIsNone(auxiliary.check_exploration(with_form("HIM"), dry_run=True))
        for config, word in ((with_form("HIM"), "would receive nothing"), (base, "would receive nothing"),
                             (with_form("HIMR", enabled=False), "exploration_samples shows the initial exploration"),
                             (with_form("F", enabled=False), "exploration_directions shows the initial exploration")):
            with self.assertRaises(ValueError) as refused:
                auxiliary.check_exploration(config)
            self.assertIn(word, str(refused.exception))
        with self.assertRaises(ValueError):
            auxiliary.parse(with_form("FR"))
        # An arm that leaves the exploration out of a reference run leaves its form out as well.
        reference = with_form("AFH")
        self.assertEqual(auxiliary.drop_exploration_forms(reference), ["exploration_directions"])
        self.assertEqual(reference["auxiliary_information"]["components"], ["stagnation", "coverage_directions"])
        self.assertEqual(auxiliary.drop_exploration_forms({"auxiliary_information": {"components": "HIM"}}), [])
        # Sentences about the exploration stand between markers and are sent only with it.
        text = "a<!-- IF exploration --> and b<!-- END IF --> c.<!-- IF exploration --> d.<!-- END IF -->"
        self.assertEqual(prompt_source.resolve_stages(text, {"exploration": True}), "a and b c. d.")
        self.assertEqual(prompt_source.resolve_stages(text, {"exploration": False}), "a c.")
        for broken in ("a<!-- IF exploration --> b", "a<!-- END IF --> b", "<!-- IF other -->b<!-- END IF -->"):
            with self.assertRaises(ValueError):
                prompt_source.resolve_stages(broken, {"exploration": True})
        sentences = ("Exploration contrasts are associations.", "and exploration contrasts are hypotheses",
                     "the initial exploration samples are not counted")
        for letters, out in self.runs.items():
            explored = "F" in letters or "R" in letters
            manifest = json.loads((out / "run_manifest.json").read_text())["initial_exploration"]
            form = "exploration_directions" if "F" in letters else "exploration_samples" if "R" in letters else None
            self.assertEqual(manifest, {"enabled": explored, "shown_to_agents_as": form}, letters)
            self.assertEqual((out / "exploration_bundle.json").is_file(), explored, letters)
            self.assertEqual((out / "exploration_summary_forms.json").is_file(), explored, letters)
            leader, worker = texts(out)
            if not explored:
                self.assertNotIn("xploration", leader + worker, letters)
                continue
            self.assertIn(sentences[0], leader, letters)
            self.assertIn(sentences[1], worker, letters)
            if "H" in letters:
                self.assertIn(sentences[2], leader, letters)
                self.assertIn(sentences[2], worker, letters)
            self.assertNotIn("<!--", leader + worker, letters)

    def test_the_start_up_overhead_call_is_repeated_after_a_transport_error(self):
        from scripts import graph_nodes
        from scripts.llm_cli import CLITransportError
        calls = []

        def measure(provider, model, max_tokens, timeout, options):
            calls.append(model)
            if len(calls) < 3:
                raise CLITransportError("stream disconnected before completion")
            return {"input_tokens": 7}

        agent = {"provider": "codex_cli", "model": "m"}
        report = graph_nodes._measure_overhead_with_retry(measure, agent, {}, attempts=3, delay=0)
        self.assertEqual((len(calls), report["input_tokens"], len(report["transport_errors_before_success"])), (3, 7, 2))
        calls.clear()
        with self.assertRaises(CLITransportError):
            graph_nodes._measure_overhead_with_retry(measure, agent, {}, attempts=2, delay=0)



class Configuration(unittest.TestCase):
    def setUp(self):
        from scripts import auxiliary
        self.aux = auxiliary
        self.addCleanup(auxiliary.reset)

    def test_components_are_named_or_lettered(self):
        parse = lambda value: self.aux.parse({"auxiliary_information": {"components": value}})[0]
        self.assertEqual(self.aux.parse({})[0], frozenset())
        self.assertEqual(parse("AF"), {"stagnation", "exploration_directions"})
        self.assertEqual(parse("A+F"), parse(["stagnation", "F"]))
        self.assertEqual(parse(""), frozenset())
        self.assertEqual(parse("abcdef"), set(self.aux.MANUSCRIPT))
        self.assertEqual(parse("abcdefhi"), set(self.aux.NAMES[:8]))
        self.assertEqual(parse("FHIM"), {"exploration_directions", "coverage_directions", "step_rule",
                                         "stagnation_count"})
        self.assertEqual(set(self.aux.LETTERS.values()), set(self.aux.NAMES))
        self.assertEqual(parse("HIMR"), {"coverage_directions", "step_rule", "stagnation_count",
                                         "exploration_samples"})
        for bad in ("AX", "AJ", "AO", "AM", "FR", ["stagnation", "stagnation"], ["rules"], 3):
            with self.assertRaises(ValueError):
                parse(bad)
        with self.assertRaises(ValueError):
            self.aux.parse({"auxiliary_information": {"components": "E", "objective_weights": {"mean_nse": 1}}})
        with self.assertRaises(ValueError):
            self.aux.parse({"auxiliary_information": {"parts": "A"}})

    def test_the_rule_table_is_refused_for_other_models(self):
        wflow = json.loads((MADR / "configs" / "wflow_example.json").read_text())
        self.assertEqual(self.aux.activate({**wflow, "auxiliary_information": {"components": "AEHI"}}),
                         {"stagnation", "global_score", "coverage_directions", "step_rule"})
        for letters in ("B", "C", "D", "F"):
            with self.assertRaises(ValueError) as raised:
                self.aux.activate({**wflow, "auxiliary_information": {"components": letters}})
            self.assertIn("not available for wflow", str(raised.exception))

    def test_the_wording_of_a_component_replaces_one_sentence(self):
        from scripts.auxiliary.wording import WORDING, system_text
        from scripts.prompt_source import parse_bundle
        for path in sorted((MADR / "prompts" / "models").glob("*.md")):
            bundle = parse_bundle(path.read_text())
            self.aux.reset()
            for role in ("leader", "worker"):
                plain = bundle[f"refined_{role}_system"]
                self.assertEqual(system_text(role, plain), plain)
            # stagnation and stagnation_count word the same sentence, so each is checked without the other.
            for left_out in ("stagnation_count", "stagnation"):
                self.aux._active = frozenset(self.aux.NAMES) - {left_out}
                for role in ("leader", "worker"):
                    plain = bundle[f"refined_{role}_system"]
                    shown = system_text(role, plain)
                    for component, target, old, new in WORDING:
                        if target == role and component != left_out:
                            self.assertEqual(plain.count(old), 1, f"{path.name}: {old!r}")
                            self.assertIn(new, shown)

    def test_effort_can_be_set_per_run(self):
        from linux_common import configure_provider
        team = json.loads((MADR / "configs" / "MADR_90round.json").read_text())
        codex = configure_provider(json.loads(json.dumps(team)), "codex_cli", effort="high")
        self.assertEqual({a["extra_params"]["cli_effort"] for a in [codex["leader"], *codex["workers"]]}, {"high"})
        self.assertEqual(configure_provider(json.loads(json.dumps(team)), "codex_cli")
                         ["leader"]["extra_params"]["cli_effort"], "medium")
        deepseek = configure_provider(json.loads(json.dumps(team)), "ds_default", effort="high")["leader"]["extra_params"]
        self.assertEqual((deepseek["thinking"], deepseek["reasoning_effort"]), ({"type": "enabled"}, "high"))
        for profile, effort in (("codex_cli", "max"), ("claude_cli", "minimal"), ("ds_default", "medium"),
                                ("anthropic_cached", "high")):
            with self.assertRaises(ValueError):
                configure_provider(json.loads(json.dumps(team)), profile, effort=effort)

    def test_launch_file_sets_effort_and_components(self):
        launch = json.loads((MADR / "configs" / "MADR_run.json").read_text())
        with tempfile.TemporaryDirectory(dir=MADR / "configs") as tmp:
            path = Path(tmp) / "launch.json"
            base = {**launch, "api_profile": "codex_cli", "settings_file": "../settings.json",
                    "team_config": "../MADR_90round.json", "exploration": {"mode": "fresh"}}
            path.write_text(json.dumps({**base, "effort": "high", "auxiliary_information": "AF"}))
            done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
            self.assertEqual(done.returncode, 0, done.stderr[-800:])
            config = json.loads(done.stdout)["resolved_config"]
            self.assertEqual(config["leader"]["extra_params"]["cli_effort"], "high")
            self.assertEqual(config["auxiliary_information"], {"components": "AF"})
            for bad in ({"effort": "extreme"}, {"auxiliary_information": "AZ"}):
                path.write_text(json.dumps({**base, **bad}))
                done = validate(MADR / "tools" / "run_madr.py", "--config", str(path), "--action", "validate", cwd=MADR)
                self.assertNotEqual(done.returncode, 0, str(bad))


if __name__ == "__main__":
    unittest.main()
