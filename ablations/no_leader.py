"""No-Leader arm: Worker LLMs search independently; no Leader call, no guidance."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

SOURCE = 'no_leader'
NOTE = 'No Leader exists in this variant. Decide parameters from this station\'s own measured evidence.'

# Each anchor must occur exactly once in its section of the shared prompt bundle.
_PROMPT_REPLACEMENTS = {
    'refined_worker_system': (
        ('Use the supplied accepted center, real metrics, evidence bound to the current measured proposal reference and effective Leader guidance.',
         'Use the supplied accepted center, real metrics and evidence bound to the current measured proposal reference. '
         'No Leader exists in this variant: no coordinator guidance is supplied.'),
    ),
    'context_worker_request': (
        ('using the state, past result and effective Leader guidance below',
         'using the state and past result below'),
    ),
    'current_evidence_upstream': (
        ('Leader guidance was issued after the previous round; use these current facts',
         'Use these current facts'),
    ),
}


def empty_guidance(station_ids):
    """One entry per station that carries no parameter suggestion."""
    return [{'subbasin_id': sid, 'priority_focus': NOTE, 'param_adjustments': [],
             'search_radius_hint': 'keep', '_handoff_source': SOURCE, 'trial': None}
            for sid in station_ids]


def prompt_text(text, section):
    for before, after in _PROMPT_REPLACEMENTS.get(section, ()):
        if text.count(before) != 1:
            raise ValueError('No-Leader prompt anchor missing or ambiguous: ' + section + ': ' + before[:80])
        text = text.replace(before, after, 1)
    return text


def install(config):
    from scripts import graph_nodes as nodes
    from scripts import context_delivery
    from scripts.prompt_source import PromptSource
    from scripts.leader_agent import LeaderMemory
    from scripts.process_trace import write_round_trace

    sections = PromptSource(config.get('static_input_protocol')).sections
    for section in _PROMPT_REPLACEMENTS:
        if section not in sections:
            raise ValueError('No-Leader prompt section missing: ' + section)
        prompt_text(sections[section], section)

    def review(state):
        shared = nodes._get_shared(state)
        leader = shared['leader']
        phase_context = nodes.decision_phase_context(state)
        results = state['round_worker_results']
        # The unchanged record_round performs complete joint-state validation.
        mean, outlet = leader.basin_scores(results)
        decision = {'round_id': state['round_id'], 'stop_or_continue': 'continue',
            'overall_assessment': 'Leader disabled; no assessment was produced.',
            'next_round_strategy': 'Independent station Worker proposals; no cross-station coordination.',
            'worker_guidance': empty_guidance([w['subbasin_id'] for w in state['worker_cfgs']]),
            '_decision_source': SOURCE}
        decision = nodes.normalize_decision(decision, [])
        decision = nodes.bind_phase_decision(decision, phase_context)
        memory = LeaderMemory()
        memory.rounds = list(state.get('leader_memory_rounds', []))
        memory.outlet_nse_history = list(state.get('leader_outlet_nse_history', []))
        memory.mean_sub_nse_history = list(state.get('leader_mean_sub_nse_history', []))
        memory.latest_best_by_subbasin = deepcopy(state.get('leader_latest_best_by_subbasin', {}))
        memory.add_round(state['round_id'], results, outlet, mean, decision)
        leader.memory = memory
        write_round_trace(state['round_dir'], state['round_id'], state.get('station_reports', []),
            decision, results, state['current_phase_name'],
            score_values={'mean_sub_nse': mean, 'outlet_nse': outlet},
            decision_source=SOURCE, fallback_reason=None, call_id=None, attempt_ids=[])
        Path(state['round_dir'], 'no_leader_handoff.json').write_text(json.dumps({
            'source': SOURCE, 'leader_llm_calls': 0, 'guidance_delivered': False,
            'guidance': decision['worker_guidance']}, indent=2) + '\n')
        return {'leader_decision': decision, 'leader_phase_context': phase_context,
            'leader_memory_rounds': memory.rounds,
            'leader_outlet_nse_history': memory.outlet_nse_history,
            'leader_mean_sub_nse_history': memory.mean_sub_nse_history,
            'leader_latest_best_by_subbasin': memory.latest_best_by_subbasin,
            'leader_tokens': {'prompt': 0, 'completion': 0, 'total': 0}}

    original_plan = context_delivery.compact_worker_plan
    def plan(processed, phase):
        if processed.get('_handoff_source') != SOURCE:
            return original_plan(processed, phase)
        return json.dumps({'phase': phase, 'source': SOURCE, 'scope': processed['subbasin_id'],
            'effective_actions': [], 'interpretation': NOTE},
            ensure_ascii=False, separators=(',', ':'), allow_nan=False)

    original_text = PromptSource.get_text
    def text(self, key):
        return prompt_text(original_text(self, key), key)

    original_record = nodes.record_round
    def record(state):
        result = original_record(state)
        root = Path(state['round_dir'])
        for path in (root / 'messages').glob('*_to_leader.json'):
            data = json.loads(path.read_text())
            data.update(direction='station_to_local_audit', delivered_to_leader=False)
            path.write_text(json.dumps(data, indent=2) + '\n')
        result['comm_totals']['worker_to_leader'] = 0
        note = root / 'leader_decision.md'
        if note.exists():
            note.write_text(note.read_text().replace('Leader Decision', 'No-Leader Handoff (Leader Disabled)', 1))
        return result

    nodes.leader_review = review
    nodes.record_round = record
    context_delivery.compact_worker_plan = plan
    PromptSource.get_text = text
