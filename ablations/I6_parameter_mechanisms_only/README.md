# I6: MADR with parameter mechanisms only

Remove from the Leader's knowledge the order of calibration priorities and the hypotheses that name parameters to test for a metric. Keep what each parameter does, for both roles.

The Worker's knowledge has no such content and is unchanged. Keep the physical description of every parameter, metric definitions, the network-assessment guidance, parameter names and bounds, executable constraints, role tasks and output contracts. The metric definitions are the same text that I4 supplies. This does not remove the model's pretrained knowledge.

Together with I4 and the reference run this gives three levels of supplied knowledge:

| Level | Supplied expert knowledge | Run |
| --- | --- | --- |
| 1 | none | [I4](../I4_no_expert_knowledge/README.md) |
| 2 | what each parameter does | I6 |
| 3 | level 2, plus an order of priorities and one hypothesis per metric about which parameters to test | reference |

Removed from the Leader's system text, relative to the reference:

- the sentence on priorities: "binfilt before Dsmax/Ds, then Ws and depths; water balance before peaks, timing and shape";
- for peak timing, the hypothesis about velocity;
- for peak magnitude, the hypotheses about binfilt and diffusivity, and the advice to cross-check volume and timing first;
- for the recession ratio, the hypotheses about storage and drainage, and the pointer to soil_d3 and Ds/Dsmax;
- for the baseflow index, the hypotheses about storage and release.

The metric definitions that remain are the `metric_definitions` fragment of [../I4_no_expert_knowledge/projection.md](../I4_no_expert_knowledge/projection.md). Levels 1 and 2 differ by the parameter descriptions and by one more passage: I4 also removes most of the paragraph on reading the station network (how upstream errors propagate and combine), which I6 keeps.

The arm is defined for the `vic_routing` model file. `wflow.md`, `swat.md` and `wrf_hydro.md` hold the same two additions (level 3) and have no arm that removes them; `vic_cama_flood.md` holds parameter descriptions only, so it is at level 2 already.

## Evaluation budget

Counts are per sub-basin. Initialization and final confirmation are included in the main-loop budget.

| Exploration | Agent rounds | Single-candidate rounds | MC rounds | Main evaluations | Base total |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 90 | 75 | 15 x 3 | 120 | 170 |

Phase lengths: 50/30/10; MC rounds by phase: 10/5/0. Center rechecks and fixed-flux preparations are reported separately when applicable. Reused exploration counts toward the design budget, not newly executed model calls.

## Run

Set the server paths and optional external credential-file path in `../../MADR/configs/settings.json`. Copy [`../examples/MADR_ablation_example.json`](../examples/MADR_ablation_example.json), set `"arm": "I6"` and `"budget_mode": "matched_reference"`, and give it a new `run_name`, or generate the launch file with `make_batch.py`. Then run from the repository root:

```sh
python -B ablations/run_ablation.py --config <launch file> --action validate
python -B ablations/run_ablation.py --config <launch file> --action run
```

The example uses fresh exploration. A compatible authenticated exploration bundle may be reused with a paired reference run. For each independent repetition, use a distinct `run_name` in the launch file and distinct `random_seed` and `initial_exploration.seed` values in the configuration file named by `team_config`, or generate the repetitions with `make_batch.py`. The ordinary MADR launcher does not activate this intervention.
