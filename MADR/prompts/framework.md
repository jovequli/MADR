# Framework prompt text

Shared by every hydrological model. Nothing here names a model, a parameter or a phase;
that lives in one file per model under models/. Text in braces is filled in at run time.
Each section graph_mc_<name> defines one proposal strategy of a multi-candidate round.

<!-- BEGIN STATIC: refined_worker_output -->
## Output contract
Return one JSON object: {shape}. ? means optional. Include only active parameters to change; omitted parameters retain the accepted center. {hold_note} Briefly connect the observed evidence, a tentative mechanism and the proposed change in reasoning. Do not return runtime identities or an additional report.
<!-- END STATIC: refined_worker_output -->

<!-- BEGIN STATIC: refined_leader_output -->
## Output contract
Return one JSON object: {shape}. ? means optional. Cover each configured station exactly once. Give a concise global bottleneck assessment and actionable station guidance; do not repeat the same rationale across fields. The target phase limits executable actions. At terminal review keep param_adjustments empty. The code owns round identity, stopping, phase and radius controls.
<!-- END STATIC: refined_leader_output -->

<!-- BEGIN STATIC: refined_runtime_facts -->
## Runtime facts
{facts_json}
Bounds and precision apply after writing parameters. {model_note} Metrics use evaluate dates; warmup is excluded. Respect the current request's active parameters and locks; stage transitions follow the fixed schedule.
<!-- END STATIC: refined_runtime_facts -->

<!-- BEGIN STATIC: context_worker_request -->
Propose legal changes for this station using the state, past result and effective Leader guidance below. Maximize evaluation-period NSE; do not treat a target threshold as a stopping criterion.
<!-- END STATIC: context_worker_request -->

<!-- BEGIN STATIC: context_leader_request -->
Review the coherent accepted joint state and each station's selected-candidate feedback below. Provide next-round guidance for every configured station; retain or revise hypotheses according to evidence.
<!-- END STATIC: context_leader_request -->

<!-- BEGIN STATIC: refined_terminal_request -->
Review the final confirmed joint result. No next round exists; cover each station with empty param_adjustments. Give a brief final assessment under the same JSON contract.
<!-- END STATIC: refined_terminal_request -->

<!-- BEGIN STATIC: context_record_legend -->
Record legend: P=parameter vector, M=measured metrics, E=evaluation, U=upstream background identity. References are local to this request, not temporal rankings. Null means unavailable. Numeric expectation matches alone do not establish a physical cause.
<!-- END STATIC: context_record_legend -->

<!-- BEGIN STATIC: refined_record_legend -->
P indexes exact parameter vectors; M indexes measured metrics (null=unavailable, not zero); E identifies evaluations, U identifies upstream parameter backgrounds. Equal P/M values do not identify the same execution. E fields: p=P, m=M, u=U, ok=simulation success, r=round, eval=evaluation round, observed=observation round, candidate=candidate ID, exec=execution coordinates, accepted_now=accepted this round. A successful simulation need not be accepted; unknown U cannot establish a matched-background comparison. Prior-request references belong to that earlier request.
<!-- END STATIC: refined_record_legend -->

<!-- BEGIN STATIC: refined_leader_feedback_legend -->
Compare candidate and anchor only when same_upstream_as_anchor=true; null is unknown. Prior hypotheses remain unverified; observed_check is numerical agreement, not causal proof. original_LLM_reason explains the original proposal; code_control_reason explains an override. Grid counts are quantization steps, not recommended moves; phase locks apply.
<!-- END STATIC: refined_leader_feedback_legend -->

<!-- BEGIN STATIC: refined_mc_slots -->
Fixed candidate slots {slots}: {strategies}. Exact scores are in candidate_results.
<!-- END STATIC: refined_mc_slots -->

<!-- BEGIN STATIC: graph_mc_strategy -->
{leader_context}
[Strategy: {strategy} — {instruction}]
<!-- END STATIC: graph_mc_strategy -->

<!-- BEGIN STATIC: graph_mc_conservative -->
make small, safe adjustments to 1-2 params only
<!-- END STATIC: graph_mc_conservative -->

<!-- BEGIN STATIC: graph_mc_moderate -->
make moderate adjustments to 2-3 key params
<!-- END STATIC: graph_mc_moderate -->

<!-- BEGIN STATIC: graph_mc_bold -->
make large, aggressive adjustments to address main issues
<!-- END STATIC: graph_mc_bold -->

<!-- BEGIN STATIC: current_evidence_upstream -->
Accepted upstream changes already used in the current reference simulation:
{facts}
The background contrast keeps this station's parameters fixed; it measures the combined upstream-context effect, not an individual upstream cause or a local proposal gain. Leader guidance was issued after the previous round; use these current facts when selecting this station's legal parameters.
<!-- END STATIC: current_evidence_upstream -->

<!-- BEGIN STATIC: current_evidence_control_note -->
Code direction control changed the original Leader action. Original reasoning describes the original hypothesis only; it is not physical justification for the changed direction. Effective actions retain the existing control policy.
<!-- END STATIC: current_evidence_control_note -->

<!-- BEGIN STATIC: experiment_feedback_limit -->
Selected candidate is not automatically the accepted center. Metric changes and numerical expectation matches are observations, not parameter-level causal proof; historical anchors can have different upstream inputs and multiple parameters may change. A blocked/held action does not test its proposed effect. Inspect effective_params and processed_plan.
<!-- END STATIC: experiment_feedback_limit -->

<!-- BEGIN STATIC: llm_connection_user -->
Reply with exactly: {"status": "ok"}
<!-- END STATIC: llm_connection_user -->

<!-- BEGIN STATIC: llm_connection_system -->
You are a test assistant. Always reply in valid JSON.
<!-- END STATIC: llm_connection_system -->


## Auxiliary information (scripts/auxiliary; every component is off by default)

The sections below are used only when a component of "auxiliary_information" is switched
on. The wording of the first three is that of the manuscript version of MADR. The others
belong to components that version did not have: coverage_directions, step_rule and
exploration_samples. They state counts, measured values and one general search rule; none
of them names a parameter of a hydrological model. The sentences that a component replaces
in a model file's system text are listed in scripts/auxiliary/wording.py.

<!-- BEGIN STATIC: aux_inactive_notice -->
 [inactive in current phase; do not execute]
<!-- END STATIC: aux_inactive_notice -->

<!-- BEGIN STATIC: aux_current_reference_diagnosis -->
Diagnosis of the measured current proposal reference {reference} (before testing this round's local candidates):
{reason}
<!-- END STATIC: aux_current_reference_diagnosis -->

<!-- BEGIN STATIC: aux_exploration_directions_header -->
### Exploration direction hypotheses (top10/bottom10; not controlled sensitivities)
<!-- END STATIC: aux_exploration_directions_header -->

<!-- BEGIN STATIC: aux_parameter_coverage_directions -->
Counts of the calibration rounds through round {round_id}, for the parameters that may change in {phase}<!-- IF exploration -->; the initial exploration samples are not counted<!-- END IF -->. Each parameter has one row per direction, decrease and increase, in the order of direction_columns. rounds_tried: rounds in which at least one evaluated candidate moved the parameter that way from that round's accepted center. rounds_accepted: rounds in which the accepted center moved that way. NSE_gain_alone: summed NSE change, against the same-background center, of the accepted moves that changed this parameter only; the gain of a move that changed several parameters is not divided among them. range: the lowest and highest value evaluated, centers included. not_yet_tried lists the parameters without a trial in either direction.
{table}
<!-- END STATIC: aux_parameter_coverage_directions -->

<!-- BEGIN STATIC: aux_rules_heading -->
## Search and review rules
<!-- END STATIC: aux_rules_heading -->

<!-- BEGIN STATIC: aux_rule_step_leader -->
After an accepted change of a parameter, ask for the same direction again, with a larger step if the phase allows it, until a trial is rejected or a bound is reached.
<!-- END STATIC: aux_rule_step_leader -->

<!-- BEGIN STATIC: aux_rule_step_worker -->
After an accepted change of a parameter, test the same direction again, with a larger step if the phase allows it, until a trial is rejected or a bound is reached.
<!-- END STATIC: aux_rule_step_worker -->

<!-- BEGIN STATIC: aux_exploration_samples_header -->
### Initial exploration: the samples with the highest NSE at each station and the parameter values they used (measured values; every sample changed all listed parameters at once, and the stations upstream had their starting values, so a row is a combination that scored well, not the effect of one parameter)
<!-- END STATIC: aux_exploration_samples_header -->
