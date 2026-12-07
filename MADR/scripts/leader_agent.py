#!/usr/bin/env python3
"""Leader Agent: LLM-driven coordinator for multi-basin calibration.

The leader maintains full round history, analyzes worker results,
and provides per-worker guidance for the next round.
"""

from __future__ import annotations
from .prompt_source import PromptSource
from .context_delivery import (validate_context_delivery_protocol, render_context_system, build_leader_prompt)
from .prompt_visibility import validate_prompt_visibility_protocol, visibility_metadata
from .experiment_contract import normalize_guidance

from typing import Any, Dict, List, Optional, Tuple

from .llm_client import LLMClient
from .param_validator import (
    param_keys,
    default_ranges,
    CalibrationPhase,
    get_locked_keys,
)

from .execution_protocol import basin_scores, is_finite


# ---------------------------------------------------------------------------
# History management
# ---------------------------------------------------------------------------

class LeaderMemory:
    """Leader history with bounded window.

    rounds: only keeps last max_rounds_window detailed entries (default 5).
    mean_sub_nse_history/outlet_nse_history: compact full-run lists (float only).
    """

    def __init__(self, max_rounds_window: int = 5):
        self.max_rounds_window = max_rounds_window
        self.rounds: List[Dict[str, Any]] = []  # last N rounds with detail
        self.outlet_nse_history: List[float] = [] # full run outlet NSE
        self.mean_sub_nse_history: List[float] = []  # full run mean station NSE
        self.j_history: List[float] = []             # full run J_total (auxiliary record)
        self.latest_best_by_subbasin: Dict[str, Dict] = {}

    def add_round(
        self,
        round_id: int,
        worker_results: List[Dict],
        outlet_nse: float,
        mean_sub_nse: float,
        leader_decision: Dict,
        j_total: Optional[float] = None,
    ):
        entry = {
            "round_id": round_id,
            "worker_results": worker_results,
            "outlet_nse": outlet_nse,
            "mean_sub_nse": mean_sub_nse,
            "j_total": j_total,
            "leader_decision": leader_decision,
        }
        self.rounds.append(entry)
        # Trim rounds window (keep last N detailed entries)
        if len(self.rounds) > self.max_rounds_window:
            self.rounds = self.rounds[-self.max_rounds_window:]
        self.outlet_nse_history.append(outlet_nse)
        self.mean_sub_nse_history.append(mean_sub_nse)
        self.j_history.append(j_total)

        for r in worker_results:
            if r.get("ok") is not True or not is_finite(r.get("metrics", {}).get("NSE")):
                continue
            sid = r["subbasin_id"]
            self.latest_best_by_subbasin[sid] = {
                "round_id": round_id,
                "params": r.get("best_params", r.get("params", {})),
                "metrics": r.get("metrics", {}),
            }

    def format_full_history_table(self, global_score: bool = False) -> str:
        """All-round mean station NSE with station details from the retained recent window.

        With the auxiliary component global_score the first column is J_total instead."""
        if not self.mean_sub_nse_history:
            return "(no history yet)"

        # Collect all basin IDs in order
        basin_ids = []
        seen = set()
        for entry in self.rounds:
            for wr in entry.get("worker_results", []):
                sid = wr.get("subbasin_id", "")
                if sid and sid not in seen:
                    basin_ids.append(sid)
                    seen.add(sid)

        # Also check latest_best for basins from rounds that were trimmed
        for sid in self.latest_best_by_subbasin:
            if sid not in seen:
                basin_ids.append(sid)
                seen.add(sid)

        if not basin_ids:
            return "(no history yet)"

        # Build header: R|mean_NSE|basin1_NSE|basin1_PBIAS|basin2_NSE|...
        header_parts = ["R", "J" if global_score else "mean_NSE"]
        for sid in basin_ids:
            short = sid[:8]  # Abbreviate basin names
            header_parts.extend([f"{short}_NSE", f"{short}_PB"])
        header = "|".join(header_parts)

        # One row per round; station columns only where detail is retained
        lines = [("J is retained for all rounds; " if global_score else
                  "mean_NSE is the mean of station NSE, retained for all rounds; ")
                 + "station NSE/PBIAS details are retained only for the recent window. "
                 "? means detail not supplied here, not an observed hydrological data gap.", header]
        # Detailed data exists for recent rounds only (self.rounds is a window);
        # the mean NSE history covers every round.
        round_data_by_id = {e["round_id"]: e for e in self.rounds}
        for i, mean_val in enumerate(self.j_history if global_score else self.mean_sub_nse_history):
            rid = i + 1  # round_id starts at 1
            parts = [str(rid), f"{mean_val:.4f}" if global_score or is_finite(mean_val) else "?"]
            entry = round_data_by_id.get(rid)
            if entry:
                result_by_sid = {wr["subbasin_id"]: wr for wr in entry.get("worker_results", [])}
                for sid in basin_ids:
                    wr = result_by_sid.get(sid)
                    if wr:
                        m = wr.get("metrics", {})
                        nse = m.get("NSE")
                        pb = m.get("PBIAS")
                        parts.append(f"{nse:.3f}" if isinstance(nse, (int, float)) else "?")
                        parts.append(f"{pb:.1f}" if isinstance(pb, (int, float)) else "?")
                    else:
                        parts.extend(["?", "?"])
            else:
                # Trimmed round — no detailed data
                parts.extend(["?", "?"] * len(basin_ids))
            lines.append("|".join(parts))

        from .phase_mc_feedback import compact_mc_history
        mc_history = compact_mc_history([wr.get("experiment_feedback")
            for entry in self.rounds for wr in entry.get("worker_results", [])])
        if mc_history:
            lines.append("Recent MC attempts (including unselected candidates): " + mc_history)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Leader Agent
# ---------------------------------------------------------------------------

class LeaderAgent:
    """LLM-driven leader agent."""

    def __init__(
        self,
        agent_id: str,
        llm_client: LLMClient,
        workers: List[Dict[str, Any]],
        param_ranges: Optional[Dict[str, list]] = None,
        static_input_protocol=None,
        prompt_visibility_protocol=None,
        context_delivery_protocol=None,
    ):
        self.agent_id = agent_id
        self.llm = llm_client
        self.workers = workers
        self.worker_ids = {w["subbasin_id"]: w for w in workers}
        self.memory = LeaderMemory()
        self.last_j_total = None  # auxiliary record of the latest reviewed round
        self.context_coordination_result = {}

        # Convert list ranges to tuple ranges
        self.ranges: Dict[str, Tuple[float, float]] = {}
        if param_ranges:
            for k, v in param_ranges.items():
                self.ranges[k] = (float(v[0]), float(v[1]))
        else:
            self.ranges = dict(default_ranges())

        self.prompt_visibility_protocol = validate_prompt_visibility_protocol(prompt_visibility_protocol, method="MADR")
        self.context_delivery_protocol = validate_context_delivery_protocol(context_delivery_protocol)
        self.configure_static_input(static_input_protocol)

    def configure_static_input(self, protocol=None):
        """Select validated delivery storage without changing history or behavior."""
        self.prompt_source = PromptSource(protocol)
        self.static_input_protocol = dict(self.prompt_source.protocol)
        self.system_prompt = render_context_system(self.prompt_source, "leader", self.prompt_visibility_protocol, self.context_delivery_protocol)
        self.review_template = self.prompt_source.get_text("context_leader_request")
        self.static_prompt_metadata = self.prompt_source.provenance_metadata(
            system=self.system_prompt, user_template=self.review_template)
        self.static_prompt_metadata.update(visibility_metadata(self.prompt_visibility_protocol))

    def basin_scores(self, worker_results):
        """(mean station NSE, outlet NSE) of the reviewed joint state."""
        return basin_scores(worker_results, self.workers)

    def build_review_prompt(
        self,
        round_id: int,
        worker_results: List[Dict],
        current_center: Dict,
        current_radius: Dict,
        phase: Optional[CalibrationPhase] = None,
        rounds_in_current_phase: int = 0,
    ) -> Tuple[str, str, float, float]:
        """Build the review prompt without calling the LLM.

        Project measured state and history using the configured delivery profile.

        Returns:
            (review_prompt, system_prompt, mean_sub_nse, outlet_nse)
        """
        mean_sub_nse, outlet_nse = self.basin_scores(worker_results)
        # J_total of the auxiliary record: archived in every run, shown with global_score.
        from . import auxiliary
        from .auxiliary.policy import global_score
        self.last_j_total = global_score(worker_results, self.workers, auxiliary.weights())[0]
        review_prompt = build_leader_prompt(self, round_id, worker_results, current_center,
            phase, rounds_in_current_phase, mean_sub_nse, outlet_nse)
        return review_prompt, self.system_prompt, mean_sub_nse, outlet_nse

    def get_worker_guidance(
        self, decision: Dict, subbasin_id: str,
    ) -> Optional[Dict]:
        """Extract per-worker guidance from leader decision.

        Handles LLMs that use alternative field names (worker_name, basin_id, etc.)
        and normalizes the result to have consistent keys.
        """
        guidance_list = decision.get("worker_guidance", [])

        # Pass 1: exact match on subbasin_id
        matched = None
        for g in guidance_list:
            if g.get("subbasin_id") == subbasin_id:
                matched = g
                break

        # Pass 2: try alternative field names
        if matched is None:
            for g in guidance_list:
                for key in ("worker_name", "basin_id", "basin", "name",
                            "sub_basin_id", "basin_name", "worker_id"):
                    if g.get(key) == subbasin_id:
                        matched = g
                        break
                if matched:
                    break

        # Pass 3: case-insensitive substring match on any string value
        if matched is None:
            sid_lower = subbasin_id.lower()
            for g in guidance_list:
                for v in g.values():
                    if isinstance(v, str) and sid_lower in v.lower():
                        matched = g
                        break
                if matched:
                    break

        if matched is None:
            return None

        # Normalize: map alternative field names to canonical ones
        normalized = dict(matched)
        if "subbasin_id" not in normalized:
            normalized["subbasin_id"] = subbasin_id
        if "priority_focus" not in normalized:
            # Try alternative names for priority/focus
            for key in ("focus", "priority", "main_focus", "objective"):
                if key in normalized:
                    normalized["priority_focus"] = normalized[key]
                    break
        if "param_adjustments" not in normalized:
            # Try known alternative names first
            for key in ("adjustments", "parameter_adjustments", "parameter_updates",
                        "parameter_adjustment", "params"):
                if key in normalized and isinstance(normalized[key], list):
                    normalized["param_adjustments"] = normalized[key]
                    break
            # Fallback: find any list field containing dicts with "direction" key
            if "param_adjustments" not in normalized:
                for key, val in normalized.items():
                    if isinstance(val, list) and val and isinstance(val[0], dict) and "direction" in val[0]:
                        normalized["param_adjustments"] = val
                        break
        if "search_radius_hint" not in normalized:
            for key in ("radius_hint", "radius", "search_radius", "search_radius_advice"):
                if key in normalized:
                    normalized["search_radius_hint"] = normalized[key]
                    break
        # If there are free-text instructions, store them for the worker prompt
        if "instructions" in normalized and "priority_focus" not in normalized:
            normalized["priority_focus"] = normalized["instructions"]

        return normalize_guidance(normalized)

    def should_stop(self, decision: Dict) -> bool:
        """Check if leader decided to stop."""
        return decision.get("stop_or_continue") == "stop"

    def _fallback_decision(
        self,
        round_id: int,
        worker_results: List[Dict],
        phase: Optional[CalibrationPhase] = None,
    ) -> Dict:
        """No usable Leader reply: every station holds its accepted parameters.

        No direction is inferred by code. The next scheduled review calls the LLM again.
        """
        locked = set(get_locked_keys(phase)) if phase else set()
        guidance = []
        for wr in worker_results:
            adjustments = [{"param": pk, "direction": "hold", "magnitude": "none",
                            "reasoning": ("Locked in current phase" if pk in locked
                                          else "LLM unavailable; no inferred adjustment")}
                           for pk in param_keys()]
            guidance.append({
                "subbasin_id": wr["subbasin_id"],
                "priority_focus": "LLM unavailable; hold accepted parameters",
                "param_adjustments": adjustments,
                "search_radius_hint": "keep",
            })
        return {
            "round_id": round_id,
            "overall_assessment": "Hold fallback: no usable Leader reply for this round.",
            "stop_or_continue": "continue",
            "stop_reason": "",
            "phase_recommendation": "stay",
            "worker_guidance": guidance,
            "next_round_strategy": "Hold accepted parameters; no guidance was inferred without the LLM.",
            "_decision_source": "neutral_fallback",
        }
