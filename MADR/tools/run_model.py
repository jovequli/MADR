#!/usr/bin/env python3
"""Start a run of any supported hydrological model with a chosen LLM profile.

tools/run_madr.py is the launcher for VIC + Lohmann: it prepares, isolates and
fingerprints that model's input files. This entry does none of that. It applies
an LLM profile to a team configuration and starts the calibration graph, which
is what the other models need (see docs/models.md).

    python -B tools/run_model.py --team-config configs/wflow_example.json \
        --profile claude_cli --output-root /path/to/runs/wflow_rep1

The team configuration selects the model ("model_combination") and carries its
input paths. The effective configuration is saved next to the output directory.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from linux_common import API_PROFILES, configure_provider, required_credential  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--team-config", required=True)
    parser.add_argument("--profile", required=True, choices=sorted(API_PROFILES))
    parser.add_argument("--model", help="model id that replaces the profile's (for a newly released model)")
    parser.add_argument("--effort", help="reasoning effort that replaces the profile's (CLI profiles and DeepSeek)")
    parser.add_argument("--aux", help='auxiliary_information components as letters, e.g. AF ("" for none)')
    parser.add_argument("--output-root", required=True, help="new output directory")
    parser.add_argument("--mode", choices=("real", "simulate"), help="override model_binding.mode")
    parser.add_argument("--dry-run", action="store_true", help="no LLM calls; every decision holds the center")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    out = Path(args.output_root).expanduser().resolve()
    if out.exists() and not args.resume:
        parser.exit(2, "Output directory already exists; choose a new one or pass --resume\n")
    cfg = json.loads(Path(args.team_config).expanduser().read_text())
    from scripts import model_spec
    spec = model_spec.activate(cfg)
    configure_provider(cfg, args.profile, model=args.model, effort=args.effort)
    if args.aux is not None:
        cfg["auxiliary_information"] = {**cfg.get("auxiliary_information", {}), "components": args.aux}
    if args.mode:
        cfg["model_binding"]["mode"] = args.mode
    cfg.pop("output_root", None)
    key = required_credential(cfg["leader"])
    if not args.dry_run and key and not os.environ.get(key):
        parser.exit(2, f"Profile {args.profile} needs {key} in the environment\n")
    config_path = out.with_name(out.name + "_team.json")
    if not args.resume:
        out.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    command = [sys.executable, "-B", "-m", "scripts.run_langgraph", "--team-config", str(config_path),
               "--output-root", str(out)] + (["--dry-run"] if args.dry_run else []) + (
                   ["--resume"] if args.resume else [])
    print(f"model: {spec.name} ({spec.title}); mode: {cfg['model_binding']['mode']}; profile: {args.profile}")
    print("running:", " ".join(command), flush=True)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0"}
    return subprocess.run(command, cwd=ROOT, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
