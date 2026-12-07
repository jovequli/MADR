#!/usr/bin/env python3
"""Convergence plot of one run: NSE of every station by round, one PNG.

It reads
round_*/results/worker_<station>.json (and final_summary.json when the run has finished),
which the archiver never touches, so it works on fresh and on archived runs.

Plotted:
  * one line per station: NSE of the station's accepted parameters after each round, as
    measured in that round
  * a hollow marker for every evaluated candidate that did not become the accepted state
    (all but the accepted one in a multi-candidate round; a rejected single candidate).
    A proposal that leaves the accepted parameters unchanged is not drawn.
  * a black line: the mean station NSE, the quantity that selects the reported round

No title: axes and a compact legend.

    python -m scripts.plot_convergence --run-dir /path/to/run
    python -m scripts.plot_convergence --run-dir /path/to/run --out /tmp/x.png

scripts.run_langgraph calls plot_run at the end of a run. A missing matplotlib or an
unreadable record only skips the plot; it never fails the run.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

_ROUND = re.compile(r"round_(\d+)$")


def _nse(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def collect(run_dir: Path) -> Dict[str, Dict[int, dict]]:
    """{station: {round: {"accepted": NSE, "rejected": [NSE, ...]}}} from the round records."""
    data: Dict[str, Dict[int, dict]] = {}
    for round_dir in sorted(Path(run_dir).glob("round_*")):
        match = _ROUND.search(round_dir.name)
        if not match:
            continue
        round_id = int(match.group(1))
        for path in sorted(round_dir.glob("results/worker_*.json")):
            station = path.stem[len("worker_"):]
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            result = record.get("result") or {}
            accepted = _nse((result.get("metrics") or {}).get("NSE"))
            if accepted is None:
                continue
            center = result.get("params")
            took_candidate = record.get("accepted_as_center") is True
            candidates = record.get("mc_detail") or []
            if not candidates and record.get("proposal_result"):
                proposal = record["proposal_result"]
                candidates = [{"candidate_id": record.get("proposal_winning_candidate_id"),
                               "nse": (proposal.get("metrics") or {}).get("NSE"), "params": proposal.get("params")}]
            rejected: List[float] = []
            for candidate in candidates:
                value = _nse(candidate.get("nse"))
                if value is None or candidate.get("params") == center:
                    continue   # failed evaluation, the accepted candidate itself, or an unchanged proposal
                if took_candidate and candidate.get("candidate_id") == record.get("winning_candidate_id"):
                    continue
                rejected.append(value)
            data.setdefault(station, {})[round_id] = {"accepted": accepted, "rejected": rejected}
    return data


def mean_history(run_dir: Path, data: Dict[str, Dict[int, dict]]) -> Dict[int, float]:
    """Mean station NSE by round: final_summary.json when it exists, else the rounds every station has."""
    summary = Path(run_dir) / "final_summary.json"
    if summary.is_file():
        try:
            history = json.loads(summary.read_text(encoding="utf-8")).get("mean_nse_history") or []
            values = {index + 1: _nse(value) for index, value in enumerate(history)}
            if values and all(value is not None for value in values.values()):
                return values
        except (OSError, ValueError):
            pass
    rounds = set.intersection(*(set(by_round) for by_round in data.values())) if data else set()
    return {r: sum(data[s][r]["accepted"] for s in data) / len(data) for r in sorted(rounds)}


def plot_run(run_dir: Path, out_path: Optional[Path] = None) -> Optional[Path]:
    """Write the figure and return its path; None when it could not be made."""
    try:
        import matplotlib
        matplotlib.use("Agg")   # no display needed
        import matplotlib.pyplot as plt
        from matplotlib.ticker import MaxNLocator
    except ImportError:
        logger.warning("matplotlib is not installed: convergence plot skipped")
        return None

    run_dir = Path(run_dir)
    data = collect(run_dir)
    if not data:
        logger.warning("No round results under %s: convergence plot skipped", run_dir)
        return None
    out_path = Path(out_path) if out_path else run_dir / "convergence.png"

    # Station names with non-ASCII characters: put fonts that have them first.
    if any(not station.isascii() for station in data):
        matplotlib.rcParams["font.sans-serif"] = [
            "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC",
            "Source Han Sans SC", "Microsoft YaHei", "SimHei",
        ] + matplotlib.rcParams["font.sans-serif"]
        matplotlib.rcParams["axes.unicode_minus"] = False

    fig, ax = plt.subplots(figsize=(8, 4.5))
    colors = plt.cm.tab10.colors
    lowest = 1.0
    for index, station in enumerate(sorted(data)):
        color = colors[index % len(colors)]
        rounds = sorted(data[station])
        accepted = [data[station][r]["accepted"] for r in rounds]
        lowest = min(lowest, min(accepted))
        ax.plot(rounds, accepted, "-", color=color, linewidth=1.2, label=station, zorder=3)
        xs = [r for r in rounds for _ in data[station][r]["rejected"]]
        ys = [value for r in rounds for value in data[station][r]["rejected"]]
        if xs:
            lowest = min(lowest, min(ys))
            ax.scatter(xs, ys, s=12, facecolors="none", edgecolors=color, linewidths=0.7, alpha=0.55, zorder=2)
    mean = mean_history(run_dir, data)
    if mean:
        ax.plot(list(mean), list(mean.values()), "-", color="black", linewidth=1.6, label="mean", zorder=4)
    ax.scatter([], [], s=12, facecolors="none", edgecolors="gray", linewidths=0.7, label="rejected candidates")

    ax.xaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("Round")
    ax.set_ylabel("NSE")
    ax.set_ylim(bottom=max(-1.0, lowest - 0.05), top=1.0)
    ax.grid(True, linewidth=0.3, alpha=0.4)
    ax.legend(fontsize=8, frameon=False, ncol=2)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    logger.info("Convergence plot written to %s", out_path)
    return out_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--out", default="", help="PNG path (default: <run-dir>/convergence.png)")
    args = parser.parse_args(argv)
    out = plot_run(Path(args.run_dir), Path(args.out) if args.out else None)
    if out is None:
        print("no plot written (matplotlib missing or no round results)")
        return 1
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
