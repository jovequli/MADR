"""Shared logic of the fake CLIs used by the offline tests.

The fakes answer like a model that follows the MADR output contracts, so the
whole calibration loop can run without any network call. They also record how
they were invoked, which lets the tests check the isolation arguments.
"""
import hashlib
import json
import os
import re
import time
from pathlib import Path


def record(kind, argv, stdin_text, extra=None):
    log = os.environ.get("FAKE_CLI_LOG")
    if not log:
        return
    Path(log).mkdir(parents=True, exist_ok=True)
    row = {"kind": kind, "argv": argv, "cwd": os.getcwd(), "env_keys": sorted(os.environ),
           "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
           "cwd_entries": sorted(os.listdir(".")), "stdin_chars": len(stdin_text),
           "stdin_sha256": hashlib.sha256(stdin_text.encode()).hexdigest(), **(extra or {})}
    name = f"{kind}_{time.time_ns()}_{os.getpid()}.json"
    (Path(log) / name).write_text(json.dumps(row, ensure_ascii=False))


def _section(text, name):
    match = re.search(r"^## " + re.escape(name) + r"\n(.*?)(?=\n## |\Z)", text, re.S | re.M)
    return match.group(1).strip() if match else None


def _json_section(text, name):
    body = _section(text, name)
    if body is None:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(body)
        return value
    except json.JSONDecodeError:
        return None


def answer(system, user):
    """A contract-conforming Leader or Worker reply derived from the request text."""
    facts = _json_section(system, "Runtime facts") or {}
    state = _json_section(user, "state") or {}
    seed = int(hashlib.sha256(user.encode()).hexdigest()[:8], 16)
    if os.environ.get("FAKE_CLI_MODE") == "same_proposals" and "station" in state:
        # The seed ignores the multi-candidate strategy text: all strategies of one station
        # and round return the same proposal, as when a model answers "hold" to each of them.
        seed = int(hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:8], 16)
    if os.environ.get("FAKE_CLI_MODE") == "stable_seed":
        # The seed depends only on who is asked and when, never on the wording of the
        # request, so two versions of the request text follow the same trajectory and
        # their requests can be compared one by one.
        timing = state.get("phase_state") or {}
        strategy = re.search(r"\[Strategy: (\w+)", user)
        key = "|".join(str(x) for x in ("W" if "station" in state else "L", state.get("station"),
                       timing.get("round_id"), timing.get("phase"), strategy.group(1) if strategy else ""))
        seed = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    if os.environ.get("FAKE_CLI_REPLY"):
        return os.environ["FAKE_CLI_REPLY"]
    if "stations" in state:  # Leader review
        target = state.get("decision_target") or {}
        active = target.get("active_parameters") or []
        terminal = target.get("purpose") not in (None, "next_round_guidance")
        guidance = []
        for index, sid in enumerate(sorted(state["stations"])):
            actions = []
            if active and not terminal:
                param = active[(seed + index) % len(active)]
                actions = [{"param": param, "direction": "increase" if (seed >> index) & 1 else "decrease",
                            "magnitude": "small", "reasoning": "stub: probe this parameter"}]
            guidance.append({"subbasin_id": sid, "priority_focus": "stub: test one active parameter",
                             "param_adjustments": actions})
        observed = (state.get("phase_state") or {}).get("round_id")
        reply = {"overall_assessment": f"Stub review of the accepted state after round {observed}.",
                 "worker_guidance": guidance}
        return json.dumps(reply)
    if "station" in state:  # Worker proposal
        records = _json_section(user, "records") or {}
        center = (records.get("parameters") or {}).get(state.get("accepted_center"), {})
        active = (state.get("phase_state") or {}).get("active_parameters") or []
        bounds, decimals = facts.get("bounds", {}), facts.get("decimals", {})
        usable = [p for p in active if p in center and p in bounds]
        reply = {"reasoning": "Stub proposal: hold the accepted center."}
        if usable:
            param = usable[seed % len(usable)]
            sign = 1 if (seed >> 3) & 1 else -1
            low, high = bounds[param]
            step = (high - low) * 0.02 * sign
            value = round(min(high, max(low, center[param] + step)), int(decimals.get(param, 3)))
            d2 = value if param == "soil_d2" else center.get("soil_d2")
            d3 = value if param == "soil_d3" else center.get("soil_d3")
            if value != center[param] and not (d2 is not None and d3 is not None and d2 >= d3):
                # The reply group of a parameter is read from the output contract in the system prompt.
                groups = {name: body for name, body in re.findall(r"(\w+)\?:\{([^{}]*)\}", system)}
                group = next((name for name, body in groups.items()
                              if re.search(r"(^|[ ,])" + re.escape(param) + r"\?:", body)), "vic")
                reply = {group: {param: value},
                         "reasoning": f"Stub proposal: move {param} by one small step to test its response."}
        return json.dumps(reply)
    try:
        request = json.loads(user)
    except json.JSONDecodeError:
        request = None
    if isinstance(request, dict) and "recent_evaluations" in request:  # S3 single global agent
        ranges, decimals = facts_of(system)
        base = request.get("best_complete_vector") or request["recent_evaluations"][-1]
        vector = json.loads(json.dumps(base["parameters"]))
        sid = sorted(vector)[seed % len(vector)]
        param = ("binfilt", "Ds", "Dsmax", "Ws", "velocity", "diffusivity")[(seed >> 4) % 6]
        low, high = ranges[param]
        step = (high - low) * 0.02 * (1 if (seed >> 3) & 1 else -1)
        vector[sid][param] = round(min(high, max(low, vector[sid][param] + step)), int(decimals.get(param, 3)))
        return json.dumps({"reasoning": f"Stub: move {param} at {sid} by one small step.", "parameters": vector})
    return json.dumps({"status": "ok"})


def facts_of(system):
    """Bounds and precision from the S3 system text's execution facts."""
    marker = "Execution facts and output contract:\n"
    facts = json.loads(system.split(marker, 1)[1]) if marker in system else {}
    return facts.get("param_ranges", {}), facts.get("parameter_decimal_places", {})
