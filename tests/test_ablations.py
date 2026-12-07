"""Every internal ablation arm runs end to end on the shared runtime (simulated hydrology, fake CLI).

The arms are thin adapters over the shared runtime, so a change in the core can
break them silently. Each arm is launched through the same adapter path as
ablations/run_ablation.py and must finish with a complete audit.

The five budget/phase arms (H1-H5) start from the full 90-round reference and
write several GB of checkpoints each, so they only run when
MADR_TEST_SENSITIVITY=1 is set.
"""
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lean_pipeline import FORBIDDEN, read_jsonl, run_local  # noqa: E402

ARMS = ("S1", "S2", "I1", "I4", "I5", "I6", "P1", "P2", "P3", "P4")
# What the reference run tells the Leader beyond what each parameter does. I6 removes exactly this.
BEYOND_MECHANISMS = (
    "Historical, revisable priorities: binfilt before Dsmax/Ds, then Ws and depths; water balance before peaks, "
    "timing and shape. These are heuristics, not universal sensitivities or a replacement objective. ",
    " Decreasing/increasing velocity is a corresponding hypothesis, mainly for ROUTING_ONLY or JOINT, but "
    "generation timing and upstream arrivals can also explain the bias.",
    " For excess peaks, smaller binfilt or larger diffusivity are hypotheses; for deficient peaks, the reverse may "
    "be tested. Cross-check volume and timing before choosing between runoff generation and routing explanations.",
    " More storage or slower drainage can be tested for rapid decay, and the converse for slow decay. Consider "
    "soil_d3 and Ds/Dsmax with replenishment and wetness.",
    " For a fraction deficit, deeper storage or slower release are hypotheses; for a surplus, less storage or "
    "faster release are alternatives.",
)
SENSITIVITY = ("H1", "H2", "H3", "H4", "H5")
REFERENCE_PIPELINE = "50:11:3,30:5:3,10:0:0"


class Ablations(unittest.TestCase):
    def check_arm(self, arm, pipeline):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            done = run_local(out, "--ablation", arm, stations="xixian,wangjiaba", pipeline=pipeline)
            self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
            self.assertIn("RESULT: PASS", done.stdout)
            requests = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "request"]
            self.assertTrue(requests)
            if arm == "S1":
                self.assertFalse([r for r in requests if "leader" in r["agent_id"]])
            for request in requests:
                text = request["system"] + "\n" + "\n".join(m["content"] for m in request["messages"])
                for word in FORBIDDEN:
                    self.assertNotIn(word, text, f"{word!r} in a request of {request['agent_id']} ({arm})")

    def test_sadr_and_its_three_arms(self):
        """SADR: the Leader is the only LLM; a rule-based executor turns its directions into candidates."""
        for arm in (None, "SADR-E", "SADR-D", "SADR-ED"):
            with self.subTest(arm=arm or "SADR"), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "run"
                extra = ("--team-config", "SADR_90round.json") + (("--ablation", arm) if arm else ())
                done = run_local(out, *extra, stations="xixian,wangjiaba", pipeline="3:2:3,2:1:3,2:0:0")
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
                self.assertIn("RESULT: PASS", done.stdout)
                requests = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "request"]
                self.assertEqual(len(requests), 7)                              # one Leader review per round
                self.assertTrue(all("leader" in r["agent_id"] for r in requests))
                receipts = sorted(out.glob("round_*/process_trace/*_escape.json"))
                self.assertEqual(len(receipts), 14)                             # 2 stations, 7 rounds
                proposals = sorted(out.glob("round_00[2-6]/process_trace/*_c1*.json"))
                self.assertTrue(proposals)

    def test_structure_information_and_procedure_arms(self):
        for arm in ARMS:
            with self.subTest(arm=arm):
                self.check_arm(arm, "2:2:2,2:1:2,2:0:0")

    def test_three_levels_of_supplied_knowledge(self):
        """Reference, I6 (parameter mechanisms only) and I4 (none): the system texts differ as declared."""
        system = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name, extra in (("reference", ()), ("I6", ("--ablation", "I6")), ("I4", ("--ablation", "I4"))):
                out = Path(tmp) / name
                done = run_local(out, *extra, stations="xixian,wangjiaba", pipeline="2:2:2,2:1:2,2:0:0")
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
                requests = [r for r in read_jsonl(out / "llm_calls.jsonl") if r["event"] == "request"]
                system[name] = {role: next(r["system"] for r in requests if role in r["agent_id"])
                                for role in ("leader", "worker")}
        paragraphs = lambda text: re.sub(r"\n{3,}", "\n\n", text)
        expected = system["reference"]["leader"]
        for sentence in BEYOND_MECHANISMS:
            self.assertEqual(expected.count(sentence), 1, sentence)
            expected = expected.replace(sentence, "")
        # Level 2: the Leader loses exactly these sentences; the Worker's text is the reference text.
        self.assertEqual(paragraphs(system["I6"]["leader"]), paragraphs(expected))
        self.assertEqual(system["I6"]["worker"], system["reference"]["worker"])
        self.assertIn("## Physical knowledge", system["I6"]["leader"])
        self.assertIn("binfilt describes upper-soil infiltration-capacity variability", system["I6"]["leader"])
        # Level 1: neither the heuristics nor the description of the parameters, for both roles.
        for sentence in BEYOND_MECHANISMS:
            self.assertNotIn(sentence.strip(), system["I4"]["leader"])
        self.assertNotIn("## Physical knowledge", system["I4"]["leader"])
        self.assertNotIn("## Parameter knowledge", system["I4"]["worker"])
        self.assertIn("## Parameter knowledge", system["I6"]["worker"])
        # The metric definitions are the same text at levels 1 and 2.
        section = lambda text: text[text.index("## Interpret the supplied metrics"):
                                    text.index("## Network assessment and next-round guidance")]
        self.assertEqual(section(system["I4"]["leader"]), section(system["I6"]["leader"]))

    @unittest.skipUnless(os.environ.get("MADR_TEST_SENSITIVITY") == "1",
                         "set MADR_TEST_SENSITIVITY=1 (needs ~5 GB of temporary disk per arm)")
    def test_budget_and_phase_arms(self):
        for arm in SENSITIVITY:
            with self.subTest(arm=arm):
                self.check_arm(arm, REFERENCE_PIPELINE)


if __name__ == "__main__":
    unittest.main()
