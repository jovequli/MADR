#!/usr/bin/env python3
"""Archiver for a finished run: shrinks the run directory and keeps everything that cannot be made again.

The rule: keep by what cannot be regenerated. A model run can be repeated from the stored
parameters; an LLM reply cannot.

  Kept as it is      llm_calls.jsonl, provenance/, the station ledgers, process_trace.jsonl,
                     the round records (results, messages, process_trace, center_references,
                     attribution, leader_decision.md, round_meta.json), native_audit/,
                     representative_result/, final_confirmation_result/, run_manifest.json,
                     final_summary.json, convergence.png and any file not named below.
  Compressed         round_*/routing_result and round_*/center_references/routing_result
                     (VIC + Lohmann): the daily series (.day, .day_mm) are gzipped; the files
                     derived from them (.month, .month_mm, .year, .year_mm, .end_of_month)
                     are deleted.
  Deleted            working directories and caches: <station>_calibration_ai/ (VIC + Lohmann),
                     model_scratch/ (the other models), routing_cache/ (VIC fluxes held for
                     the routing-only phase), __pycache__/, .DS_Store.
  Checkpoints        langgraph_checkpoints.db serves resuming, not the record. When
                     llm_calls.jsonl exists, the database is written compactly to
                     langgraph_checkpoints.vacuum.db.gz and removed with its -wal and -shm
                     files. Without llm_calls.jsonl it is kept.

After archiving, the run can no longer be resumed, and a new export of the representative
result from this directory is not supported; the exports made at the end of the run are kept.
Files outside the run directory are never touched (for VIC + CaMa-Flood: the runoff files in
forcing_dir and the CaMa-Flood package).

Safety:
  * Nothing changes without --apply; the default prints the plan.
  * A directory without run_manifest.json is refused.
  * A run without final_summary.json (not finished), or whose summary does not say
    audit_complete, is refused unless --force: such a run keeps its working files for
    resuming and for finding out what happened.
  * Symbolic links are never followed and nothing outside --run-dir is touched.

    python -m scripts.archive_run --run-dir /path/to/run            # plan only
    python -m scripts.archive_run --run-dir /path/to/run --apply
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import List, Tuple

ROUTING_DELETE = {"month", "month_mm", "year", "year_mm", "end_of_month"}
ROUTING_GZIP = {"day", "day_mm"}
ROUTING_DIRS = ("round_*/routing_result", "round_*/center_references/routing_result")
WORKING_DIRS = {"model_scratch", "routing_cache", "__pycache__"}
NOISE_FILES = {".DS_Store"}


def size_of(path: Path) -> int:
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def fmt(nbytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024 or unit == "GB":
            return f"{nbytes:.1f} {unit}" if unit != "B" else f"{int(nbytes)} B"
        nbytes /= 1024.0
    return f"{nbytes:.1f} GB"


def inside(run_dir: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(run_dir.resolve())
        return True
    except ValueError:
        return False


class Plan:
    """The planned actions; nothing is done before apply_plan."""

    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.delete_dirs: List[Path] = []
        self.delete_files: List[Path] = []
        self.gzip_files: List[Path] = []
        self.notes: List[str] = []
        self.checkpoint_action = "none found"

    def summarize(self) -> str:
        deleted = sum(size_of(p) for p in self.delete_dirs) + sum(size_of(p) for p in self.delete_files)
        lines = [f"  Deleted:      {len(self.delete_dirs)} directories, {len(self.delete_files)} files ({fmt(deleted)})",
                 f"  Compressed:   {len(self.gzip_files)} files ({fmt(sum(size_of(p) for p in self.gzip_files))} before)",
                 f"  Checkpoints:  {self.checkpoint_action}"]
        lines += [f"    {path.relative_to(self.run_dir)}/" for path in self.delete_dirs]
        lines += [f"  Note: {note}" for note in self.notes]
        return "\n".join(lines)


def build_plan(run_dir: Path, keep_checkpoints: bool = False, keep_aggregates: bool = False) -> Plan:
    plan = Plan(run_dir)
    for path in sorted(run_dir.iterdir()):
        if path.is_symlink():
            plan.notes.append(f"symbolic link left alone: {path.name}")
        elif path.is_dir() and (path.name.endswith("_calibration_ai") or path.name in WORKING_DIRS):
            plan.delete_dirs.append(path)
    for path in sorted(run_dir.rglob("__pycache__")):
        if path.is_dir() and not path.is_symlink() and not any(parent in plan.delete_dirs for parent in path.parents) \
                and path not in plan.delete_dirs:
            plan.delete_dirs.append(path)
    for path in sorted(run_dir.rglob("*")):
        if path.name in NOISE_FILES and path.is_file() and not path.is_symlink():
            plan.delete_files.append(path)

    for pattern in ROUTING_DIRS:
        for routing in sorted(run_dir.glob(pattern)):
            if routing.is_symlink() or not routing.is_dir():
                continue
            for path in sorted(routing.rglob("*")):
                if not path.is_file() or path.is_symlink() or path.suffix == ".gz":
                    continue
                extension = path.name.rsplit(".", 1)[-1].strip() if "." in path.name else ""
                if extension in ROUTING_DELETE and not keep_aggregates:
                    plan.delete_files.append(path)
                elif extension in ROUTING_GZIP:
                    plan.gzip_files.append(path)

    database = run_dir / "langgraph_checkpoints.db"
    calls = run_dir / "llm_calls.jsonl"
    if not database.exists():
        plan.checkpoint_action = "none found"
    elif keep_checkpoints:
        plan.checkpoint_action = "kept (--keep-checkpoints)"
    elif calls.is_file() and calls.stat().st_size > 0:
        plan.checkpoint_action = ("VACUUM INTO langgraph_checkpoints.vacuum.db.gz, then delete the database "
                                  f"with its -wal and -shm files ({fmt(size_of(database))} now)")
    else:
        plan.checkpoint_action = "KEPT: llm_calls.jsonl is missing or empty, the database is the only record of the calls"
    return plan


def apply_plan(plan: Plan) -> None:
    run_dir = plan.run_dir
    for path in plan.delete_dirs:
        if inside(run_dir, path) and path.exists() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
    for path in plan.delete_files:
        if inside(run_dir, path) and path.exists():
            try:
                path.unlink()
            except OSError:
                pass
    for path in plan.gzip_files:
        if not (inside(run_dir, path) and path.exists()):
            continue
        target = path.with_name(path.name + ".gz")
        with open(path, "rb") as source, gzip.open(target, "wb", compresslevel=6) as compressed:
            shutil.copyfileobj(source, compressed)
        path.unlink()

    if plan.checkpoint_action.startswith("VACUUM"):
        database = run_dir / "langgraph_checkpoints.db"
        compact = run_dir / "langgraph_checkpoints.vacuum.db"
        if compact.exists():
            compact.unlink()
        connection = sqlite3.connect(str(database))
        try:
            connection.execute("VACUUM INTO ?", (str(compact),))
        finally:
            connection.close()
        with open(compact, "rb") as source, gzip.open(compact.with_name(compact.name + ".gz"), "wb",
                                                      compresslevel=6) as compressed:
            shutil.copyfileobj(source, compressed)
        compact.unlink()
        for side in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
            if side.exists():
                side.unlink()


def write_checksums(run_dir: Path) -> Path:
    sums = run_dir / "SHA256SUMS"
    entries: List[Tuple[str, str]] = []
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file() or path.is_symlink() or path == sums:
            continue
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        entries.append((digest.hexdigest(), str(path.relative_to(run_dir))))
    with sums.open("w", encoding="utf-8") as stream:
        for digest, relative in entries:
            stream.write(f"{digest}  {relative}\n")
    return sums


def write_retention(run_dir: Path, plan_summary: str, before: int, after: int) -> None:
    (run_dir / "RETENTION.md").write_text(f"""# RETENTION: record of the archiving

- Archived at: {dt.datetime.now(dt.timezone.utc).isoformat()}
- Size before: {fmt(before)}
- Size after:  {fmt(after)}

## Rule
Kept by what cannot be regenerated. The LLM calls, provenance, ledgers, round records,
native_audit/ and the exported results are as the run wrote them. Daily routing series under
round_*/routing_result are gzipped and the series derived from them deleted. Working
directories, caches and (once llm_calls.jsonl exists) the checkpoint database are removed.
This run cannot be resumed, and a new export of its representative result from this directory
is not supported; the exports made at the end of the run are kept.

## Actions
{plan_summary}

## Verification
SHA256SUMS lists every remaining file except itself:
    shasum -a 256 -c SHA256SUMS
""", encoding="utf-8")


def refusal(run_dir: Path, force: bool):
    """Why this directory is not archived, or None."""
    if not run_dir.is_dir():
        return 2, f"ERROR: not a directory: {run_dir}"
    if not (run_dir / "run_manifest.json").exists():
        return 2, f"ERROR: {run_dir} has no run_manifest.json: not a run directory"
    if force:
        return None
    summary = run_dir / "final_summary.json"
    if not summary.is_file():
        return 3, ("REFUSED: no final_summary.json, the run has not finished. Its working files serve resuming "
                   "and finding out what happened. Use --force to archive it anyway.")
    try:
        complete = json.loads(summary.read_text(encoding="utf-8")).get("audit_complete") is True
    except (OSError, ValueError):
        complete = False
    if not complete:
        return 3, ("REFUSED: final_summary.json does not say audit_complete. Keep the working files until the "
                   "reason is known. Use --force to archive it anyway.")
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True, help="Directory of a finished run")
    parser.add_argument("--apply", action="store_true", help="Carry out the plan (default: print it)")
    parser.add_argument("--keep-checkpoints", action="store_true", help="Leave langgraph_checkpoints.db as it is")
    parser.add_argument("--keep-aggregates", action="store_true", help="Keep the .month, .year, ... routing series")
    parser.add_argument("--force", action="store_true", help="Archive a run that is unfinished or has an incomplete audit")
    args = parser.parse_args(argv)

    run_dir = Path(args.run_dir).resolve()
    refused = refusal(run_dir, args.force)
    if refused:
        print(refused[1])
        return refused[0]

    before = size_of(run_dir)
    plan = build_plan(run_dir, args.keep_checkpoints, args.keep_aggregates)
    plan_summary = plan.summarize()   # sizes are read before anything is deleted
    print(f"Run directory: {run_dir}")
    print(f"Size:          {fmt(before)}")
    print("Plan:")
    print(plan_summary)
    if not args.apply:
        print("\nPlan only: nothing was changed. Add --apply to carry it out.")
        return 0

    apply_plan(plan)
    after_actions = size_of(run_dir)
    write_retention(run_dir, plan_summary, before, after_actions)
    sums = write_checksums(run_dir)
    print(f"\nDone. {fmt(before)} -> {fmt(size_of(run_dir))}")
    print(f"Checksums: {sums}")
    print(f"Record:    {run_dir / 'RETENTION.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
