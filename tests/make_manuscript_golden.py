"""Record the requests of the manuscript version of MADR for tests/test_auxiliary.py.

    python tests/make_manuscript_golden.py /path/to/manuscript_code

The argument is a checkout of the manuscript code with the CLI transports of this package
added (scripts/llm_cli.py and its call sites), which the offline run with a fake CLI needs.
This script runs it and this code
on the same simulated station network with the same fake CLI, whose replies depend
only on who is asked and in which round (FAKE_CLI_MODE=stable_seed), and writes the
fingerprint of the manuscript version's requests to tests/golden/manuscript_requests.json.

The test then requires this code with the six auxiliary components of the manuscript
version (A-F) switched on to send exactly those requests. One line is normalized before fingerprinting: the
manuscript version names five multi-candidate slots where three are used; this
code names the slots in use.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MADR = HERE.parent / "MADR"
FAKE = HERE / "fake_cli"
GOLDEN = HERE / "golden" / "manuscript_requests.json"
RUN = ("--stations", "all", "--pipeline", "5:2:3,4:1:3,2:0:0")
SLOTS_MANUSCRIPT = "Fixed candidate slots c1..c5: conservative,moderate,bold,exploratory,reverse."
SLOTS_LEAN = "Fixed candidate slots c1..c3: conservative,moderate,bold."


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def fingerprint(out, normalize=False):
    """Count and hash of every request (who, system text, messages) of one run."""
    digest = hashlib.sha256()
    rows = [r for r in read_jsonl(Path(out) / "llm_calls.jsonl") if r["event"] == "request"]
    for row in rows:
        text = json.dumps([row["agent_id"], row["system"], row["messages"]], sort_keys=True)
        if normalize:
            text = text.replace(SLOTS_MANUSCRIPT, SLOTS_LEAN)
        digest.update(text.encode())
    return {"requests": len(rows), "requests_sha256": digest.hexdigest()}


def run_lean(out, components):
    """One offline run of this code with the given auxiliary components (letters)."""
    command = [sys.executable, "-B", str(MADR / "tools" / "local_test.py"), "--out", str(out),
               "--profile", "claude_cli", "--cli-binary", str(FAKE / "claude"), "--retry-delay", "0",
               "--cli-env-passthrough", "FAKE_CLI_MODE", "--aux", components, *RUN]
    env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "fake-token-for-tests", "FAKE_CLI_MODE": "stable_seed"}
    return subprocess.run(command, capture_output=True, text=True, env=env, cwd=MADR)


def manuscript_config(lean_config, inputs, cli):
    """The same run for the manuscript code: its own names for three settings, nothing else."""
    cfg = json.loads(json.dumps(lean_config))
    cfg.pop("auxiliary_information", None)
    cfg["diagnostic_protocol"] = {"mode": "historical_policy"}
    cfg["objective_weights"] = {"mean_nse": 0.9, "consistency": 0.1}
    cfg["llm_failure_policy"]["mode"] = "historical_fallback"
    for agent in [cfg["leader"], *cfg["workers"]]:
        extra = agent["extra_params"]
        extra.pop("cli_config", None)
        extra.pop("cli_env_passthrough", None)
        extra["cli_binary"] = str(cli)
    for worker in cfg["workers"]:
        code = worker.get("station_code", worker["subbasin_id"])
        worker.update(rout_template_dir=str(inputs / code / "rout_template"),
                      soil_base=str(inputs / code / "soil_base"))
    return cfg


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    revision = Path(sys.argv[1]).expanduser().resolve()
    if not (revision / "MADR" / "scripts" / "rule_diagnostics.py").is_file():
        sys.exit("Not a checkout of the manuscript version: " + str(revision))
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        done = run_lean(tmp / "lean", "ABCDEF")
        if done.returncode:
            sys.exit(done.stdout[-3000:] + done.stderr[-3000:])
        lean_config = json.loads((tmp / "lean_team.json").read_text())
        inputs = tmp / "manuscript_inputs"
        shutil.copytree(tmp / "lean_inputs", inputs)
        # The manuscript code's CLI layer forwards no test variable: a wrapper sets the mode.
        cli = tmp / "cli" / "claude"
        cli.parent.mkdir()
        cli.write_text("#!/usr/bin/env python3\nimport os, runpy, sys\n"
                       'os.environ["FAKE_CLI_MODE"] = "stable_seed"\n'
                       f"sys.argv[0] = {str(FAKE / 'claude')!r}\n"
                       'runpy.run_path(sys.argv[0], run_name="__main__")\n')
        cli.chmod(0o755)
        config = tmp / "manuscript_team.json"
        config.write_text(json.dumps(manuscript_config(lean_config, inputs, cli), indent=2))
        command = [sys.executable, "-B", "-m", "scripts.run_langgraph", "--team-config", str(config),
                   "--output-root", str(tmp / "manuscript"), "--log-level", "WARNING"]
        done = subprocess.run(command, capture_output=True, text=True, cwd=revision / "MADR",
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0"})
        if done.returncode:
            sys.exit(done.stdout[-3000:] + done.stderr[-3000:])
        recorded = fingerprint(tmp / "manuscript", normalize=True)
        lean = fingerprint(tmp / "lean")
        rows = [r for r in read_jsonl(tmp / "manuscript" / "llm_calls.jsonl") if r["event"] == "request"]
        slots = sum(SLOTS_MANUSCRIPT in json.dumps(r["messages"]) for r in rows)
    GOLDEN.write_text(json.dumps({
        **recorded,
        "source": "manuscript version of MADR with the CLI transports",
        "run": list(RUN), "fake_cli_mode": "stable_seed",
        "normalized": f"{slots} requests name five multi-candidate slots; rewritten to the three in use",
    }, indent=2) + "\n")
    print("wrote", GOLDEN)
    print("manuscript:", recorded)
    print("lean, all components on:", lean, "MATCH" if lean == recorded else "DIFFERENT")
    return 0 if lean == recorded else 1


if __name__ == "__main__":
    raise SystemExit(main())
