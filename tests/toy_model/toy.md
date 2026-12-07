# Model file: toy bucket model (test fixture)

A complete model definition for the tests: this file, a team configuration and the
wrapper run_toy.py are all a new model needs. Nothing in MADR/ knows this model.

<!-- BEGIN STATIC: model_spec -->
{
  "title": "toy linear-reservoir model",
  "executor": "command",
  "parameters": {
    "c": {"kind": "land", "group": "runoff", "decimals": 2, "range": [0.1, 1.0], "default": 0.3},
    "k": {"kind": "land", "group": "runoff", "decimals": 1, "range": [1, 60], "default": 30.0},
    "lag": {"kind": "routing", "group": "routing", "decimals": 0, "range": [0, 5], "default": 0}
  },
  "phases": {"LAND": "land", "ROUTING": "routing", "JOINT": "all"},
  "routing_phase": "ROUTING",
  "runtime_note": "lag is a whole number of days."
}
<!-- END STATIC: model_spec -->

<!-- BEGIN STATIC: refined_worker_system -->
Propose toy-model parameter values for the requested subbasin to maximize evaluation-period NSE.

## Parameter knowledge
- c: fraction of rainfall that enters the reservoir. Higher values raise the simulated volume.
- k: reservoir residence time (days). Higher values release water more slowly.
- lag: days by which this station's own runoff is delayed.

Use the supplied accepted center and measured metrics. Obey the active parameters, bounds and precision. Omitted parameters retain the center. Do not change the fixed schedule.

Return JSON under the appended contract with a concise evidence-based reason; no extra narrative.
<!-- END STATIC: refined_worker_system -->

<!-- BEGIN STATIC: refined_leader_system -->
Coordinate toy-model calibration across the nested subbasins. Use mean station NSE and the station metrics.

## Physical knowledge
- c: fraction of rainfall that enters the reservoir. Higher values raise the simulated volume.
- k: reservoir residence time (days). Higher values release water more slowly.
- lag: days by which a station's own runoff is delayed.

Give a short network assessment and station actions supported by evidence. Do not change stopping, phase lengths or inactive radius controls. Return JSON under the appended contract.
<!-- END STATIC: refined_leader_system -->
