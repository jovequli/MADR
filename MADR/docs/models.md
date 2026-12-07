# Hydrological models

The calibration loop does not know which hydrological model it calibrates. Everything that depends on the model is written in **one file per model**, `prompts/models/<name>.md`. A team configuration selects it with `"model_combination": "<name>"` (default `vic_routing`) or with `"model_file": "<path>"` for a file kept outside the package.

| Model file | Model | Phases | Parameters | How it is run |
| --- | --- | --- | ---: | --- |
| `vic_routing.md` | Three-layer VIC, ARNO baseflow, Lohmann routing | `VIC_ONLY`, `ROUTING_ONLY`, `JOINT` | 8 | Built in; the model of the manuscript |
| `wflow.md` | wflow_sbm with kinematic-wave routing | `WFLOW_SBM` | 8 | Built in |
| `swat.md` | SWAT+ with its channel routing | `SWATPLUS_HRU` | 15 | Built in |
| `wrf_hydro.md` | WRF-Hydro, National Water Model configuration | `WRF_HYDRO` | 10 | `"executor": "command"` with the supplied `scripts/models/wrfhydro_command.py` |
| `vic_cama_flood.md` | Three-layer VIC with CaMa-Flood routing | `VIC_ONLY`, `CAMA_FLOOD_ONLY`, `JOINT` | 10 | Built in |
| … | other models | … | … | `"executor": "command"`: an external command per evaluation |

## The model file

Three sections (see any file in `prompts/models/`, or `tests/toy_model/toy.md` for the smallest complete one):

- `model_spec`, a JSON object:
  - `parameters`: for each parameter its `kind` (`land` or `routing`), the `group` it belongs to in the Worker's reply, `decimals`, `range` and `default`; optionally `"scale": "log"` (see Parameter types below);
  - `phases`: ordered phase names and what each may change (`"land"`, `"routing"`, `"all"` or a list of parameters);
  - `routing_phase` (optional): the phase that changes only routing parameters on fixed land-surface output;
  - `strict_order` (optional): pairs that must stay ordered, such as `["soil_d2", "soil_d3", 0.05]`;
  - `fixed_bounds` (optional): `true` forbids a configuration to use other ranges;
  - `runtime_note` (optional): one sentence about the parameters that every request repeats next to the bounds;
  - `executor`: how the model is run (below).
- `refined_worker_system` and `refined_leader_system`: the expert knowledge the two roles receive.

All other prompt text is shared by every model and lives in `prompts/framework.md`; it names no model, parameter or phase.

Two sentences are needed in the system texts for the recommended configuration: the Leader text must contain, exactly once, "Do not change stopping, phase lengths or inactive radius controls." and the Worker text "Do not change the fixed schedule.". The stagnation components (`stagnation_count`, `stagnation`) put their sentence in front of these; a model file without them is refused at the start when such a component is on ([`scripts/auxiliary/wording.py`](../scripts/auxiliary/wording.py)). Every file in `prompts/models/` and `tests/toy_model/toy.md` has both.

The knowledge sections describe what each parameter does in the model, and none contains a table that maps a symptom to a parameter, a basin-specific rule or a sensitivity measured on the calibrated case. The Leader section of `vic_routing.md` is the text of the manuscript version and additionally holds an order of priorities ("binfilt before Dsmax/Ds, then Ws and depths; water balance before peaks, timing and shape") and, for four metrics (peak timing, peak magnitude, recession, baseflow index), the parameters whose change is a hypothesis to test. `wflow.md`, `swat.md` and `wrf_hydro.md` hold the same two additions, so the agents of these models receive the same kinds of content; `vic_cama_flood.md` holds parameter descriptions only. The additions of the three files state only what the sources listed under [Sources of the knowledge text](#sources-of-the-knowledge-text) state. Ablation [I6](../../ablations/I6_parameter_mechanisms_only/README.md) runs VIC + Lohmann without these two additions, and I4 without any supplied knowledge, so the effect of each level can be measured. The loop itself gives the agents measured metrics only, for every model.

### Parameter types

To the loop a parameter is a number inside its range. How that number enters the model is the adapter's or the wrapper's job, and what it means is said in the knowledge text (and in `runtime_note`, which every request repeats). So every kind of calibration parameter is declared the same way; the one property to choose per parameter is the scale.

| The number is | Example | Declaration |
| --- | --- | --- |
| an absolute value that replaces the model's value | VIC `binfilt`, SWAT+ `esco` | range and default |
| a percent or relative change of the model's own values | SWAT+ `cn2`: -25 to 25, default 0 | range around the neutral value 0 |
| an offset or threshold that can be negative | wflow_sbm `TT`: -2 to 3 | range may cross zero |
| a multiplier of a map or field | wflow_sbm `KsatVer`: 0.25 to 10, default 1 | range above zero around the neutral value 1; `"scale": "log"` when the range spans an order of magnitude |
| a positive value over orders of magnitude | wflow_sbm `KsatHorFrac`: 1 to 1000 | `"scale": "log"` |
| a whole number | `lag` of the toy model | `"decimals": 0` |

`"scale": "log"` says that equal ratios are equal steps for this parameter. The initial exploration then samples it uniformly in its logarithm, so every decade of the range receives the same number of samples, and the near-center samples spread by ratios around the starting value. Without it, a range of 1 to 1000 puts nine samples in ten above 100, and a multiplier range of 0.25 to 10 puts nine in ten above 1. The range must lie above zero.

Which scale a parameter has is a statement about the model, made by whoever writes the model file; it is not derived from the width of the range. The VIC parameters are absolute values and are all linear, which is also the exploration design of the manuscript. In `wflow.md` `KsatHorFrac` and `KsatVer` are logarithmic and the multipliers with the range 0.5 to 2 (`f`, `SoilThickness`, `N`, `N_River`) are linear; in `wrf_hydro.md` the five parameters whose range spans more than one order of magnitude are logarithmic. `decimals` is a fixed number of decimal places on either scale; choose it for the low end of a logarithmic range.

## Adding a model

1. **Write the model file.** Copy `tests/toy_model/toy.md` or the closest file in `prompts/models/`, list the parameters and phases, and describe the parameters.
2. **Write the team configuration**: stations and topology, periods, observation files, the phase lengths, and `model_file` or `model_combination`. `param_ranges`, `initial_param_center` and `initial_radius` may be omitted; the model file's ranges and defaults are then used.
3. **Say how the model is run.** For a model without a built-in adapter, set `"executor": "command"` in the model file and `"run_command"` in the configuration. For every evaluation the loop writes a request file with the parameters, runs the command and reads the daily discharge it wrote ([`scripts/models/command.py`](../scripts/models/command.py) documents both file formats). The command is your own wrapper around the model: it writes the parameters into the model's inputs, starts the model and converts its output. `tests/toy_model/run_toy.py` is a 50-line example.

No file in `MADR/scripts` changes. The wrapper is the one piece of code a new model needs, because only it knows the model's input and output files; it lives with your model, not in this package. `tests/test_models.py` runs the toy model this way in real mode.

A different expert-knowledge text for a built-in model is a copy of its model file with other knowledge sections and the same `model_spec`.

## How an evaluation is defined

The loop asks for one evaluation of one station under the accepted parameters of the stations above it, then accepts a candidate that changes a parameter when its NSE is above that of the reference with the same upstream parameters. This is the VIC + Lohmann procedure, kept for all models.

The rule is the key `"acceptance_rule"` of the team configuration. `"higher"`, the default, rejects a tie; `"not_lower"` accepts it and is the rule of the manuscript (`SADR_90round.json` states it). A tie means that the change did not alter the scored discharge at all. With ties accepted, a parameter without effect on the scored discharge, or without effect at the current values of the others, can be moved step by step to a bound of its range without any gain. A candidate equal to the accepted parameters is recorded the same way under both rules.

wflow_sbm and SWAT+ simulate the whole basin in one run. Each station's parameters apply to its own spatial units (grid cells or HRUs; an inner station keeps its units, an outer station loses the units of every station inside it), so a station's discharge depends only on its own units and those of the stations above it. One evaluation is therefore one model run with the candidate at the evaluated station, the accepted parameters at every upstream station and the configured starting values elsewhere ([`scripts/models/whole_basin.py`](../scripts/models/whole_basin.py)). A command wrapper receives the same information and may use it the same way.

In a multi-candidate round a Worker's strategies sometimes return the same parameters, typically when every strategy answers "hold". By default every slot is still evaluated, so the number of model runs equals the scheduled budget. Optionally, `"reuse_identical_candidates": true` in the team configuration evaluates such a set once per distinct parameter vector: a slot that repeats an earlier successful slot of the same station and round takes that slot's metrics, gets its own evaluation record naming the source (`candidate_reuse`), and starts no model. The scheduled budget and `candidate_evaluations` count slots as before; `duplicate_candidate_reuses` in `final_summary.json` counts the model runs saved. Selection is unchanged, because equal scores resolve to the earlier slot. The option assumes that the model returns the same discharge for the same inputs.

A parameter that the model keeps once for the whole basin does not fit this definition: it would be taken from one station and change the discharge of all others, while only that station's score decides on it and the other stations are not evaluated again. SWAT+ `surlag` is such a parameter, and the channel roughness `chn` is written by the runner as one basin-wide row. The SWAT+ adapter therefore refuses a model file that calibrates them for more than one station; `swat.md` leaves them out. `"fixed_parameters": {"surlag": 4.0}` in the team configuration writes a constant value in every run; without it the model's own value is used.

This costs one whole-basin run per station evaluation. Stations of the same topological level do not influence each other, so their evaluations could share a run without changing any result; that optimisation is not implemented. Stations are evaluated one after another: the graph refuses a configuration whose `max_parallel_workers` is not 1.

### Periods

A period is written in years: `{"start_year": 1981, "end_year": 1990}` runs from 1 January to 31 December, the warm-up is at least one calendar year, and the evaluation follows it to the end of the simulation. For models other than VIC + Lohmann a period may also state `start_date` or `end_date` (ISO days), for forcing that does not start on 1 January or for a water-year window: the years are then the years of those dates, the evaluation lies inside the simulation, and `warmup_period` is `{}` when the evaluation starts with the simulation (a model started from a restart state). `configs/wrf_hydro_example.json` is such a configuration; its evaluation ends one day before the simulation, because WRF-Hydro stops at 00:00 UTC and the last day in local time (UTC-5) is incomplete. The agents see the period objects as configured.

Metrics come from the same function for every model with daily observations (`execution_protocol.score_period`), so the metric definitions in the prompts hold for all models. With monthly observations (SWAT+ example) the model runner's monthly statistics are used and the daily timing, recession and baseflow statistics are omitted. A statistic that cannot be computed is reported as unavailable, never as zero.

Days without an observation are left out of every metric. `score_period` then also leaves out the four hydrograph statistics (peak timing, peak magnitude, recession and baseflow index), which are defined on a sequence of days. For every model, [`scripts/models/scoring.py`](../scripts/models/scoring.py) then computes the four statistics on the days that have observations, taken in order, with the simulation reduced to the same days. `diagnostic_status` is then `temporal_signatures_on_days_with_observations` instead of `complete_daily_observations`, the agents see that status with `n_scored_days`, and the evaluation record also holds `n_observation_gaps`. A gap can distort only its surroundings (a recession fitted across it, the baseflow filter after it, a peak within a few days of it), so with few and short gaps the statistics are those of the complete series; with many or long gaps they should be read with care.

## Running a model other than VIC + Lohmann

`tools/run_madr.py` prepares, isolates and fingerprints VIC + Lohmann input files and refuses other models. Start them with [`tools/run_model.py`](../tools/run_model.py), which applies an LLM profile to the team configuration and starts the calibration graph:

```bash
cd MADR
python -B tools/run_model.py --team-config configs/wflow_example.json \
  --profile claude_cli --output-root /new/output/dir
```

`--mode simulate` runs the same configuration with a deterministic stand-in instead of the model, `--dry-run` makes no LLM call, and `--model <id>` replaces the profile's model id. In real mode wflow_sbm and WRF-Hydro need `xarray` and `netCDF4`, and VIC + CaMa-Flood needs `pandas` and `netCDF4`, in addition to `requirements.txt` (`pip install -r tools/requirements-models.txt`).

Before a calibration, [`tools/check_model.py`](../tools/check_model.py) runs the real model once without any LLM call: one evaluation of one station (default: the outlet) with the starting parameters everywhere. It fails on a missing input file, a model that does not run, output that does not cover the evaluation period or an unreadable observation file, and prints the metrics of that evaluation and the time of the model run:

```bash
python -B tools/check_model.py --team-config /path/to/team.json --workdir /new/check/dir
```

The initial exploration is optional and off in the shipped examples (`"initial_exploration": {"enabled": false}`; the calibration starts with round 1 at the starting values). A run that has it (`"enabled": true`, with `n_near` and `n_random` samples per station) gives the agents the ten samples with the highest NSE at each station and the values they used: add `exploration_samples` to `auxiliary_information.components`. An exploration that no agent would see is refused at the start, and so is the component without the exploration.

The samples of the initial exploration can be made by a run of their own and reused, as for VIC + Lohmann. A configuration with two rounds, no multi-candidate rounds and `--dry-run` evaluates the samples without any LLM call; a calibration with `"initial_exploration": {..., "mode": "reuse", "source": "<that run directory>"}` takes them after the identity check (inputs, sampling design, seed and exploration code) and stops before round 1 when the check fails. With a slow model this keeps the samples when a calibration has to be started again, since an interrupted run can only be resumed at the start of a round. `fixed_parameters` and files named only inside a command (the WRF-Hydro case file) are not part of the identity check.

Not available for these models: verified reuse of earlier center evaluations (every reference is evaluated), and the ablation launchers, which are defined for VIC + Lohmann.

### wflow_sbm

`KsatVer`, `f`, `SoilThickness`, `N` and `N_River` multiply the maps of `staticmaps.nc` in the station's cells; a multiplied roughness is kept inside physical limits (`wflow_param_clamps`, default 0.01 to 1.0 on land and 0.015 to 0.15 in the river). `KsatHorFrac`, `TT` and `Cfmax` are set as values. Real mode refuses a model whose `staticmaps.nc` lacks the map of a multiplied parameter.

### SWAT+

`swat.md` calibrates 15 parameters that the model keeps per HRU, soil or aquifer. The adapter can also write the five snow parameters (`scripts/models/swat.py`); for a cold basin add them to a copy of the model file.

**Parameters left out of `swat.md`.** `ovn` (Manning roughness for overland flow) and `bf_max` are not in the file, because a change of either of them through `calibration.cal` can leave the simulated flow unchanged: `bf_max` is used only where an aquifer has a two-dimensional connection to the channels, and `ovn` changes the stored roughness while the time of concentration computed from it is not computed again after the calibration parameters are read. The first depends on the set-up, the second on the source revision. The adapter can still write both. Before listing either in a copy of the model file, run the model once at each limit (`tools/check_model.py` with the value in `initial_param_center`) and compare the metrics with the run at the starting value.

With `surlag` fixed and `ovn` left out, no parameter of `swat.md` shifts surface runoff in time; `lat_ttime` delays subsurface flow only. The Leader's knowledge text says so instead of naming a parameter for a peak-timing bias.

### VIC + CaMa-Flood

Every station has its own VIC inputs and its own CaMa-Flood basin map, and both cover everything above its gauge, so a downstream station contains the cells of the stations above it. One evaluation runs VIC on the station's cells (its own cells with the candidate, the cells of every upstream station with that station's accepted soil parameters), converts the VIC fluxes to yearly runoff files, writes the candidate's `Hc`, `Hmin`, `Wc` and `Wmin` into the channel script of the basin map and lets it rebuild the channel maps, copies the channel maps of every upstream station (built from that station's accepted values) onto its reach, runs `MAIN_cmf` year by year with restart, and scores the discharge of the outlet cell. In the `CAMA_FLOOD_ONLY` phase VIC and the runoff files are made once per station and reused. [`scripts/models/cama_runner.py`](../scripts/models/cama_runner.py) lists the steps and the keys of `cama_flood_config`.

Upstream channel maps are applied from the nearest station to the most upstream one. A flux file that cannot be read, a channel script without one of the four assignments, and an outlet cell that is not a river cell stop the evaluation.

The run writes into the CaMa-Flood package: the channel script and channel maps of each basin map, `out/<station>/`, and the runoff files in `forcing_dir`. Give every run a package of its own; two runs on one package overwrite each other's maps.

### WRF-Hydro

WRF-Hydro uses the command route, so the loop has no WRF-Hydro code: `prompts/models/wrf_hydro.md` declares `"executor": "command"` and the team configuration names `scripts/models/wrfhydro_command.py` in `run_command` (see `configs/wrf_hydro_example.json`). The command reads a case file (`configs/wrf_hydro_case.example.json`: template directory, forcing, restart files, and for each station its channel feature, reaches, land cells, routing cells and groundwater buckets), writes every station's parameters into a private copy of the four mutable domain files, runs the model once and returns the evaluated station's daily discharge. `wrfhydro_runner.py` runs the model and reads its output; it averages the hourly channel output over days of UTC-5, the time zone of the example case, which is fixed in the runner.

## Sources of the knowledge text

Priorities and metric hypotheses in `wflow.md`, `swat.md` and `wrf_hydro.md` repeat statements of these sources. Where a source names the parameter but not the direction, the direction follows from the definition or equation in the model's documentation (marked "direction").

| Model | Statement | Source |
| --- | --- | --- |
| wflow_sbm | KsatHorFrac is in most cases the only tuned parameter; it and the snowfall temperature threshold are sensitive; a higher KsatHorFrac gives higher baseflow and flatter peaks | van Verseveld et al. (2024), Geosci. Model Dev. 17, 3199 |
| wflow_sbm | M (f = (theta_s - theta_r) / M) is the most important parameter once soil depth is set and determines the baseflow recession; Manning N controls the peak parts of the hydrograph; a higher KsatVer or KsatHorFrac flattens the peaks; a thicker soil decreases outflow | wflow documentation, "Calibrating the wflow_sbm model" |
| wflow_sbm | direction for f: lateral flow q = K0 tan(beta) / f (exp(-f z_i) - exp(-f z_t)); direction for N: Manning's equation | wflow documentation, "Subsurface flow routing" and kinematic wave |
| SWAT+ | CN2 first, then GW_REVAP, REVAPMN and RCHRG_DP, then the baseflow recession constant, then daily fine tuning; CN2, AWC, ESCO, EPCO and OV_N belong to surface runoff | Arnold et al. (2012), Trans. ASABE 55(4), 1491 |
| SWAT+ | Order: annual water balance, seasonal and storm variability, baseflow. High surface runoff: decrease CN (also AWC, ESCO). High baseflow: more deep percolation loss, higher GW_REVAP. Lagging flow: overestimated surface roughness (OV_N; not used in `swat.md`, see "Parameters left out of `swat.md`"). Adjust the baseflow recession parameter | SWAT Calibration Techniques (swat.tamu.edu) |
| SWAT+ | direction for alpha: it is the recession constant of the aquifer. The SWAT+ thresholds flo_min and revap_min are water-table depths, the reverse of the storage thresholds GWQMN and REVAPMN, and are therefore not given a direction | SWAT+ input documentation, aquifer.aqu |
| WRF-Hydro | Bias is most sensitive to bexp, then dksat and smcmax; NSE to bexp, dksat, smcmax and slope; definitions and ranges of the calibration parameters | NCAR WRF-Hydro calibration training material (Rafieeinasab et al., 2020) |
| WRF-Hydro | A larger channel Manning roughness lowers and delays the simulated peak | Ma et al. (2021), J. Hydrometeor. 22, 1869 |
| WRF-Hydro | slope near 1 maximises percolation to groundwater and raises streamflow, 0 stops it; Coeff and Expon control the response of the groundwater bucket | Sofokleous et al. (2023), J. Hydrol. 617, 128991 |
| WRF-Hydro | direction for the bucket: outflow = C (exp(E z / z_max) - 1) | WRF-Hydro V5.2 Technical Description |
