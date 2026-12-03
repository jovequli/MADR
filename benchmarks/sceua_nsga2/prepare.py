#!/usr/bin/env python3
"""Verify archive inputs and prepare an isolated, new work directory; no models run."""
import sys
sys.dont_write_bytecode = True
import argparse
import json
from baseline.staging import stage, StageError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server2-root', required=True, help='Unpacked from server2 directory, containing outputs/docs/cali_batch_test')
    parser.add_argument('--work-root', required=True, help='NEW directory outside the archive; path must have no whitespace or #')
    parser.add_argument('--allow-non-linux', action='store_true', help='Preparation test only: bypass host runtime checks, never claims Linux execution readiness')
    args = parser.parse_args(argv)
    try:
        result = stage(args.server2_root, args.work_root, allow_non_linux=args.allow_non_linux)
    except StageError as exc:
        print('Preparation refused: ' + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({'staged_manifest': result['work_root'] + '/staged_manifest.json',
                      'source_files_verified': result['preflight']['file_count'],
                      'stations': list(result['stations']),
                      'model_execution_validated': False,
                      'next_step': 'Run the separate Linux smoke test before optimization.'}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
