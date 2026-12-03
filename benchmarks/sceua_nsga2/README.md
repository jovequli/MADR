# SCE-UA and NSGA-II benchmarks

This folder contains the code of the SCE-UA and NSGA-II benchmark runs in the revised manuscript "LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration in Nested Basins" (Section 2.3.2; Text S4 of the Supporting Information). It calibrates the same VIC 5.1.0 and Lohmann routing setup as MADR and does not use an LLM.

## Calibration protocol

- The five stations are calibrated one at a time from upstream to downstream (XX, JJJ, ZK, WJB, BB), with the upstream parameters fixed at their calibrated values.
- Each station is calibrated in two phases: the six VIC parameters with 3,000 model runs, then the two routing parameters with 1,000 model runs and the VIC parameters fixed. The budgets are hard caps.
- Simulations cover 1980–1990, and the objectives are computed for 1981–1990.
- **SCE-UA** minimizes 1 − NSE with 7 complexes of 13 points (VIC) and 3 complexes of 5 points (routing), alpha = 1 and beta = 0.5. The initial population contains the default parameters. A phase may stop when the parameter range falls below 1e-7 (both phases) and the objective improves by less than 1e-7 (VIC phase); in the reported runs, every phase used its full budget. The representative solution has the lowest 1 − NSE.
- **NSGA-II** (pymoo 0.6.1.6 with its default operators) minimizes 1 − NSE and |PBIAS| with a population of 91 in the VIC phase (the default parameters and 90 random members) and 15 in the routing phase (pymoo random sampling). The representative solution is the member of the final non-dominated set with the highest NSE.
- Five runs were made per algorithm, with seeds 20260920–20260924.

## Contents

| Path | Purpose |
|---|---|
| `baseline/optimizers.py` | SCE-UA and NSGA-II with hard budget caps |
| `baseline/common_protocol.py` | Parameter ranges, rounding, and depth repair shared with MADR |
| `baseline/execution.py` | Isolated VIC and routing evaluator |
| `baseline/pipeline.py` | Station order, phases, and run records |
| `baseline/staging.py`, `prepare.py` | Input verification against `reference_manifest.json` and work-directory setup |
| `baseline/historical_core/` | Unmodified copies of the VIC and routing helpers used by MADR |
| `run_two.py`, `run_one.py` | One SCE-UA and one NSGA-II job in parallel, or a single job |
| `smoke.py` | Short real-model check of all five stations before a full run |
| `run_config.json` | Settings of the formal runs |
| `assets/` | Input preflight and the BB flow-direction file used in the manuscript runs |
| `verify_bundle.py`, `package_manifest.json` | File integrity check |

## Requirements

- Python 3.12 (the formal runs used Python 3.12.3 on Linux x86_64), NumPy 2.3.5, and pymoo 0.6.1.6 (`requirements.direct.txt`; `requirements.txt` lists the full environment used for local testing). VIC 5.1.0 reports its version as 5.0.1 because the version string was not updated in that release (`vic_version.h`).
- For real runs: the VIC 5.1.0 executable (https://doi.org/10.5281/zenodo.5781377), the Lohmann routing executable (`routing/` in this repository), and the model inputs. The model-ready inputs are provided in the companion dataset (https://doi.org/10.5281/zenodo.24047339); observed discharge is not redistributed.

## Usage

```
python verify_bundle.py                       # file integrity
python prepare.py --server2-root ARCHIVE --work-root WORK
python smoke.py --work-root WORK
python run_two.py --work-root WORK --smoke-receipt WORK/smoke_01/smoke_receipt.json
```

`ARCHIVE` is the directory that holds the archived model inputs in the layout listed in `reference_manifest.json` (`outputs/`, `docs/`, `cali_batch_test/`). `run_config.json` lists seeds 20260920–20260922; the runs with seeds 20260923 and 20260924 used the same settings.

## Provenance

- Each run records a source fingerprint, a SHA-256 digest over all `.py` files of this folder (`baseline/pipeline.py`, `source_fingerprint`). The `.py` files here are byte-identical to those of the formal runs: their fingerprint, `657362fc97511fe3811fe59cce5652d021c65aebafd0821b14c14e08ed62456d`, is the one recorded for all five NSGA-II runs and for the SCE-UA runs with seeds 20260923 and 20260924.
- The SCE-UA runs with seeds 20260920–20260922 used an earlier revision of this folder (fingerprint `026e2e3b8d463f49cf2f55d10e616a5c090d122a50f6c5c8865845cf76de3e7d`). Its run configuration differed only in the NSGA-II settings (three objectives and a VIC initial population of one default and 14 random members), and the SCE-UA settings recorded by those runs are identical to those of the later runs.
- The module docstring of `baseline/optimizers.py` predates the final NSGA-II population; the executed values are those in the code and the run records (91 in the VIC phase and 15 in the routing phase).
- The SCE-UA implementation is adapted from SPOTPY; see `THIRD_PARTY_NOTICES.md`.
- Internal deployment notes and the internal unit tests were not published. No `.py` file that runs the benchmarks was changed.

## License

MIT (see `LICENSE` at the repository root), except for the third-party notice above.
