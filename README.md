# MADR — Multi-Agent Diagnostic Reasoning for Distributed Hydrological Model Calibration

**An LLM-driven calibration loop for distributed hydrological models in nested basins: one global Leader agent reviews the measured results of every station, one Worker agent per sub-basin proposes parameter values, and code runs the simulations, decides on acceptance and keeps the records.**

![release v0.3.1](https://img.shields.io/badge/release-v0.3.1-245a96)
![5 hydrological model combinations](https://img.shields.io/badge/hydrological_model_combinations-5-6f42c1)
![Python 3.12](https://img.shields.io/badge/python-3.12-2f855a)
![MIT License](https://img.shields.io/badge/license-MIT-d97706)

[中文说明](README.zh-CN.md) · [Read the preprint](https://doi.org/10.21203/rs.3.rs-10106384/v1) · [Dataset](https://doi.org/10.5281/zenodo.24047339) · [Quick start](#quick-start) · [Hydrological models](#hydrological-models) · [What changed in v0.3.1](#release-v031)

<p align="center">
  <img src="MADR/docs/workflow.png" width="100%" alt="(a) One Leader agent exchanges guidance and run records with headwater, intermediate and outlet Worker agents, which work from upstream to downstream. (b) Within a round, each Worker agent receives its local context and proposes parameters, the model is simulated, an acceptance test compares the result with a reference, and the run records feed the Leader agent's basin-wide review, which returns guidance for the next round. (c) The calibration schedule: exploration, VIC-only, routing-only, joint." />
</p>

<p align="center"><em>The MADR framework: one Leader agent and one Worker agent per sub-basin (a), the calibration loop (b) and the calibration schedule (c). Figure of the manuscript. In this release the exploration is optional, the default acceptance test requires an NSE above the reference, and what the figure calls diagnostics is optional material that is off by default.</em></p>

> This is release **v0.3.1** ([what changed](#release-v031)). Its recommended configuration is not the configuration used in the manuscript (see [Recommended configuration](#recommended-configuration)).

## What is MADR?

Calibrating a distributed hydrological model in a nested basin means choosing parameter values for every sub-basin while the discharge at each gauge also depends on the sub-basins above it. MADR gives the reasoning in this task to LLM agents and leaves everything that can be measured or checked to code:

| Part | What it receives | What it returns |
| --- | --- | --- |
| **Leader**: one global LLM call after every round | The measured results of all stations, the round history, the accepted parameters, the basin topology and the phase state | An assessment of the basin and guidance for every station for the next round |
| **Worker**: one LLM per sub-basin, called in upstream-to-downstream order | The Leader's guidance for its station, its local history and a measured reference under the parameters currently accepted upstream | Parameter values for its own sub-basin, within what the phase allows |
| **Code** | The proposals | The simulations, the acceptance test against the reference, and the records. It never turns a measurement into a label, a diagnosis or a suggested parameter move |

Leader and Worker are stateless calls with fixed prompts and structured JSON output contracts. Code assembles their context from saved records: static parameter knowledge and basin topology, combined with the round history, the accepted parameters and the phase state. The hydrological model and the LLM are both replaceable: a model is one file plus a way to run it, and an LLM is reached through its API or through an isolated local CLI.

<p align="center">
  <img src="MADR/docs/llm_sockets.png" width="100%" alt="The Worker and the Leader are LLM sockets with JSON input and JSON output that Claude, Gemini or another LLM can fill. Previous guidance enters the Worker socket; its output goes to the model simulation and the evaluation; the Leader socket returns the next guidance. Both sockets read a static context (parameter knowledge, exploration summary, basin topology) and a dynamic context (round history, accepted parameters, phase state)." />
</p>

<p align="center"><em>Leader and Worker as replaceable LLM sockets that read a static context and the records of the run. Figure of the manuscript; in this release the exploration summary is optional.</em></p>

## How a calibration runs

- **Phases.** A model file splits the calibration into phases, each of which may change a subset of the parameters. VIC + Lohmann has a VIC-only, a routing-only and a joint phase.
- **A round.** Workers act in upstream-to-downstream order. Each one uses the Leader's guidance from the previous round, its local history and a measured reference, and proposes one candidate, or one per strategy in a multi-candidate round.
- **Acceptance.** Code runs every candidate, selects the one with the highest NSE and compares it with the reference under the same upstream parameters. A candidate that changes a parameter is accepted when its NSE is above that of the reference.
- **Review.** The accepted parameters and the measured results of the round feed the Leader's review, whose guidance is used in the next round.
- **Result.** After the last phase, a final round confirms the selected parameter set. The result is one complete basin-wide parameter set, that of the round with the highest mean station NSE.

```text
Leader's review of round r-1 ──► guidance for every station
        │
        ▼
round r, upstream to downstream, each station under the parameters accepted upstream:
  ├─ Worker 1 (most upstream) ──► candidates ──► model runs ──► acceptance test
  ├─ Worker 2                 ──► candidates ──► model runs ──► acceptance test
  ├─ ...
  └─ Worker N (outlet)        ──► candidates ──► model runs ──► acceptance test
        │
        ▼
measured results of all stations ──► Leader ──► guidance for round r+1
```

## What this repository provides

1. **One calibration loop for every model** ([MADR/scripts/](MADR/scripts/)): the per-station procedure above as a LangGraph graph that can be resumed at the start of a round.
2. **Five model definitions with their adapters** ([MADR/prompts/models/](MADR/prompts/models/), [MADR/scripts/models/](MADR/scripts/models/)), and a command route for other models.
3. **LLM access through APIs or through isolated local CLIs** (Claude Code, Codex), with the usage of every call recorded.
4. **A record of what a result rests on**: every LLM request and reply, every evaluation, fingerprints of code, prompts, configuration and inputs, an audit at the end of the run, a convergence plot and an archiver.
5. **The controls of the manuscript**: SADR and a catalog of 19 ablation configurations.
6. **Offline tests** that run the real graph with simulated hydrology and fake CLIs, without a hydrological model, basin data or an LLM.

## Hydrological models

MADR has been tested with the hydrological models below on real basins. A team configuration selects one with `model_combination` (or `model_file` for a model file kept elsewhere):

| `model_combination` | Model | Phases | Parameters |
| --- | --- | --- | ---: |
| `vic_routing` (default) | Three-layer VIC, ARNO baseflow, Lohmann routing | VIC-only, routing-only, joint | 8 |
| `swat` | SWAT+ | one | 15 |
| `wflow` | wflow_sbm | one | 8 |
| `wrf_hydro` | WRF-Hydro, National Water Model configuration | one | 10 |
| `vic_cama_flood` | Three-layer VIC with CaMa-Flood routing | VIC-only, CaMa-Flood-only, joint | 10 |
| … | Other models | … | … |

Before a calibration with a model other than VIC + Lohmann, run `tools/check_model.py` once: it runs the model a single time without an LLM call and fails on a missing input file, a model that does not run, or output that does not cover the evaluation period. A VIC + CaMa-Flood run writes into the CaMa-Flood package (channel script, channel maps, `out/<station>/`) and into `forcing_dir`; give every run a package of its own.

### What a model needs

The loop has no code for a particular model. A model is defined by:

```text
MADR/prompts/models/<name>.md        # the model file
├── model_spec                       # JSON: parameters (range, default, scale), phases, how the model is run
├── refined_worker_system            # what the Worker is told about the parameters
└── refined_leader_system            # what the Leader is told about the parameters
MADR/configs/<team>.json             # stations and topology, periods, observation files, phase lengths
<your wrapper command>               # only without a built-in adapter: writes the parameters into the
                                     # model's inputs, runs it and returns the daily discharge
```

[MADR/docs/models.md](MADR/docs/models.md) describes the model file, how an evaluation is defined for whole-basin models, the sources of the knowledge text and how to add a model.

## Quick start

Linux, Python 3.12 and the packages in [requirements.txt](requirements.txt); the offline way also runs on macOS. Tested on Linux x86_64 with Python 3.12.3 and the versions pinned in [MADR/tools/requirements-linux.txt](MADR/tools/requirements-linux.txt).

Three ways in, depending on what you want to do.

### 1. Offline: no hydrological model, no LLM

The tests and a simulated calibration run the real graph with simulated hydrology, fake `claude` and `codex` commands that follow the output contracts, and stand-ins for model programs:

```bash
bash tests/run_local_checks.sh                  # unit tests + capture audit of the installed CLIs
bash tests/run_local_checks.sh --real claude    # + a short simulated run through the real CLI

cd MADR
python -B tools/local_test.py --out /tmp/madr_offline --dry-run    # a simulated two-station calibration, no LLM call
```

The first command calls no model. See [tests/README.md](tests/README.md).

### 2. VIC + Lohmann: the launcher that prepares and fingerprints the inputs

Compatible VIC and routing executables are needed; the routing executable `rout` can be built from [routing/](routing/README.md).

1. Prepare an input binding from [MADR/configs/input_binding.example.json](MADR/configs/input_binding.example.json): your model-input and executable paths.
2. Edit [MADR/configs/settings.json](MADR/configs/settings.json): the binding file and the output directory. `key_file` is optional: a file of `NAME=value` lines for the API keys; delete the entry when the keys come from the environment.
3. Edit the launch file [MADR/configs/MADR_run.json](MADR/configs/MADR_run.json). Give each independent run a unique `run_name` and a distinct `random_seed` in the team configuration it names.
4. Supply the API key of the selected profile (`ANTHROPIC_API_KEY` for the default profile) through the environment or the key file. Never put credentials in tracked files. The CLI profiles need no API key (see [LLMs](#llms)).

From the `MADR/` directory:

```bash
python -B tools/run_madr.py --config configs/MADR_run.json --action validate
python -B tools/run_madr.py --config configs/MADR_run.json --action prepare
python -B tools/run_madr.py --config configs/MADR_run.json --action run
python -B tools/run_madr.py --config configs/MADR_run.json --action summarize
```

`validate` checks configuration and budgets. `prepare` checks the physical inputs and creates an isolated workspace with a source snapshot. Neither runs a model or calls an LLM. `run` starts the calibration from the prepared snapshot; existing run directories are not overwritten. Use a new run name after changing a prepared configuration.

The five-station configurations are Huai River examples. For another basin, update station IDs, physical bindings, flux prefixes, the acyclic single-outlet topology and the periods together.

### 3. Another model: wflow_sbm, SWAT+, WRF-Hydro, VIC + CaMa-Flood or your own

```bash
python -B tools/check_model.py --team-config /path/to/team.json                  # one model run, no LLM
python -B tools/run_model.py --team-config /path/to/team.json \
  --profile claude_cli --output-root /new/output/dir
```

Start from the `*_example.json` file of the model in [MADR/configs/](MADR/configs/). Real mode of these models needs a few more packages ([MADR/tools/requirements-models.txt](MADR/tools/requirements-models.txt)). [MADR/docs/models.md](MADR/docs/models.md) describes the adapters and how to add a model.

## Recommended configuration

[MADR/configs/MADR_recommended.json](MADR/configs/MADR_recommended.json), which `MADR_run.json` selects, and every `*_example.json` use:

- no initial exploration: the calibration starts in round 1 from the starting values;
- three auxiliary components, none of which depends on the hydrological model: `stagnation_count` (per station, the number of rounds without improvement), `coverage_directions` (per station and parameter, how often each direction was tried and accepted and what the accepted moves gained) and `step_rule` (one sentence: after an accepted change, continue in the same direction with a larger step until a trial is rejected or a bound is reached); see [MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md);
- acceptance rule `higher`;
- 90 rounds for VIC + Lohmann: 50 VIC-only, 30 routing-only and 10 joint. Fifteen rounds evaluate three candidates and the other 75 one, which gives **120 evaluations per station**, the initial evaluation at the starting values and the final confirmation included.

A downstream proposal is compared with the station's accepted parameters under the same accepted upstream parameters. A verified identical-input result is reused when available; otherwise a reference evaluation is added and counted separately, so 120 is the base budget and not a guaranteed total of model runs. Routing-only evaluations reuse fixed VIC fluxes; candidate evaluations and executable launches are reported separately.

**The initial exploration is optional.** `"initial_exploration": {"enabled": true, "n_near": 10, "n_random": 40}` evaluates 50 samples per station before round 1 ([MADR/configs/MADR_90round.json](MADR/configs/MADR_90round.json); a launch file for it also states `"exploration": {"mode": "fresh"}` or a bundle to reuse). The agents then see the samples in one of two forms: `exploration_samples`, the ten samples with the highest NSE at each station and the values they used, or `exploration_directions`, a "higher" or "lower" label per parameter as in the manuscript (VIC + Lohmann only). A run with the exploration needs exactly one of the two.

**Acceptance.** `"acceptance_rule": "higher"` rejects a candidate that changes a parameter without raising NSE. Under `"not_lower"`, the rule of the manuscript, a tie is accepted, so a parameter without any effect on the scored discharge can be moved step by step to a bound of its range ([MADR/docs/models.md](MADR/docs/models.md), "How an evaluation is defined").

**Early end of a phase.** Set `patience_rounds` (and optionally `patience_min_delta`) for a phase in `phase_config.pipeline`: once the mean station NSE has not exceeded the best value of that phase by more than `patience_min_delta` for that many rounds, the run moves to the next phase, or to the final confirmation after the last one. Multi-candidate rounds and rounds with failed evaluations are not counted. The VIC + Lohmann configurations set `patience_rounds` to `null`. `tools/run_madr.py` accepts fixed budgets only; early phase ends are available through `tools/run_model.py`.

**Multi-candidate rounds.** A Worker is asked for one proposal per strategy. Three strategies are defined (conservative, moderate, bold), so `mc_candidates` is 1 to 3. Each section `graph_mc_<name>` of [MADR/prompts/framework.md](MADR/prompts/framework.md) is one strategy. Every candidate is evaluated, also when several strategies return the same parameters; `"reuse_identical_candidates": true` runs the model once for such a set.

**The configuration of the manuscript** is `MADR_90round.json` with the six components `stagnation`, `exploration_directions`, `rule_text`, `rule_hints`, `cross_station`, `global_score` in place of `exploration_samples`, and `"acceptance_rule": "not_lower"` ([MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)).

## LLMs

MADR does not depend on a particular LLM. The prompts, schedule, acceptance test and budget are the same for every LLM that returns the required JSON output. The models are third-party products that MADR only calls: which models exist and can be called is decided by their providers, so use the model identifiers your provider currently offers.

An LLM is reached through one of five interfaces. A launcher profile (`api_profile` in the launch file, `--profile` on the command line) selects the interface with its endpoint and request settings:

| Interface | Profiles | Credential |
| --- | --- | --- |
| Anthropic Messages API format | `anthropic_cached` (default; caches the system prompt), `anthropic_default` | `ANTHROPIC_API_KEY` |
| OpenAI Chat Completions API format | `ds_default` (DeepSeek endpoint) | `DEEPSEEK_API_KEY` |
| Google Gemini API | `gemini_default` | `GEMINI_API_KEY` |
| Claude Code CLI | `claude_cli`, `claude_cli_login` | A token in `CLAUDE_CODE_OAUTH_TOKEN`, or the saved login |
| Codex CLI | `codex_cli` | The saved login of the CLI |

What to change:

- **Another model.** Add `"model": "<model id>"` to the launch file (`--model` for `tools/run_model.py`, `tools/local_test.py` and `ablations/make_batch.py`). The model identifier stored in a profile is only a default.
- **Another provider.** Many providers offer the Anthropic or the OpenAI format for their own models. Add one entry to `API_PROFILES` in [MADR/tools/linux_common.py](MADR/tools/linux_common.py): the format (`"provider": "anthropic"` or `"openai"`), the endpoint, the name of the environment variable that holds the key, and the model (example below).
- **Another CLI** needs an adapter of its own in [MADR/scripts/llm_cli.py](MADR/scripts/llm_cli.py), because the isolation is specific to each CLI.

A profile entry for another provider:

```python
'my_profile': {'provider': 'openai', 'model': '<model id>', 'api_key_env': 'MY_PROVIDER_API_KEY',
               'base_url': 'https://<endpoint>/v1',
               'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
```

Before using a new profile, run a short simulated calibration through it (no hydrological model, about 20 LLM calls): `python -B tools/local_test.py --out <new directory> --profile my_profile` from `MADR/`.

Keys are read from environment variables or from the key file; do not put them in tracked files. A reply is accepted only when it finished normally and satisfies the output contract. Failed or invalid replies are retried, five attempts by default (`llm_failure_policy.max_attempts`). When no usable reply arrives, the station holds its accepted parameters for that call; code never invents a direction. The records distinguish Leader holds, Worker candidate slots held by code, and affected rounds.

The profiles use the provider's default thinking setting and send no temperature. Requests use the proxy settings of the environment when present; DeepSeek child processes bypass proxies. The token summary counts the tokens of every interface; its cost reference uses fixed prices of the default endpoints and does not apply to another provider.

### CLI transport

The CLI profiles send each request through the local CLI as one tool-less, single-turn call ([MADR/scripts/llm_cli.py](MADR/scripts/llm_cli.py)). `claude_cli` also gives Claude Code an empty configuration directory, because a saved login makes it add the account e-mail to every request; that profile needs a token made once with `claude setup-token` in `CLAUDE_CODE_OAUTH_TOKEN`.

Usage: each attempt in `llm_calls.jsonl` holds the CLI's own usage record and the isolation record; what the harness still adds to a request is measured once per run and stored in `provenance/cli_harness_overhead.json`; the token summary (`tools/run_madr.py --action summarize`, or `tools/summarize_token_usage.py <run directory>`) counts the usage records of both CLIs by role, phase and round and states that overhead per call and as an estimated total; `final_summary.json` lists the CLI versions that answered. [MADR/docs/cli_isolation.md](MADR/docs/cli_isolation.md) lists every setting, what remains different from a direct API call, and the audit command:

```bash
python -B tools/cli_harness_audit.py --legacy          # from MADR/; calls no model
```

## Ablations and SADR

The [catalog](ablations/README.md) contains **19 configurations** besides the references:

- structure, information and procedure: **S1–S3, I1, I4, I5, I6, P1–P4**;
- budget and phase lengths: **H1–H5**;
- SADR controls: **SADR-E, SADR-D, SADR-ED**.

Eighteen use the shared runtime through `ablations/run_ablation.py`; [S3](ablations/S3_single_global_agent/README.md), one global agent in place of the Leader–Worker organization, has its own entry. The arms are defined against `MADR_90round.json` and `SADR_90round.json`, not against the recommended configuration. The [protocol identifier](ablations/PROTOCOL_VERSIONS.md) binds each label to one implementation. The optional components are a setting of the team configuration, not arms of the catalog; the manuscript's ablations I3 and I2 are selected that way ([MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)).

SADR, the control of the manuscript, keeps the Leader and replaces each Worker LLM with a rule-based executor: steps from the Leader's direction and magnitude, a step decay, and an escape procedure after ten rounds without improvement. It runs on the shared code with [MADR/configs/SADR_run.json](MADR/configs/SADR_run.json), for VIC + Lohmann only; see [SADR/README.md](SADR/README.md).

## Outputs

Results of `tools/run_madr.py` are stored under `settings.work_root/run_name/runs/run_name/`; `tools/run_model.py` writes to `--output-root`. The main outputs are `final_summary.json`, `representative_result/`, the round records, `native_audit/` and `llm_calls.jsonl`. The representative result is **one complete basin-wide parameter set, that of the round with the highest mean station NSE**; it is not a combination of station optima selected independently.

At the end of a run a convergence plot, `convergence.png`, is written to the run directory: NSE of every station by round, the mean station NSE, and the rejected candidates. It needs `matplotlib` (`pip install matplotlib`); without it the plot is skipped and the run is unaffected. For an existing run: `python -m scripts.plot_convergence --run-dir <run directory>` from `MADR/`.

Each run keeps a LangGraph checkpoint database, `langgraph_checkpoints.db`, for resuming at the start of a round. It can exceed 10 GB for a 90-round run. The archiver shrinks a finished run directory and keeps everything that cannot be made again (the LLM calls, provenance, ledgers, round records, audit and exported results): it replaces the checkpoint database by a compact compressed copy, gzips the daily routing series kept for each round, and deletes working directories and caches. It prints its plan and changes nothing without `--apply`; an unfinished run is refused. From `MADR/`:

```bash
python -m scripts.archive_run --run-dir <run directory>            # plan only
python -m scripts.archive_run --run-dir <run directory> --apply
```

An archived run cannot be resumed.

## Reproducibility

`prepare` records source, prompt, configuration and input fingerprints of the run and freezes a source snapshot (its manifest names the release, `MADR_v0.3.1`); `run_manifest.json` of a run records the acceptance rule and whether the exploration ran. The formal runs used Linux x86_64 with Python 3.12.3, numpy 2.3.5 and the pins in [MADR/tools/requirements-linux.txt](MADR/tools/requirements-linux.txt); the launcher sets `PYTHONHASHSEED=0`.

An exploration bundle records the Python and numpy versions and a hash of the numerical source code, and is accepted for reuse only when they match. v0.3.1 changed `MADR/scripts/vic_runner.py`, which is part of that hash, so bundles made by earlier code are not accepted; run a fresh exploration.

Retain the run records, the actual evaluation counts, the token usage and the frozen source snapshot with experimental results.

## Repository layout

```text
.
├── README.md, README.zh-CN.md
├── LICENSE
├── requirements.txt
├── MADR/
│   ├── configs/                 # launch settings, periods, station topology, parameter bounds and budgets
│   ├── prompts/
│   │   ├── framework.md         # prompt text shared by all models; names no model, parameter or phase
│   │   └── models/              # one file per hydrological model: parameters, phases, expert knowledge
│   ├── schemas/                 # Leader and Worker output contracts
│   ├── scripts/                 # the calibration loop, the run archiver and the convergence plot
│   │   ├── models/              # model adapters and runners
│   │   └── auxiliary/           # the optional components
│   ├── tools/                   # run_madr.py (VIC + Lohmann), run_model.py (other models), check_model.py,
│   │                            # local_test.py, cli_harness_audit.py, summarize_token_usage.py
│   └── docs/                    # models.md, auxiliary_information.md, cli_isolation.md, figures
├── SADR/                        # how SADR runs on the shared code
├── ablations/                   # the ablation catalog
├── routing/                     # Lohmann routing source for the rout executable
└── tests/                       # offline tests, fake CLIs, stand-in LLM endpoint, toy model
```

## Release v0.3.1

Changes since v0.3.0.

**One loop for every model**

- Every model is calibrated by the same per-station procedure: one evaluation of one station under the accepted parameters of the stations above it, accepted against a reference with the same upstream parameters. In v0.3.0, SWAT+ and wflow_sbm evaluated all stations' candidates in one run and accepted the bundle as a whole by a basin-wide objective.
- The only basin-wide number is the unweighted mean of the station NSE values. The composite score J_total is no longer part of the loop; it remains as an optional item shown to the Leader.
- A model is one file, `MADR/prompts/models/<name>.md` (parameters, phases, expert knowledge), instead of six prompt files and an executor class. A model without a built-in adapter runs through an external command, with no change in this package. WRF-Hydro was added this way.
- The metrics of all models come from one function. A station with missing observation days keeps its four hydrograph statistics, computed on the days that have observations.

**What the agents receive**

- Code passes measured values only. The diagnostic-rule table, trend and stagnation labels, parameter hints, cross-station hypotheses and J_total are optional components that are off by default ([MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)).
- The recommended configuration adds three components that do not depend on the hydrological model: the count of rounds without improvement, counts of the search by parameter and direction, and a step rule.

**Three changed defaults**

| Setting | v0.3.1 | v0.3.0 |
| --- | --- | --- |
| Initial exploration | off; optional | 50 samples per station |
| Acceptance of a candidate that changes a parameter | NSE above the reference (`"acceptance_rule": "higher"`) | NSE not below the reference (`"not_lower"`) |
| Attempts per LLM call before the station holds its parameters | 5 | 3 |

**LLM access**

- The Claude Code and Codex CLIs are called in stricter isolation. v0.3.0 replaced the system prompt and switched the tools off; v0.3.1 also keeps out memory files, project instructions, user settings, MCP servers, skills, hooks and session history, runs every call in an empty directory with an allow-listed environment (for Claude Code also with an empty configuration directory), replaces Codex's built-in agent prompt instead of adding to it, and refuses a reply that used a tool or more than one turn.
- CLI usage is accounted for: every attempt stores the CLI's own usage record and the version that answered, each run measures once what the CLI harness still adds to a request, and the token summary counts the CLI usage by role, phase and round and states that overhead ([MADR/docs/cli_isolation.md](MADR/docs/cli_isolation.md)).
- A provider is selected by its request format: another provider that offers the Anthropic or the OpenAI format is one profile entry (see [LLMs](#llms)).

**Other**

- SADR is a mode of the shared code (`"method": "SADR"`); the separate copy of the scripts in `SADR/` is gone. v0.3.1 is the last release that provides the complete SADR code. Unless a later release states otherwise, SADR remains unchanged and the SADR of this release is the one to use.
- The run archiver and the convergence plot work on the run directory of this release (see [Outputs](#outputs)).
- The end of a VIC run is noticed at once (it was noticed at the next 20-second poll).
- The offline tests run the real graph with simulated hydrology, fake CLIs, a stand-in LLM endpoint and stand-in model programs.

**Not carried over from v0.3.0**

- the configurations `vic_routing_bengbu.json`, `vic_cama_flood_songhua.json`, `swat_yellow.json`, `wflow_nested.json` and `_template.json` (replaced by the `*_example.json` files and `MADR_recommended.json`);
- `reuse_runoff` and `converter_script` of the CaMa-Flood configuration;
- the launcher profiles of further providers (another provider is now a profile entry, see [LLMs](#llms)).

## Related resources

- **Preprint (Version 1):** [LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration](https://doi.org/10.21203/rs.3.rs-10106384/v1), Research Square
- **Dataset (latest version, Zenodo):** [10.5281/zenodo.24047339](https://doi.org/10.5281/zenodo.24047339)
- **Documentation in this repository:** [hydrological models](MADR/docs/models.md) · [optional information for the agents](MADR/docs/auxiliary_information.md) · [CLI isolation](MADR/docs/cli_isolation.md) · [ablations](ablations/README.md) · [SADR](SADR/README.md) · [tests](tests/README.md)

## Citation

If you use MADR, please cite the preprint:

> Yichen Zhao, Ziwei Li, Liujun Zhu, Junliang Jin, Jianyun Zhang. *LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration*. Research Square, Preprint (Version 1), 22 June 2026. https://doi.org/10.21203/rs.3.rs-10106384/v1

```bibtex
@misc{zhao2026madr,
  title     = {LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration},
  author    = {Zhao, Yichen and Li, Ziwei and Zhu, Liujun and Jin, Junliang and Zhang, Jianyun},
  year      = {2026},
  publisher = {Research Square},
  note      = {Preprint, Version 1},
  doi       = {10.21203/rs.3.rs-10106384/v1},
  url       = {https://doi.org/10.21203/rs.3.rs-10106384/v1}
}
```

## License

The framework is released under the [MIT License](LICENSE). The Fortran code in [`routing/`](routing/README.md) is the Lohmann routing model originally distributed by the University of Washington VIC group, with the local changes documented there; treat that subtree as governed by its upstream provenance.
