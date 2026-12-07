"""Explicit, process-local ablation views of the shared agent input pipeline.

Normal entry points never import this module. Source evidence, acceptance,
numerical objectives and executors are not changed. Install exactly
one arm before constructing agents; restarting the process restores the baseline.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path

SUPPORTED = ('A2_no_current_upstream_hints', 'B3_no_expert_knowledge', 'B4_parameter_mechanisms_only')
# Arms that change the supplied expert knowledge. Three levels can be compared:
#   B3 (I4)  no supplied knowledge;
#   B4 (I6)  what each parameter does, and nothing about which parameter to try first or for which metric;
#   the reference run, which adds the order of priorities and one hypothesis per metric (Leader only).
KNOWLEDGE_ARMS = ('B3_no_expert_knowledge', 'B4_parameter_mechanisms_only')
_PRIORITIES = ('Historical, revisable priorities: binfilt before Dsmax/Ds, then Ws and depths; water balance '
               'before peaks, timing and shape. These are heuristics, not universal sensitivities or a '
               'replacement objective. ')
_INSTALLED_ARM = None
_ROOT = Path(__file__).resolve().parent
SEMANTICS = {}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def _replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('Ablation source anchor is missing or ambiguous: ' + old[:70])
    return text.replace(old, new, 1)


def _between(text, start, end, replacement):
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError('Ablation section boundaries are missing or ambiguous')
    left, right = text.index(start), text.index(end)
    if left >= right:
        raise ValueError('Ablation section boundaries are reversed')
    return text[:left] + replacement.rstrip() + '\n\n' + text[right:]


def _knowledge_fragments():
    from scripts.prompt_source import parse_bundle
    return parse_bundle((_ROOT / 'I4_no_expert_knowledge' / 'projection.md').read_text())


def project_static_section(arm, section, text):
    """Apply only the declared static difference; reject changed source anchors."""
    if arm == 'B4_parameter_mechanisms_only':
        # Only the Leader text holds priorities and metric-to-parameter hypotheses. The metric
        # section becomes the definitions that I4 supplies, so the two arms share that text.
        if section == 'refined_leader_system':
            text = _replace_once(text, _PRIORITIES, '')
            text = _between(text, '## Interpret the supplied metrics',
                            '## Network assessment and next-round guidance',
                            _knowledge_fragments()['metric_definitions'])
        return text
    if arm == 'B3_no_expert_knowledge':
        fragments = _knowledge_fragments()
        if section == 'refined_worker_system':
            return _between(text, '## Parameter knowledge', '## Evidence and decisions',
                            fragments['parameter_units'])
        if section == 'refined_leader_system':
            text = _replace_once(text, _PRIORITIES, '')
            text = _between(text, '## Physical knowledge: three-layer VIC with ARNO baseflow',
                            '## Interpret the supplied metrics',
                            fragments['parameter_units'] + '\n\n' + fragments['leader_evidence_limits'])
            text = _between(text, '## Interpret the supplied metrics',
                            '## Network assessment and next-round guidance', fragments['metric_definitions'])
            text = _replace_once(text,
                'Use the configured graph to distinguish upstream propagation, downstream local response and routing mismatch. Upstream errors are weighted by actual contributing flows and timing, not area alone; they may reinforce or offset. Do not sum nested-station percentage biases as independent contributions. Similar symptoms across stations motivate checking shared explanations, not uniform parameter changes.\n\n',
                'Do not sum nested-station percentage biases as independent contributions.\n\n')
            return text
    return text


def project_blocks(arm, agent, blocks):
    """Project current-reference inputs before serialization."""
    shown = deepcopy(blocks)
    worker = hasattr(agent, 'propose_template')
    if arm == 'A2_no_current_upstream_hints' and worker:
        shown.pop('current_upstream_update', None)
        # The reference metrics, full reason, topology and upstream identity
        # checks deliberately remain. This removes only the
        # explicit current upstream change/contrast message, not attribution safety.
        if hasattr(agent, 'current_evidence_projection'):
            agent.current_evidence_projection = deepcopy(agent.current_evidence_projection)
            agent.current_evidence_projection['upstream_update_visible'] = False
            agent.current_evidence_projection['ablation_arm'] = arm
    return shown


def install(arm, config):
    """Install one explicitly selected information intervention in this process."""
    global _INSTALLED_ARM
    if arm not in SUPPORTED:
        raise ValueError('Information arm is not implemented: ' + arm)
    if _INSTALLED_ARM is not None:
        if _INSTALLED_ARM == arm:
            return {'arm': arm, 'scope': 'agent_input_projection', 'already_installed': True,
                    'semantics': SEMANTICS.get(arm, arm)}
        raise RuntimeError('One ablation arm per process; start a new process for another arm')
    if config.get('context_delivery_protocol', {}).get('arm') != 'E_refined':
        raise ValueError('Information ablations require the shared E_refined context')
    from scripts import context_efficiency, prompt_source
    original_project = context_efficiency.project
    def projection(agent, blocks):
        shown, audit = original_project(agent, blocks)
        shown = project_blocks(arm, agent, shown)
        audit = deepcopy(audit)
        audit['information_ablation'] = {'arm': arm, 'scope': 'model_facing_only',
            'semantics': SEMANTICS.get(arm, arm)}
        return shown, audit
    context_efficiency.project = projection

    original_text = prompt_source.PromptSource.get_text
    def get_text(source, section):
        return project_static_section(arm, section, original_text(source, section))
    prompt_source.PromptSource.get_text = get_text
    original_metadata = prompt_source.PromptSource.provenance_metadata
    def metadata(source, **kwargs):
        result = original_metadata(source, **kwargs)
        projected = {name: get_text(source, name) for name in list(source._used)}
        result['ablation_static_projection'] = {
            'arm': arm, 'semantics': SEMANTICS.get(arm, arm), 'base_section_hashes_describe': 'shared unmodified source',
            'effective_section_sha256': {name: hashlib.sha256(text.encode()).hexdigest()
                                         for name, text in sorted(projected.items())},
            'adapter_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
        if arm in KNOWLEDGE_ARMS:
            path = _ROOT / 'I4_no_expert_knowledge' / 'projection.md'
            result['ablation_static_projection']['difference_source'] = str(path)
            result['ablation_static_projection']['difference_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            if arm == 'B4_parameter_mechanisms_only':
                result['ablation_static_projection']['difference_fragments'] = ['metric_definitions']
        return result
    prompt_source.PromptSource.provenance_metadata = metadata

    _INSTALLED_ARM = arm
    return {'arm': arm, 'scope': 'agent_input_projection',
            'semantics': SEMANTICS.get(arm, arm)}
