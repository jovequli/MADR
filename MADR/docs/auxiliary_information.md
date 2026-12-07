# Optional information for the agents

In every round, code gives the agents measured results: the metrics and parameters of every station, the round history and the accepted state. A team configuration can add optional items, called components, to these measurements:

```json
"auxiliary_information": {"components": ["stagnation_count", "coverage_directions", "step_rule"]}
```

A configuration without this key adds none. A component changes only what the agents see: every item is computed and archived in every run (`round_NNN/process_trace/round_context.json`), whether it is shown or not.

## The components in use

| Group | Components | Used by |
| --- | --- | --- |
| Counts of the search and one search rule; independent of the hydrological model | `stagnation_count`, `coverage_directions`, `step_rule` | The recommended configuration and the example configuration of every model |
| The initial exploration, in one of its two forms | `exploration_samples`: the ten samples with the highest NSE at each station and the values they used. `exploration_directions`: a "higher" or "lower" label per parameter (VIC + Lohmann only) | Runs with `"initial_exploration": {"enabled": true}`, which need exactly one of the two |
| The code-generated material of the manuscript: trend and stagnation labels, statements and hints of a diagnostic rule table, cross-station hypotheses, the composite score J_total | `stagnation`, `rule_text`, `rule_hints`, `cross_station`, `global_score`, with `exploration_directions` | The configuration of the manuscript and SADR. The rule table is written for the VIC + Lohmann parameters, so `rule_text`, `rule_hints` and `cross_station` are refused for other models |

The three components of the recommended configuration:

- `stagnation_count`: for each station, the number of rounds without improvement;
- `coverage_directions`: for each station and parameter, how often a decrease and an increase were tried and accepted, and what the accepted single-parameter moves gained;
- `step_rule`: one sentence for the Leader and one for each Worker: after an accepted change, continue in the same direction with a larger step until a trial is rejected or a bound is reached.

None of the three is a label, a diagnosis or a suggested parameter move made by code.

[`scripts/auxiliary/__init__.py`](../scripts/auxiliary/__init__.py) describes every component. `stagnation` and `stagnation_count` exclude each other, and so do the two forms of the exploration.

## Why these three

The components were compared in calibration experiments on the Huai River case (VIC + Lohmann, two LLMs, repeated runs), in which they were switched on and off. In summary:

- with the three components the mean station NSE was higher than with the six components of the manuscript, and higher than without any optional information;
- further components that were tried did not raise it; they are not part of this release.

The three components do not depend on the hydrological model, so the example configurations of the other models use them as well.

## The configuration of the manuscript

[`configs/MADR_90round.json`](../configs/MADR_90round.json) with the six components `stagnation`, `exploration_directions`, `rule_text`, `rule_hints`, `cross_station` and `global_score` in place of `exploration_samples`, and with `"acceptance_rule": "not_lower"`, is the configuration of the manuscript. With these settings this release sends the agents the requests of the manuscript version, apart from one line of the multi-candidate rounds (the manuscript version names five candidate slots where three are used); `tests/test_auxiliary.py` compares the requests of a fixed offline run with a recorded fingerprint.

Two ablations of the manuscript are selections of these components: I3, without code-generated diagnostics, is `stagnation`, `global_score` and `exploration_directions`; I2, without J_total, is the six components without `global_score`, with the mean station NSE in its place.

A cross-station hypothesis is shown only when the component it is derived from is shown as well. The ablation arms P3 and P4 cannot be combined with `stagnation`, and S2 cannot be combined with `global_score`.
