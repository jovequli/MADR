#!/usr/bin/env python3
"""Five-station real-model smoke, including fixed-flux routing; output is new only."""
import os
for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"
import argparse
import json
from pathlib import Path
from baseline.pipeline import run_smoke, require_real_runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--output-name", default="smoke_01")
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    root = Path(args.work_root).resolve()
    output = (root / args.output_name).resolve()
    if root not in output.parents:
        parser.error("Smoke output must be new and inside work-root")
    staged = json.loads((root / "staged_manifest.json").read_text())
    if Path(staged["work_root"]).resolve() != root:
        parser.error("Work-root differs from the prepared manifest")
    if not args.mock:
        from baseline.staging import verify_staged
        require_real_runtime(staged)
        verify_staged(staged)
    config = json.loads(Path(__file__).with_name("run_config.json").read_text())
    run_smoke(staged, config, output, mock=args.mock)


if __name__ == "__main__":
    main()
