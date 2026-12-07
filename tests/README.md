# Checks

Two levels. The local checks need no VIC, no basin data and, in their default form, no model call. The server checks use the real hydrological model.

## Local checks (Mac or Linux)

```bash
bash tests/run_local_checks.sh                    # from the repository root
```

The script creates `.venv/` with Python 3.11 or newer (the pinned versions are for 3.12), installs `langgraph`, `langgraph-checkpoint-sqlite` and `numpy`, and writes everything into a new report directory next to the repository (`../local_check_<time>/`, or `--report DIR`). `summary.txt` in that directory is the result; the exit status is 0 when every step that ran passed.

| Step | What runs | Model calls |
| --- | --- | --- |
| 1 | `python -m unittest discover -s tests`: the real graph with simulated hydrology and fake `claude`/`codex` commands; every ablation arm; SADR; every hydrological model; the isolation arguments of both CLI adapters; the two API formats against a local stand-in endpoint; the token summary | none |
| 2 | `tools/cli_harness_audit.py --legacy` for each installed CLI: the CLI is pointed at a recording endpoint on 127.0.0.1 with a dummy credential, and the request it would send is compared with the documented residual | none |
| 3 | only with `--real claude`, `--real codex` or `--real both`: `tools/local_test.py`, 2 stations and 6 rounds with simulated hydrology and real model replies through the isolated CLI | about 20 |

Expected in `summary.txt`:

- step 1: `PASS  offline unit tests (Ran 101 tests ...)`, one test skipped (the H1–H5 arms need several GB of temporary disk; run them with `MADR_TEST_SENSITIVITY=1`). Fourteen more tests are skipped where optional packages are not installed, as in the environment this script creates: without `netCDF4` or `pandas`, one that drives the WRF-Hydro runner on a small synthetic domain and eight that drive VIC + CaMa-Flood in real mode with stand-in programs; without `matplotlib`, one that looks at the written convergence plot; without the `anthropic` and `openai` packages, four that send requests in the two API formats to a local stand-in endpoint. To run them, `pip install pandas netCDF4 matplotlib anthropic openai` in `.venv/` and repeat;
- step 2, Claude Code: `isolated (subscription auth, neutral configuration) | PASS` with three residual items (billing header, identity sentence, environment message); `isolated (subscription auth, saved login's configuration) | PASS` with one more item, the account e-mail reminder, when a login is saved on the machine; the `legacy` block is a comparison and lists what a plain `claude -p` call sends from the repository directory;
- step 2, Codex: `isolated (subscription auth) | PASS` with the two fixed tool definitions as residual;
- step 3: `RESULT: PASS` of the local test, with `fallback_recoveries: 0` and a `harness_overhead_input_tokens_per_call` value.

Step 2 fails when the installed CLI sends anything outside the documented residual, for example after a CLI update. The log `2_audit_<cli>.log` shows the offending text under `UNEXPECTED`.

### Real smoke run through Claude Code

Profile `claude_cli` gives the CLI an empty configuration directory, so it needs a subscription token instead of the saved login:

```bash
claude setup-token                      # once, interactive
export CLAUDE_CODE_OAUTH_TOKEN=...      # the printed token
bash tests/run_local_checks.sh --real claude
```

`--claude-login` uses the saved login instead (profile `claude_cli_login`). It needs no token; Claude Code then adds the account e-mail to every request. See [../MADR/docs/cli_isolation.md](../MADR/docs/cli_isolation.md).

For Codex, pass the model your account offers: `--real codex --codex-model <id>`. The profile's model and effort `medium` are placeholders; edit `codex_cli` in [../MADR/tools/linux_common.py](../MADR/tools/linux_common.py) before formal runs. Codex refuses to run while `~/.codex/AGENTS.md` exists, because no option keeps that file out of the request.

### Single commands

```bash
python -m unittest discover -s tests -v                                   # repository root
cd MADR
python -B tools/cli_harness_audit.py --legacy --out /tmp/madr_audit
python -B tools/local_test.py --out /tmp/madr_smoke --profile claude_cli
python -B tools/local_test.py --out /tmp/madr_dry --dry-run --stations all --pipeline 50:11:3,30:5:3,10:0:0
python -B tools/local_test.py --out /tmp/ab_S1 --ablation S1 --profile claude_cli
```

`--dry-run` makes no LLM call: every decision is the hold-center fallback. The 90-round dry run writes a checkpoint database of more than 10 GB; delete the output afterwards.

`tests/test_models.py` compares the requests of a fixed `vic_routing` run with `tests/golden/vic_routing_requests.json`. It fails whenever the agents would see different text. After an intended prompt change, regenerate the file with `python tests/test_models.py --write-golden` and review the diff of the prompt, not of the hash. The optional reuse of identical candidates (`reuse_identical_candidates`) is tested with the deterministic toy model, where a run with and a run without it must send the same requests. In simulate mode the option changes scores, because the stand-in's noise depends on the candidate number.

`tests/test_vic_cama_flood.py` drives the VIC + CaMa-Flood adapter in real mode on a nested two-station domain with stand-ins for VIC, the channel script of the basin map and `MAIN_cmf`: every file the adapter writes for the real programs is written and read back (composite soil file, yearly runoff files, channel script, channel maps of the upstream station, namelists with restart), and a six-round calibration runs through the three phases. The runoff files are compared with those of a reference conversion kept in the test.

`tests/test_run_tools.py` covers the two tools for a finished run. The convergence plot: the plotted station lines are the accepted states (their mean equals the mean station NSE the run recorded for every round), every other evaluated candidate is a rejected one, and a missing `matplotlib` only skips the plot. The archiver, on a copy of a simulated run to which files are added where a real VIC + Lohmann run leaves routing series, working directories and the flux cache: the plan alone changes nothing; after `--apply` those files are compressed or gone, every other file is byte for byte what the run wrote, the compact checkpoint copy opens, the checksum file lists every remaining file and nothing outside the run directory is touched; a directory that is not a run, an unfinished run and a run with an incomplete audit are refused.

`tests/test_ablations.py` also runs SADR and its three arms in simulate mode: only the Leader calls the LLM, and every station writes an escape record in every round.

`tests/test_auxiliary.py` covers the optional information for the agents ([../MADR/docs/auxiliary_information.md](../MADR/docs/auxiliary_information.md)). With the six components of the manuscript on, the requests of a fixed run must equal those of the manuscript version of MADR, whose fingerprint is in `tests/golden/manuscript_requests.json`; that file is a record made with `tests/make_manuscript_golden.py` from the manuscript code and is not regenerated from this code. The fake CLI answers these runs in the mode `stable_seed`, in which a reply depends only on who is asked and in which round, so that two versions of the request text follow the same trajectory. With one component on, only its own material may appear in the requests and the rest must still be archived. Counts shown to the agents are compared with a count made from the result and acceptance files of the same run, which the components do not read. The initial exploration is optional and has two forms: a run with it must have exactly one of them and a run without it neither, and the sentences about the exploration are sent only with it.

`tests/test_llm_api.py` covers the two API formats that other providers also offer. A profile for a local stand-in endpoint (`tests/stub_llm_server.py`) is added to the launcher's table, once in the Anthropic Messages format and once in the OpenAI Chat Completions format, and a short simulated calibration runs through each; the test reads what the endpoint received (path, key header, no temperature) and requires the token summary to read the run. A reply that did not finish normally is refused in both formats, and `tools/run_madr.py --action validate` accepts a launch file that names such a profile. Nothing leaves the machine.

## Server checks (Linux, real VIC and routing)

1. Install: Python 3.12 and `pip install -r requirements.txt`. For a CLI profile, install the CLI and make its login available: `CLAUDE_CODE_OAUTH_TOKEN` in the shell or in the external key file for `claude_cli`; a saved login for `claude_cli_login` and `codex_cli`. A proxy must be exported in the shell (`HTTPS_PROXY`); the CLI's own settings file is not read.
2. Repeat the local checks on the server: `bash tests/run_local_checks.sh`, then once with `--real claude` (or `codex`).
3. Fill in `MADR/configs/input_binding.example.json` (copy it outside the repository) and `MADR/configs/settings.json`.
4. Smoke run with the real model (VIC + Lohmann): 5 rounds and 6 exploration samples per station, up to 81 model evaluations and 40 LLM calls for the five-station example. The smoke configuration keeps the initial exploration so that this path is exercised too.

```bash
cd MADR
python -B tools/run_madr.py --config configs/MADR_smoke_run.json --action validate
python -B tools/run_madr.py --config configs/MADR_smoke_run.json --action prepare
python -B tools/run_madr.py --config configs/MADR_smoke_run.json --action run
python -B tools/run_madr.py --config configs/MADR_smoke_run.json --action summarize
```

`MADR_smoke_run.json` selects `claude_cli`; change `api_profile` for another transport and give every run a new `run_name`. The run passed when `launcher_receipt.json` in the work directory has `status: completed` (`completed_degraded` means at least one LLM call fell back to holding the center) and `final_summary.json` has `audit_complete: true`. Its scores are not calibration results.

5. Formal run: `configs/MADR_run.json` (the recommended configuration) with the profile of your choice.

For another model, step 4 is `python -B tools/check_model.py --team-config <team configuration>` (one model run, no LLM call) and the run is started with `tools/run_model.py`; see [../MADR/docs/models.md](../MADR/docs/models.md).

## What the fake CLIs are

`tests/fake_cli/claude` and `tests/fake_cli/codex` accept the adapters' arguments, record how they were called, and answer like a model that follows the output contracts. `FAKE_CLI_MODE` selects a failure (`error`, `garbage`, `two_turns`, `truncated`, `tool_use`). They exist so that the transport, the retry and hold-center paths, and the whole calibration loop can be tested without a model.
