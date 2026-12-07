"""The auxiliary components as the manuscript version computed and worded them.

rule_diagnostics.py and cross_station_rules.py in this package are byte-for-byte the
modules of that version. The functions here are its glue code (historical_policy.py,
worker_diagnostics.py, leader_coordinator.py and parts of worker_agent.py,
current_evidence.py, phase_mc_feedback.py and execution_protocol.py), kept so that
the same inputs give the same text. Nothing here decides what an agent sees; that is
done where the requests are assembled, from the switches in the package root.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List

from ..metric_evidence import finite

ATTRIBUTION_KIND = 'historical_policy_heuristic_not_causal_estimate'
STAGNATION_CRITERION = 'no NSE exceeding historical best + 0.001; not rejected-candidate count'
HINT_PREFIX = 'Diag hints: '
# Which component a cross-station hypothesis is derived from.
INSIGHT_SOURCE = {'stagnation_cluster': 'stagnation', 'parameter_cluster': 'rule_hints',
                  'upstream_cascade': 'rule_text', 'routing_mismatch': 'rule_text'}
PARAMETERS = ('binfilt', 'Ds', 'Dsmax', 'Ws', 'soil_d2', 'soil_d3', 'velocity', 'diffusivity')
_PARAMETER_PATTERN = re.compile(r'(?<![A-Za-z0-9_])(' + '|'.join(PARAMETERS) + r')(?![A-Za-z0-9_])', re.I)
_CANONICAL = {name.lower(): name for name in PARAMETERS}


@dataclass
class DiagnosisResult:
    """Diagnostic symptoms and ordered parameter hypotheses.

    Responsibility fields are normalized heuristic priority weights, not measured
    causal contributions. Severity ranks suggestions; reasoning describes the
    available evidence, and improvement_trend compares supplied NSE records."""
    primary_issue: str = "none"
    severity: str = "minor"
    severity_score: float = 0.0
    vic_responsibility: float = 0.0
    routing_responsibility: float = 0.0
    upstream_responsibility: float = 0.0
    reasoning: str = ""
    recommendations: List[Dict[str, Any]] = field(default_factory=list)
    improvement_trend: str = "stagnant"
    diagnostic_status: str = "complete"
    unavailable_metrics: List[str] = field(default_factory=list)
    issue_status: Dict[str, str] = field(default_factory=dict)
    rule_conflicts: List[Dict[str, Any]] = field(default_factory=list)
    attribution_kind: str = "heuristic_prior_not_causal_estimate"
    rule_audit: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class CoordinationResult:
    insights: list
    compact_summary: str
    global_status: str
    mean_nse: object
    outlet_nse: object
    n_stagnant: int

    def to_dict(self):
        return asdict(self)


def diagnose(metrics, previous=None, context=None) -> DiagnosisResult:
    """Rule-table diagnosis of one measured result (manuscript: policy_diagnosis)."""
    from .rule_diagnostics import diagnose_round
    context = dict(context or {})
    if context.get('simulation_ok') is False:
        return DiagnosisResult(primary_issue='unknown', severity='unknown',
            improvement_trend='unknown', diagnostic_status='unavailable',
            reasoning='Simulation failed; no diagnostic priority or parameter action is inferred.',
            issue_status={key: 'unknown' for key in ('volume', 'timing', 'shape', 'baseflow')},
            unavailable_metrics=list(metrics), attribution_kind=ATTRIBUTION_KIND)
    # The rule module handles individual nonfinite or missing metrics.
    result = diagnose_round(metrics, previous, context)
    return DiagnosisResult(**asdict(result), attribution_kind=ATTRIBUTION_KIND)


def diagnosis_record(diagnosis) -> dict:
    """The diagnosis as the station report stores it."""
    return {
        "primary_issue": diagnosis.primary_issue,
        "severity": diagnosis.severity,
        "severity_score": diagnosis.severity_score,
        "vic_responsibility": diagnosis.vic_responsibility,
        "routing_responsibility": diagnosis.routing_responsibility,
        "upstream_responsibility": diagnosis.upstream_responsibility,
        "reasoning": diagnosis.reasoning,
        "improvement_trend": diagnosis.improvement_trend,
        "issue_status": diagnosis.issue_status,
        "diagnostic_status": diagnosis.diagnostic_status,
        "unavailable_metrics": diagnosis.unavailable_metrics,
        "recommendations": diagnosis.recommendations,
        "rule_conflicts": diagnosis.rule_conflicts,
        "attribution_kind": diagnosis.attribution_kind,
        "rule_audit": getattr(diagnosis, "rule_audit", {}),
    }


def timing_status(metrics) -> str:
    value = (metrics or {}).get("peak_timing_bias_days")
    if value is None:
        return "unknown"
    try:
        value = float(value)
    except (ValueError, TypeError):
        return "unknown"
    if math.isnan(value) or math.isinf(value):
        return "unknown"
    return "early" if value < -2 else ("late" if value > 2 else "ok")


def recession_status(value) -> str:
    value = finite(value)
    if value is None:
        return "unknown"
    return "too_fast" if value > 1.3 else ("too_slow" if value < 0.7 else "ok")


def _get(diag, key, default=None):
    return diag.get(key, default) if isinstance(diag, dict) else getattr(diag, key, default)


def leader_lines(diag, active_params, inactive_notice):
    """Diagnosis line, reasoning line and, when the rule table gives any, the hint line.

    The first three rule hints are listed; one outside the active phase is marked."""
    if not diag or _get(diag, 'diagnostic_status') == 'unavailable':
        return ['Diagnosis: unknown; heuristic priorities and actions unavailable.',
                'Reasoning: ' + str(_get(diag, 'reasoning', 'Diagnostic evidence unavailable.'))]
    lines = [f"Diagnosis: {_get(diag, 'primary_issue', 'unknown')} issue, "
             f"severity={_get(diag, 'severity', 'unknown')}, "
             f"VIC priority={_get(diag, 'vic_responsibility', 0):.0%}, "
             f"Routing priority={_get(diag, 'routing_responsibility', 0):.0%}",
             'Reasoning: ' + str(_get(diag, 'reasoning', ''))]
    active = None if active_params is None else set(active_params)
    records = (_get(diag, 'recommendations', []) or [])[:3]
    if records:
        rendered = []
        for rec in records:
            inactive = inactive_notice if active is not None and rec['param'] not in active else ''
            rendered.append(f"{rec['param']} {rec['direction']}({rec['magnitude']}){inactive}")
        lines.append(HINT_PREFIX + '; '.join(rendered))
    return lines


def complete_reason(reason) -> str:
    """Remove only a known code-priority clause and exact duplicate whole clauses.

    Never truncate characters, interpret LLM prose, or delete physical/availability
    qualifications. Unknown/new text is retained verbatim apart from whitespace.
    """
    text = re.sub(r'(?:;\s*)?Legacy heuristic priorities: VIC=\d+%, Routing=\d+%', '', str(reason))
    clauses, seen = [], set()
    for clause in re.split(r';\s+|(?<=[.!?])\s+(?=[A-Z])', text):
        clause = clause.strip()
        identity = clause.rstrip('.')
        if clause and identity not in seen:
            clauses.append(clause)
            seen.add(identity)
    return '; '.join(clauses)


def coordinator_summary(report) -> dict:
    """One station's row for the cross-station rules."""
    aux = report.get("auxiliary") or {}
    diag = aux.get("diagnosis", {})
    ledger = aux.get("ledger_summary", {})
    return {
        "subbasin_id": report.get("subbasin_id"),
        "current_nse": report.get("current_metrics", {}).get("NSE"),
        "simulation_ok": report.get("simulation_ok"),
        "primary_issue": diag.get("primary_issue", "none"),
        "improvement_trend": diag.get("improvement_trend", "?"),
        "stagnation_risk": ledger.get("stagnation_count", 0) >= 3,
        "stagnation_count": ledger.get("stagnation_count", 0),
        "metrics": report.get("current_metrics", {}),
        "issue_status": diag.get("issue_status", {}),
        "top_recommendations": [f"{r['param']} {r['direction']}"
                                for r in diag.get("recommendations", [])[:3]],
        "suggested_direction": diag.get("reasoning", ""),
        "routing_responsibility": diag.get("routing_responsibility", 0),
    }


def coordinate(upstream_map, outlet_id, summaries) -> CoordinationResult:
    """Cross-station rules, excluding claims about stations without valid evidence."""
    from .cross_station_rules import LeaderCoordinator
    sanitized = {}
    for original in summaries:
        sid = original.get('subbasin_id')
        if not sid:
            continue
        row = dict(original)
        score = None if row.get('simulation_ok') is False else finite(row.get('current_nse'))
        row['current_nse'] = score
        if score is None:
            row.update(primary_issue='unknown', routing_responsibility=0,
                       top_recommendations=[], suggested_direction='', stagnation_risk=False,
                       stagnation_count=0)
        sanitized[sid] = row
    # Explicit None prevents missing NSE from being treated as poor-upstream evidence.
    for sid in set(upstream_map) | {u for ups in upstream_map.values() for u in ups}:
        sanitized.setdefault(sid, dict(subbasin_id=sid, current_nse=None,
            primary_issue='unknown', routing_responsibility=0, top_recommendations=[],
            stagnation_risk=False, stagnation_count=0))
    rule_coordinator = LeaderCoordinator(upstream_map, outlet_id)
    original = rule_coordinator.compute_cross_basin_insights(list(sanitized.values()))
    # Cluster and routing rules name all configured upstream stations. Drop a
    # multi-station claim when any named station lacks valid evidence; otherwise
    # keep the insights in their computed order.
    unavailable = {sid for sid, row in sanitized.items() if row['current_nse'] is None}
    insights = [item for item in original.insights if not unavailable.intersection(item.affected_basins)]
    # Compute mean and outlet NSE from the shared facts; zero is a valid value.
    values = [sanitized[sid]['current_nse'] for sid in upstream_map]
    complete = bool(values) and all(value is not None for value in values)
    mean = sum(values) / len(values) if complete else None
    outlet = sanitized.get(outlet_id, {}).get('current_nse')
    compact = rule_coordinator._format_compact_summary(list(sanitized.values()), insights, mean, outlet)
    return CoordinationResult(insights, compact,
        original.global_status if complete else 'unavailable (missing/failed/nonfinite station)',
        mean, outlet, original.n_stagnant)


def phase_aware_insight(insight, decision_target):
    """Label an unavailable action as background for the actual decision phase."""
    shown = copy.deepcopy(insight)
    active = set(decision_target.get('active_parameters', ()))
    recommendation = shown.get('recommendation', '')
    mentioned = {_CANONICAL[m.group(1).lower()] for m in _PARAMETER_PATTERN.finditer(recommendation)}
    blocked = [p for p in PARAMETERS if p in mentioned - active]
    terminal = decision_target.get('purpose') == 'terminal_review_only'
    if recommendation and (blocked or terminal):
        shown['background_recommendation'] = shown.pop('recommendation')
        shown['action_status'] = 'background_only_for_decision_target'
        if blocked:
            shown['inactive_parameters'] = blocked
    return shown


def exploration_directions(results, header) -> str:
    """Six-parameter top-10/bottom-10 association summary, without imputation."""
    lines = [header]
    for sid, result in results.items():
        ordered = sorted([sample for sample in result.get('all_results', [])
            if sample.get('ok') is not False and finite(sample.get('nse')) is not None],
            key=lambda sample: float(sample['nse']), reverse=True)
        if len(ordered) < 10:
            lines.append(f'{sid}: valid={len(ordered)}; insufficient samples for top10/bottom10 directions')
            continue
        hints = []
        for key in ('binfilt', 'Ds', 'Dsmax', 'Ws', 'soil_d2', 'soil_d3'):
            top = [finite(sample.get('params', {}).get(key)) for sample in ordered[:10]]
            bottom = [finite(sample.get('params', {}).get(key)) for sample in ordered[-10:]]
            if any(value is None for value in top + bottom):
                continue
            difference = sum(top) / 10 - sum(bottom) / 10
            if abs(difference) > .01:
                hints.append(f"{key}={'higher' if difference > 0 else 'lower'}")
        overlap = '; top10/bottom10 coincide' if len(ordered) == 10 else ('; top10/bottom10 overlap' if len(ordered) < 20 else '')
        lines.append(f"{sid}: valid={len(ordered)}, best={ordered[0]['nse']:.3f}, "
            f"top10 range={ordered[9]['nse']:.3f}-{ordered[0]['nse']:.3f}, good direction (association hypothesis): "
            + (', '.join(hints) or 'no clear pattern') + overlap)
    return '\n'.join(lines)


def global_score(worker_results, workers, weights):
    """(J_total, outlet NSE, mean station NSE, consistency penalty term) of one joint state."""
    from ..execution_protocol import is_finite
    nan4 = (float("nan"),) * 4
    expected = {w["subbasin_id"] for w in workers}
    if not expected or len(worker_results) != len(expected):
        return nan4
    ids = [r.get("subbasin_id") for r in worker_results]
    if len(set(ids)) != len(ids) or set(ids) != expected:
        return nan4
    if any(r.get("ok") is not True or not is_finite(r.get("metrics", {}).get("NSE")) for r in worker_results):
        return nan4
    outlet_ids = {w["subbasin_id"] for w in workers if w.get("is_outlet")}
    nses = [r["metrics"]["NSE"] for r in worker_results]
    outlet = [r["metrics"]["NSE"] for r in worker_results if r["subbasin_id"] in outlet_ids]
    mean = sum(nses) / len(nses)
    mean_outlet = sum(outlet) / len(outlet) if outlet else float("nan")
    ratios = [r["metrics"].get(k) for r in worker_results for k in ("peak_ratio", "lowflow_ratio")]
    # Undefined penalty terms must not improve J by disappearing from its denominator.
    consistency = sum(abs(v-1) for v in ratios) / len(ratios) if all(is_finite(v) for v in ratios) else float("nan")
    coefficient = weights.get("consistency", .10)
    penalty = coefficient * consistency if coefficient else 0.0
    return weights.get("mean_nse", .90) * mean - penalty, mean_outlet, mean, consistency
