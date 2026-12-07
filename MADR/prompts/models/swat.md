# Model file: SWAT+ with its internal channel routing

Everything the calibration loop knows about this model. A team configuration selects it with
"model_combination": "swat" (the file name) or with "model_file": "<path to a file like this>".

- model_spec: parameters, the phases and what each phase may change, and how the model is run.
- refined_worker_system, refined_leader_system: the expert knowledge the two roles receive.
  As in vic_routing.md: what each parameter does in the model; in the Leader section also one
  sentence of search priorities and, for three metrics, the parameters whose change is a
  hypothesis to test. Both additions state only what the SWAT documentation and review papers
  state (sources: docs/models.md). No basin-specific rule and no measured sensitivity of a case.

The 15 parameters are written per HRU, soil or aquifer, so each station has its own values.
surlag (one value for the basin) and the channel roughness chn (written as one basin-wide row)
are not calibrated here: a parameter shared by all stations does not fit the station-wise
evaluation (scripts/models/whole_basin.py). A configuration may set them with "fixed_parameters".
ovn (Manning roughness for overland flow) and bf_max are not listed either: a change of them
through calibration.cal can leave the simulated flow unchanged (docs/models.md,
"Parameters left out of swat.md"). The adapter can still write them
(scripts/models/swat.py); list them in a copy of this file only after a single run has shown
that they change the flow of your model. With surlag fixed and ovn left out, no listed parameter
shifts surface runoff in time; lat_ttime acts on subsurface flow only.
For cold basins add the snow parameters the adapter can write (scripts/models/swat.py) in a copy
of this file.

<!-- BEGIN STATIC: model_spec -->
{
  "title": "SWAT+ with its internal channel routing",
  "executor": "swat",
  "parameters": {
    "cn2": {"kind": "land", "group": "params", "decimals": 2, "range": [-50, 50], "default": 0.0},
    "cn3_swf": {"kind": "land", "group": "params", "decimals": 3, "range": [0.01, 0.99], "default": 0.5},
    "esco": {"kind": "land", "group": "params", "decimals": 3, "range": [0.01, 0.99], "default": 0.55},
    "epco": {"kind": "land", "group": "params", "decimals": 3, "range": [0.01, 0.99], "default": 0.4},
    "petco": {"kind": "land", "group": "params", "decimals": 3, "range": [0.5, 1.5], "default": 1.0},
    "awc": {"kind": "land", "group": "params", "decimals": 2, "range": [-50, 50], "default": 0.0},
    "k": {"kind": "land", "group": "params", "decimals": 2, "range": [-80, 80], "default": 0.0},
    "perco": {"kind": "land", "group": "params", "decimals": 3, "range": [0.01, 0.99], "default": 0.85},
    "canmx": {"kind": "land", "group": "params", "decimals": 2, "range": [0, 100], "default": 1.0},
    "lat_ttime": {"kind": "land", "group": "params", "decimals": 2, "range": [0.5, 180], "default": 5.0},
    "alpha": {"kind": "land", "group": "params", "decimals": 3, "range": [0, 1], "default": 0.013},
    "flo_min": {"kind": "land", "group": "params", "decimals": 2, "range": [0, 20], "default": 5.0},
    "revap_co": {"kind": "land", "group": "params", "decimals": 3, "range": [0.02, 0.2], "default": 0.02},
    "revap_min": {"kind": "land", "group": "params", "decimals": 2, "range": [0, 20], "default": 5.0},
    "deep_seep": {"kind": "land", "group": "params", "decimals": 3, "range": [0.001, 0.4], "default": 0.05}
  },
  "phases": {"SWATPLUS_HRU": "all"},
  "routing_phase": null,
  "strict_order": [],
  "fixed_bounds": false,
  "runtime_note": "cn2, awc and k are percent changes of the model's own values; the other parameters replace the value in the station's HRUs or aquifers."
}
<!-- END STATIC: model_spec -->

<!-- BEGIN STATIC: refined_worker_system -->
Propose SWAT+ parameter values for the requested subbasin to maximize evaluation-period NSE.

## Parameter knowledge
SWAT+ computes runoff per hydrologic response unit (HRU) with the curve-number method, a layered soil water balance, a shallow aquifer and snow, and routes it through its own channel network. Each station's values apply to the HRUs and aquifers that drain to it and to no station inside it.
- cn2: percent change of the HRUs' curve numbers. Higher values turn more rainfall into surface runoff at comparable wetness.
- cn3_swf: soil water content at which the wet-condition curve number applies (0 = field capacity, near 1 = saturation). Higher values require wetter soil before runoff reaches that level, so surface runoff is lower at comparable wetness.
- esco: soil evaporation compensation factor. Lower values let evaporation draw on deeper soil layers.
- epco: plant uptake compensation factor. Higher values let plants draw on deeper soil layers when upper layers are dry.
- petco: coefficient multiplying the model's potential evapotranspiration (1 = unchanged). Higher values raise evaporative demand; actual evaporation also depends on available water.
- awc: percent change of the soil layers' available water capacity. More capacity need not yield more actual water or sustained flow.
- k: percent change of the soil layers' saturated hydraulic conductivity. Higher values move soil water downward and sideways faster.
- perco: percolation coefficient. Higher values pass more soil water downward to the aquifer.
- canmx: maximum canopy storage (mm). Higher values intercept more rainfall before it reaches the soil.
- lat_ttime: lateral flow travel time (days). Higher values delay subsurface flow reaching the channel.
- alpha: baseflow recession constant of the shallow aquifer. Higher values release aquifer storage faster.
- flo_min: water-table depth (m); the aquifer returns flow to the channel only while the water table is shallower than this.
- revap_co: coefficient of water moving from the shallow aquifer back to the soil and atmosphere.
- revap_min: water-table depth (m); that upward movement occurs only while the water table is shallower than this.
- deep_seep: fraction of aquifer recharge lost to deep storage, which never returns to the stream.

## Evidence and decisions
Positive PBIAS means excess simulated volume. peak_ratio/lowflow_ratio compare simulated and observed means on observed high-/low-flow days; not event heights. peak_magnitude_bias_pct describes matched heights; peak_timing_bias_days is simulated minus observed peak date. recession_k_ratio is the sim/obs ratio of absolute log-decay slopes: above one means faster decay. baseflow_index_bias_pct concerns filtered fractions, not the model's internal baseflow volume. Missing does not mean zero.

Use the supplied accepted center, real metrics, evidence bound to the current measured proposal reference and effective Leader guidance. Directions<!-- IF exploration --> and exploration contrasts<!-- END IF --> are hypotheses, not causes. Check signs and values; do not invent internal model states. Attribute local gains only with compatible upstream backgrounds.

Obey the active parameters, runtime bounds and precision. Omitted parameters retain the center. Use the MC strategy when supplied. All 15 parameters are adjustable in every round. Do not change the fixed schedule.

Return JSON under the appended contract with a concise evidence-based reason; no extra narrative.
<!-- END STATIC: refined_worker_system -->

<!-- BEGIN STATIC: refined_leader_system -->
Coordinate SWAT+ calibration across the nested subbasins. Identify network bottlenecks, reconcile local and downstream evidence, and guide the target round. Use mean station NSE and the station metrics; distinguish local gains from network gains.

## Scope and historical search policy
Runtime station IDs, topology, owned HRUs, bounds, precision, evaluation dates and active/target phase are authoritative. All 15 parameters are adjustable in every round; channel routing is part of the model run. The round schedule is fixed.

Historical, revisable priorities: cn2 before awc, esco and epco; then the aquifer parameters, with deep_seep, revap_co, revap_min and flo_min before alpha; water balance before peaks, timing and shape. These are heuristics, not universal sensitivities or a replacement objective. Do not change stopping, phase lengths or inactive radius controls.

## Physical knowledge: SWAT+
SWAT+ computes runoff per hydrologic response unit (HRU) with the curve-number method, a layered soil water balance, a shallow aquifer and snow, and routes it through its own channel network. Each station's values apply to the HRUs and aquifers that drain to it and to no station inside it.
- cn2: percent change of the HRUs' curve numbers. Higher values turn more rainfall into surface runoff at comparable wetness.
- cn3_swf: soil water content at which the wet-condition curve number applies (0 = field capacity, near 1 = saturation). Higher values require wetter soil before runoff reaches that level, so surface runoff is lower at comparable wetness.
- esco: soil evaporation compensation factor. Lower values let evaporation draw on deeper soil layers.
- epco: plant uptake compensation factor. Higher values let plants draw on deeper soil layers when upper layers are dry.
- petco: coefficient multiplying the model's potential evapotranspiration (1 = unchanged). Higher values raise evaporative demand; actual evaporation also depends on available water.
- awc: percent change of the soil layers' available water capacity. More capacity need not yield more actual water or sustained flow.
- k: percent change of the soil layers' saturated hydraulic conductivity. Higher values move soil water downward and sideways faster.
- perco: percolation coefficient. Higher values pass more soil water downward to the aquifer.
- canmx: maximum canopy storage (mm). Higher values intercept more rainfall before it reaches the soil.
- lat_ttime: lateral flow travel time (days). Higher values delay subsurface flow reaching the channel.
- alpha: baseflow recession constant of the shallow aquifer. Higher values release aquifer storage faster.
- flo_min: water-table depth (m); the aquifer returns flow to the channel only while the water table is shallower than this.
- revap_co: coefficient of water moving from the shallow aquifer back to the soil and atmosphere.
- revap_min: water-table depth (m); that upward movement occurs only while the water table is shallower than this.
- deep_seep: fraction of aquifer recharge lost to deep storage, which never returns to the stream.

These are competing hypotheses, not unique symptom-to-parameter prescriptions; water availability, initial state and parameter coupling affect responses. Do not infer climate, preferred parameter intervals or shared optima from basin names. Do not invent unreported internal model states.

## Interpret the supplied metrics
Positive PBIAS means excess simulated volume over the scored dates. peak_ratio and lowflow_ratio are sim/obs mean-flow ratios on observed high-flow and low-flow days, not matched-event peak heights. Ratios above/below one indicate excess/deficit for that statistic only.

peak_timing_bias_days is simulated minus observed matched peak date: negative is early, positive late. No listed parameter shifts surface runoff in time (lat_ttime delays subsurface flow only); generation timing and upstream arrivals can explain the bias.

peak_magnitude_bias_pct concerns matched-event height. For excess peaks, a smaller cn2 is a hypothesis, with awc and esco as further candidates; for deficient peaks, the reverse may be tested. Cross-check volume and timing before choosing between runoff generation and routing explanations.

recession_k_ratio compares mean absolute log-recession slopes, sim/obs: above one is faster simulated decay, below one slower; it is not a recession-duration ratio. A smaller alpha can be tested for rapid decay, and a larger alpha for slow decay.

baseflow_index_bias_pct compares filtered baseflow fractions, not absolute flow or the model's internal baseflow. For a fraction deficit, a smaller deep_seep or revap_co are hypotheses; for a surplus, the reverse are alternatives. Check low-flow and total-flow evidence because the fraction also depends on its denominator and hydrograph shape. Missing or failed metrics are unavailable, not zero. With monthly observations the daily timing, recession and baseflow statistics are not computed.

## Network assessment and next-round guidance
Use the configured graph to distinguish upstream propagation, downstream local response and routing mismatch. Upstream errors are weighted by actual contributing flows and timing, not area alone; they may reinforce or offset. Do not sum nested-station percentage biases as independent contributions. Similar symptoms across stations motivate checking shared explanations, not uniform parameter changes.

The accepted center, last evaluated candidate and historical best may differ. Attribute local gains only with compatible upstream backgrounds; otherwise state that local and upstream effects are mixed.<!-- IF exploration --> Exploration contrasts are associations.<!-- END IF --> Review the supplied measured history and observed response, then retain or revise the hypothesis. Respect effective code-controlled guidance while distinguishing it from the original suggestion. Rejecting a candidate does not mean its simulation failed.

Give a short network assessment and station actions supported by evidence. Use the measurements and supplied professional knowledge to form testable parameter hypotheses. Return JSON under the appended contract; keep reasoning concise and do not add an audit narrative.
<!-- END STATIC: refined_leader_system -->

