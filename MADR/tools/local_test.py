#!/usr/bin/env python3
"""Local end-to-end test on any machine: simulated hydrology, real or dry-run LLM calls.

No VIC or routing executable is needed: model_binding.mode is set to "simulate",
which returns deterministic pseudo-metrics. Everything else is the normal code
path (exploration, phases, multi-candidate rounds, acceptance, Leader review,
final confirmation, audit records), so this checks the LLM transport and the
orchestration, not calibration quality.

    python -B tools/local_test.py --out /tmp/madr_t1 --dry-run                    # no LLM at all
    python -B tools/local_test.py --out /tmp/madr_t2 --profile claude_cli  # real CLI calls
    python -B tools/local_test.py --out /tmp/madr_t3 --profile codex_cli --stations all
    python -B tools/local_test.py --out /tmp/madr_t4 --dry-run --ablation I4      # an ablation arm

--pipeline gives VIC_ONLY,ROUTING_ONLY,JOINT as rounds:mc_rounds:mc_candidates. The
default covers every phase, both multi-candidate stages and the final confirmation.
The default two-station chain keeps a real-CLI test to about 20 model calls.
Exit status 0 means the run completed and every check below passed.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path[:0] = [str(TOOLS), str(ROOT)]
from linux_common import API_PROFILES, configure_provider, required_credential  # noqa: E402

# rounds:mc_rounds:mc_candidates per phase, for models with three phases and with one phase.
DEFAULT_PIPELINES = {3: "2:2:2,2:1:2,2:0:0", 1: "6:4:2"}


def build_config(args):
    cfg = json.loads((ROOT / "configs" / args.team_config).read_text())
    from scripts import model_spec
    spec = model_spec.activate(cfg)
    phases = spec.phase_names
    if args.ablation and not spec.vic_lohmann:
        raise ValueError("The ablation arms are defined for vic_routing")
    if args.stations is None:
        args.stations = "xixian,wangjiaba" if spec.name == "vic_routing" and args.team_config == "MADR_90round.json" else "all"
    if args.pipeline is None:
        args.pipeline = DEFAULT_PIPELINES[len(phases)]
    configure_provider(cfg, args.profile, model=args.model, effort=args.effort)
    if args.aux is not None:
        cfg["auxiliary_information"] = {**cfg.get("auxiliary_information", {}), "components": args.aux}
        # The exploration needs one of its two forms (F or R), and they need it: with --aux the
        # test runs the exploration exactly when one of them is among the components.
        from scripts import auxiliary
        chosen, _ = auxiliary.parse(cfg)
        cfg["initial_exploration"]["enabled"] = bool(chosen & set(auxiliary.EXPLORATION_FORMS))
    extra = {}
    if args.cli_binary:
        extra["cli_binary"] = args.cli_binary
    if args.cli_env_passthrough:
        extra["cli_env_passthrough"] = args.cli_env_passthrough
    for agent in [cfg["leader"], *cfg["workers"]]:
        agent["extra_params"].update(copy.deepcopy(extra))
    if args.retry_delay is not None:
        cfg["llm_failure_policy"]["retry_delay_sec"] = args.retry_delay
    if args.candidate_reuse:
        cfg["reuse_identical_candidates"] = True
    if args.stations != "all":
        keep = [s.strip() for s in args.stations.split(",") if s.strip()]
        known = {w["subbasin_id"] for w in cfg["workers"]}
        if set(keep) - known:
            raise ValueError("Unknown station; choose from: " + ", ".join(sorted(known)))
        cfg["workers"] = [w for w in cfg["workers"] if w["subbasin_id"] in keep]
        for worker in cfg["workers"]:
            worker["neighbors_downstream"] = [d for d in worker.get("neighbors_downstream", []) if d in keep]
            worker["is_outlet"] = not worker["neighbors_downstream"]
        sinks = [w["subbasin_id"] for w in cfg["workers"] if w["is_outlet"]]
        if len(sinks) != 1:
            raise ValueError("The station subset needs exactly one outlet")
        cfg["outlet_subbasin_id"] = sinks[0]
        cfg["leader"]["agent_id"] = "leader_" + sinks[0]
    parts = args.pipeline.split(",")
    if len(parts) != len(phases):
        raise ValueError(f"--pipeline needs {len(phases)} rounds:mc_rounds:mc_candidates entries for "
                         + ", ".join(phases))
    pipeline = []
    for name, part in zip(phases, parts):
        rounds, mc_rounds, mc_candidates = (int(x) for x in part.split(":"))
        pipeline.append({"name": name, "max_rounds": rounds, "mc_rounds": mc_rounds,
                         "mc_candidates": mc_candidates, "patience_rounds": None})
    cfg["phase_config"]["pipeline"] = pipeline
    cfg["max_rounds"] = sum(p["max_rounds"] for p in pipeline)
    cfg["model_binding"]["mode"] = "simulate"
    cfg["test_only"] = True
    # Simulate mode runs no model, but upstream changes are attributed to stations by
    # their input paths, so every station needs distinct, existing placeholder inputs.
    inputs = Path(args.out).expanduser().resolve()
    inputs = inputs.with_name(inputs.name + "_inputs")
    for worker in cfg["workers"]:
        code = worker.get("station_code", worker["subbasin_id"])
        template = inputs / code / "rout_template"
        template.mkdir(parents=True, exist_ok=True)
        (template / f"{code}_direc.txt").write_text("placeholder for simulate mode\n")
        (inputs / code / "soil_base").write_text("placeholder for simulate mode\n")
        worker.update(rout_template_dir=str(template), soil_base=str(inputs / code / "soil_base"))
    cfg["run_name"] = "local_test_" + args.profile
    cfg.pop("output_root", None)
    if args.ablation:
        # Same adapter path as ablations/run_ablation.py, applied to the simulated configuration.
        sys.path.insert(0, str(ROOT.parent))
        from ablations import runtime
        from ablations.arm_registry import budget_mode_for_arm
        cfg = runtime.configure(cfg, {"version": "madr-ablation-v1", "arm": args.ablation,
                                      "budget_mode": args.budget_mode or budget_mode_for_arm(args.ablation)})
        if cfg["ablation_protocol"]["arm"] == runtime.SEQUENTIAL:
            # The station-by-station arm starts one child run per station under this root.
            cfg["output_root"] = str(Path(args.out).expanduser().resolve())
    return cfg


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.is_file() else []


def summarize(out, cfg, dry_run):
    checks, facts = [], {}

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    summary = json.loads((out / "final_summary.json").read_text()) if (out / "final_summary.json").is_file() else {}
    check("run completed with a complete audit", summary.get("audit_complete") is True)
    arm = cfg.get("ablation_protocol", {}).get("arm")
    # The sequential arm runs the full local schedule once per station, each in its own directory.
    runs = ([out / "stations" / w["subbasin_id"] for w in cfg["workers"]]
            if arm == "A3_strict_sequential" else [out])
    planned = sum(p["max_rounds"] for p in cfg["phase_config"]["pipeline"]) * len(runs)
    check("all scheduled rounds executed", summary.get("rounds_executed") == planned,
          f"{summary.get('rounds_executed')} of {planned}")
    rows = read_jsonl(out / "llm_calls.jsonl")
    events = Counter(r.get("event") for r in rows)
    requests = [r for r in rows if r.get("event") == "request"]
    facts["logical_calls"] = {"leader": sum("leader" in r["agent_id"] for r in requests),
                              "worker": sum("worker" in r["agent_id"] for r in requests)}
    facts["attempts"] = {k: events[k] for k in ("attempt_request", "attempt_response", "attempt_error")}
    recoveries = [row for run in runs for row in read_jsonl(run / "llm_recoveries.jsonl")]
    facts["fallback_recoveries"] = len(recoveries)
    if dry_run:
        return checks, facts
    responses = [r for r in rows if r.get("event") == "attempt_response"]
    no_leader = arm == "A1_no_leader"
    check("every logical call got a model response", events["attempt_response"] >= len(requests) > 0
          and (facts["logical_calls"]["leader"] == 0) == no_leader, f"{events['attempt_response']} responses")
    check("no call fell back to the hold-center recovery", not recoveries, f"{len(recoveries)} recoveries")
    check("no transport or validation errors", events["attempt_error"] == 0, f"{events['attempt_error']} errors")
    known = {"prompt": 0, "completion": 0}
    for row in responses:
        usage = row.get("usage_compatibility") or {}
        for key in known:
            known[key] += usage.get(key) or 0
    facts["tokens"] = {**known, "total": known["prompt"] + known["completion"], "responses": len(responses)}
    check("every response reports token usage", all((r.get("usage_provider_reported") or {}) for r in responses))
    if cfg["transport_protocol"] == "cli":
        from scripts.llm_cli import ISOLATION_PROTOCOL
        metadata = [r.get("transport_metadata") or {} for r in responses]
        check("every CLI response carries the isolation record",
              all(m.get("isolation_protocol") == ISOLATION_PROTOCOL for m in metadata))
        facts["cli"] = dict(Counter(m.get("cli_version") for m in metadata))
        if cfg["leader"]["provider"] == "claude_cli":
            facts["claude_configuration"] = dict(Counter(m.get("config_dir_mode") for m in metadata))
            reminder = {m.get("account_reminder_expected") for m in metadata}
            neutral = facts["claude_configuration"].keys() == {"neutral"}
            check("the account e-mail reminder is absent from every request" if neutral else
                  "the saved login is in use; Claude Code adds the account e-mail reminder to every request",
                  reminder == {False} if neutral else True,
                  "" if neutral else "informational; use profile claude_cli to avoid it")
        notices = sorted({n for m in metadata for n in (m.get("cli_notices") or [])})
        auxiliary = sorted({a for m in metadata for a in (m.get("auxiliary_models") or [])})
        check("the CLI made no auxiliary model calls", not auxiliary, ", ".join(auxiliary))
        if notices:
            facts["cli_notices"] = notices
        overhead_path = runs[0] / "provenance" / "cli_harness_overhead.json"
        check("harness overhead was measured at run start", overhead_path.is_file())
        if overhead_path.is_file():
            overhead = json.loads(overhead_path.read_text())["models"]
            per_call = {k: v["harness_overhead_input_tokens_upper_bound"] for k, v in overhead.items()}
            facts["harness_overhead_input_tokens_per_call"] = per_call
            if len(per_call) == 1 and responses:
                value = next(iter(per_call.values()))
                facts["harness_share_of_input_tokens"] = round(value * len(responses) / max(known["prompt"], 1), 4)
    return checks, facts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, help="new output directory")
    parser.add_argument("--profile", default="claude_cli", choices=sorted(API_PROFILES))
    parser.add_argument("--team-config", default="MADR_90round.json",
                        help="file in MADR/configs; it selects the model (wflow_example.json, swat_example.json, wrf_hydro_example.json, "
                             "vic_cama_flood_example.json)")
    parser.add_argument("--pipeline", help="rounds:mc_rounds:mc_candidates per phase of the model; "
                                           "default 2:2:2,2:1:2,2:0:0 (three phases) or 6:4:2 (one phase)")
    parser.add_argument("--stations", help="comma list, or all (default: two stations for vic_routing, else all)")
    parser.add_argument("--model", help="override the profile's model id")
    parser.add_argument("--effort", help="override the profile's reasoning effort (CLI profiles and DeepSeek)")
    parser.add_argument("--aux", help='auxiliary_information components as letters, e.g. AF ("" for none). '
                        "The initial exploration then runs only if F or R is among them; without --aux the "
                        "team configuration decides")
    parser.add_argument("--dry-run", action="store_true", help="no LLM calls; neutral hold decisions")
    parser.add_argument("--cli-binary", help="path of the claude/codex command (default: found on PATH)")
    parser.add_argument("--ablation", help="run this ablation or sensitivity arm (see ablations/README.md)")
    parser.add_argument("--budget-mode", help="ablation budget mode; default is the arm's own mode")
    parser.add_argument("--retry-delay", type=float, help="seconds between attempts of a failed call")
    parser.add_argument("--candidate-reuse", action="store_true",
                        help="evaluate identical candidates of one multi-candidate set once "
                             "(team setting reuse_identical_candidates)")
    parser.add_argument("--cli-env-passthrough", action="append",
                        help="extra environment variable forwarded to the CLI (repeatable)")
    args = parser.parse_args()
    out = Path(args.out).expanduser().resolve()
    if out.exists():
        parser.exit(2, "Output directory already exists; choose a new one\n")
    cfg = build_config(args)
    out.parent.mkdir(parents=True, exist_ok=True)
    config_path = out.with_name(out.name + "_team.json")
    config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    entry = ([str(ROOT.parent / "ablations" / "execute.py")] if args.ablation else ["-m", "scripts.run_langgraph"])
    command = [sys.executable, "-B", *entry, "--team-config", str(config_path),
               "--output-root", str(out), "--log-level", "WARNING"] + (["--dry-run"] if args.dry_run else [])
    key = required_credential(cfg["leader"])
    if not args.dry_run and key and not os.environ.get(key):
        hint = ("\nCreate the token once with `claude setup-token` and export it, or use "
                "--profile claude_cli_login (saved login; Claude Code then adds the account "
                "e-mail to every request).\n" if key == "CLAUDE_CODE_OAUTH_TOKEN" else "\n")
        parser.exit(2, f"Profile {args.profile} needs {key} in the environment." + hint)
    print("running:", " ".join(command), flush=True)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
           "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT.parent)])}
    code = subprocess.run(command, cwd=ROOT, env=env).returncode
    checks, facts = summarize(out, cfg, args.dry_run)
    print("\n== local test summary ==")
    print(json.dumps({"profile": args.profile, "transport": cfg["transport_protocol"],
                      "stations": [w["subbasin_id"] for w in cfg["workers"]], "rounds": cfg["max_rounds"],
                      "exit_code": code, **facts}, ensure_ascii=False, indent=2))
    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail else ""))
    print("\nRESULT:", "PASS" if code == 0 and not failed else "FAIL", "| output:", out)
    return 0 if code == 0 and not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
