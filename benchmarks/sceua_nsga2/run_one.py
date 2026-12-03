#!/usr/bin/env python3
"""One algorithm job. Normally called by run_two.py."""
import os
for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"
import argparse
import json
from pathlib import Path
from baseline.execution import digest, save_new_json
from baseline.pipeline import run_algorithm, source_fingerprint, require_real_runtime
from baseline import common_protocol as cp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--config", default=str(Path(__file__).with_name("run_config.json")))
    parser.add_argument("--algorithm", choices=["sceua", "nsga2"], required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--smoke-receipt")
    parser.add_argument("--mock", action="store_true", help="Tests only; never launches a model")
    args = parser.parse_args()
    work = Path(args.work_root).resolve()
    output = Path(args.output).resolve()
    if work not in output.parents:
        parser.error("Output must be a new descendant of work-root")
    if output.exists() or output.is_symlink():
        parser.error("Output already exists; it will not be modified")
    staged = json.loads((work / "staged_manifest.json").read_text())
    if Path(staged["work_root"]).resolve() != work:
        parser.error("Work-root differs from the prepared manifest")
    config = json.loads(Path(args.config).read_text())
    if not args.mock:
        from baseline.staging import verify_staged
        runtime = require_real_runtime(staged)
        verify_staged(staged)
        if not args.smoke_receipt:
            parser.error("Real model smoke receipt required before long optimization")
        receipt = json.loads(Path(args.smoke_receipt).read_text())
        if (not receipt.get("ok") or receipt.get("mock") or
                receipt.get("staged_manifest_sha256") != digest(staged) or
                receipt.get("protocol_sha256") != cp.protocol_hash() or
                receipt.get("runtime_environment") != runtime or
                receipt.get("source_fingerprint") != source_fingerprint(Path(__file__).parent)):
            parser.error("Smoke receipt does not certify this source/input/protocol")
    try:
        run_algorithm(staged, config, args.algorithm, output, mock=args.mock)
    except BaseException as exc:
        if output.is_dir():
            save_new_json(output / "FAILED.json", {"type": type(exc).__name__, "message": str(exc)})
        raise


if __name__ == "__main__":
    main()
