"""Candidate common execution rules; no optimization, model launch or source mutation.

Derived from the manuscript Claude parameter handling.  This module is deliberately
not wired into historical drivers.  Its exported writers create new files only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import tempfile
from collections import Counter
from pathlib import Path

from .historical_core import vic_runner, routing_utils

KEYS = ("binfilt", "Ds", "Dsmax", "Ws", "soil_d2", "soil_d3", "velocity", "diffusivity")
SOIL_KEYS = KEYS[:6]
DECLARED_BOUNDS = dict(zip(KEYS, ((.001, .4), (.0001, 1), (1, 30), (.5, 1),
                                (.1, 2), (.1, 2), (.5, 3), (200, 4000))))
EFFECTIVE_BOUNDS = {**DECLARED_BOUNDS, "Ds": (.001, 1)}
DECIMALS = {**dict.fromkeys(SOIL_KEYS, 3), "velocity": 2, "diffusivity": 0}
INITIAL = dict(zip(KEYS, (.2, .01, 10, .7, .3, 1.5, 1.5, 800)))
# Immediate upstream basins; the XX -> WJB -> BB nesting is explicit.
DAG = {"XX": (), "JJJ": (), "ZK": (), "WJB": ("XX",), "BB": ("WJB", "JJJ", "ZK")}


def protocol_description():
    return {
        "status": "shared_execution_protocol_for_revised_traditional_runs",
        "reference": "manuscript_Claude_TRA_CRA_common_execution",
        "declared_bounds": DECLARED_BOUNDS, "effective_bounds": EFFECTIVE_BOUNDS,
        "decimals": DECIMALS, "depth_condition": "soil_d3 > soil_d2 after rounding",
        "depth_repair": "conditional +0.05, bounded; do not impose an always-on 0.05 gap",
        "simulation": ["1980-01-01", "1990-12-31"],
        "online_evaluation": ["1981-01-01", "1990-12-31"],
        "historical_online_evaluation": ["1980-01-01", "1990-12-31"],
        "dag": DAG,
        "changes_from_legacy": ["reject nonfinite values", "bound depth repair after rounding",
                                "DAG-based soil ownership", "explicit scoring window and coverage"],
    }


def protocol_hash():
    return hashlib.sha256(json.dumps(protocol_description(), sort_keys=True).encode()).hexdigest()


def _finite(value):
    if isinstance(value, bool):
        raise ValueError("Boolean parameter is not a number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Nonfinite parameter")
    return value


def normalize(raw, bounds=None):
    """Return eight effective values, preserving legacy rounding except unsafe edges."""
    if set(raw) != set(KEYS):
        raise ValueError("Exactly the eight named parameters are required")
    bounds = EFFECTIVE_BOUNDS if bounds is None else bounds
    if set(bounds) != set(KEYS):
        raise ValueError("Bounds must cover exactly eight parameters")
    grid = {}
    p = {}
    for k in KEYS:
        lo, hi = map(_finite, bounds[k])
        lo = max(lo, EFFECTIVE_BOUNDS[k][0])
        hi = min(hi, EFFECTIVE_BOUNDS[k][1])
        if lo > hi:
            raise ValueError("Empty bounds: " + k)
        scale = 10 ** DECIMALS[k]
        qlo = math.ceil(lo * scale - 1e-9) / scale
        qhi = math.floor(hi * scale + 1e-9) / scale
        if qlo > qhi:
            raise ValueError("No representable value: " + k)
        grid[k] = (qlo, qhi)
        p[k] = min(hi, max(lo, _finite(raw[k])))

    def repair_depth():
        if p["soil_d3"] > p["soil_d2"]:
            return
        p["soil_d3"] = min(grid["soil_d3"][1], max(grid["soil_d3"][0], p["soil_d2"] + .05))
        if p["soil_d3"] <= p["soil_d2"]:
            p["soil_d2"] = max(grid["soil_d2"][0], min(grid["soil_d2"][1], p["soil_d3"] - .05))
        if p["soil_d3"] <= p["soil_d2"]:
            raise ValueError("No feasible quantized depth pair")

    repair_depth()
    for k in KEYS:
        p[k] = min(grid[k][1], max(grid[k][0], round(p[k], DECIMALS[k])))
    # The legacy tail could produce d3=2.05 when d2=1.9996 and d3=2.
    repair_depth()
    p = {k: round(p[k], DECIMALS[k]) for k in KEYS}
    if not p["soil_d3"] > p["soil_d2"]:
        raise ValueError("No feasible quantized depth pair after rounding")
    for k in KEYS:
        if not grid[k][0] <= p[k] <= grid[k][1]:
            raise ValueError("Post-normalization bound violation: " + k)
    return p


def require_effective(params):
    """Prevent a writer from silently changing already selected upstream parameters."""
    if normalize(params) != params:
        raise ValueError("Writer requires already normalized effective parameters")


def upstream_closure(station, dag=DAG):
    done, active = set(), set()

    def visit(s):
        if s not in dag:
            raise ValueError("Unknown basin: " + s)
        if s in active:
            raise ValueError("Cyclic upstream graph")
        if s in done:
            return
        active.add(s)
        for child in dag[s]:
            visit(child)
        active.remove(s)
        done.add(s)

    visit(station)
    return done - {station}


def upstream_write_order(station, dag=DAG):
    """Large downstream masks first; most-upstream masks override last."""
    return sorted(upstream_closure(station, dag),
                  key=lambda s: (-len(upstream_closure(s, dag)), s))


def read_soil(path):
    rows = {}
    for line in Path(path).read_text().splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if len(fields) < 25:
            raise ValueError("Malformed soil row: " + str(path))
        if int(fields[0]) != 1:
            continue
        coord = (round(_finite(fields[2]) * 1000), round(_finite(fields[3]) * 1000))
        if coord in rows:
            raise ValueError("Duplicate soil coordinate")
        rows[coord] = fields
    if not rows:
        raise ValueError("Empty active soil grid")
    return rows


def owner_map(station, soils, dag=DAG):
    needed = upstream_closure(station, dag) | {station}
    if not needed <= soils.keys():
        raise ValueError("Missing basin soil file(s): " + str(needed - soils.keys()))
    coords = {s: set(read_soil(soils[s])) for s in needed}
    return _validated_owners(station, coords, dag)


def _validated_owners(station, coords, dag=DAG):
    needed = upstream_closure(station, dag) | {station}
    # Check every direct edge, including XX -> WJB when the target is BB.
    for parent in needed:
        for child in dag[parent]:
            if not coords[child] <= coords[parent]:
                raise ValueError("Upstream grid is not contained in direct parent: " + child + "/" + parent)
    names = sorted(needed)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if (coords[a] & coords[b] and a not in upstream_closure(b, dag)
                    and b not in upstream_closure(a, dag)):
                raise ValueError("Unrelated basin masks overlap: " + a + "/" + b)
    owners = dict.fromkeys(coords[station], station)
    for s in upstream_write_order(station, dag):
        owners.update(dict.fromkeys(coords[s], s))
    return owners


def _publish_new(files):
    """Exclusive creates, including symlinks; never truncate an existing output."""
    paths = [Path(path) for path, _ in files]
    if len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("Output paths must be distinct")
    opened = []
    try:
        for path in paths:
            stream = path.open("xb")
            opened.append((path, stream))
        for (_, stream), (_, data) in zip(opened, files):
            stream.write(data)
    except BaseException:
        for path, stream in opened:
            stream.close()
            path.unlink()
        raise
    finally:
        for _, stream in opened:
            stream.close()


def write_composite_soil(station, soils, effective, destination):
    """Create a new soil file and verify every executed value and static field."""
    dest = Path(destination)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    owners = owner_map(station, soils)
    needed = set(owners.values())
    if not needed <= effective.keys():
        raise ValueError("Missing upstream effective parameters")
    for s in needed:
        require_effective(effective[s])
    infos = [vic_runner.UpstreamSoilInfo(str(soils[s]), effective[s])
             for s in upstream_write_order(station)]
    # Legacy helper now receives an explicitly validated leaf-last order.
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        draft = Path(work) / "soil.txt"
        vic_runner.write_soil_params(str(soils[station]), str(draft), effective[station], infos)
        after = read_soil(draft)
        output_bytes = draft.read_bytes()
    before = read_soil(soils[station])
    if before.keys() != after.keys():
        raise ValueError("Soil geometry changed during writing")
    changed = set(vic_runner.INDEX_MAP.values())
    for coord, fields in after.items():
        expected = effective[owners[coord]]
        for k, i in vic_runner.INDEX_MAP.items():
            if float(fields[i]) != expected[k]:
                raise ValueError("Executed soil parameter differs from effective value")
        for i, value in enumerate(fields):
            if i not in changed and value != before[coord][i]:
                raise ValueError("Static soil field changed during writing")
    _publish_new([(dest, output_bytes)])
    return {"owners": dict(Counter(owners.values())),
            "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
            "protocol_sha256": protocol_hash()}


def _routing_cells(path):
    header, _, lines = routing_utils.read_esri_header(str(path))
    if (header.nrows <= 0 or header.ncols <= 0 or header.cellsize <= 0
            or not all(math.isfinite(x) for x in (header.cellsize, header.xllcorner, header.yllcorner))):
        raise ValueError("Invalid routing grid header")
    if header.nodata_value != 0:
        raise ValueError("This historical routing profile requires zero as nodata")
    rows = [line.split() for line in lines if line.strip()]
    if len(rows) != header.nrows or any(len(row) != header.ncols for row in rows):
        raise ValueError("Invalid routing grid shape")
    cells = {}
    for r, row in enumerate(rows):
        for c, token in enumerate(row):
            value = _finite(token)
            if value != 0:
                cells[routing_utils._cell_coord(header, c, r)] = value
    if not cells:
        raise ValueError("Empty routing mask")
    return header, cells


def write_composite_routing(station, directions, effective, velocity_path, diffusivity_path, *, soils):
    """Use the same DAG for routing; keep historical ESRI coordinate conventions."""
    names = upstream_closure(station) | {station}
    if not names <= directions.keys() or not names <= effective.keys():
        raise ValueError("Missing upstream routing inputs")
    for s in names:
        if not Path(directions[s]).is_file():
            raise FileNotFoundError(directions[s])
        require_effective(effective[s])
    paths = [Path(velocity_path), Path(diffusivity_path)]
    if paths[0].resolve() == paths[1].resolve():
        raise ValueError("Velocity and diffusivity outputs must differ")
    for path in paths:
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
    parsed = {s: _routing_cells(directions[s]) for s in names}
    for s, (header, cells) in parsed.items():
        if header.cellsize != parsed[station][0].cellsize:
            raise ValueError("Inconsistent routing grid resolution")
        # Old helpers use the SW corner as lookup key; soil lists cell centres.
        centres = {(round((y / 1000 + header.cellsize / 2) * 1000),
                    round((x / 1000 + header.cellsize / 2) * 1000)) for x, y in cells}
        if centres != set(read_soil(soils[s])):
            raise ValueError("Routing/soil masks disagree: " + s)
    owners = _validated_owners(station, {s: set(cells) for s, (_, cells) in parsed.items()})
    infos = [routing_utils.UpstreamRoutingInfo(str(directions[s]), effective[s]["velocity"],
                                               effective[s]["diffusivity"])
             for s in upstream_write_order(station)]
    outputs = []
    with tempfile.TemporaryDirectory(dir=paths[0].parent) as work:
        for key, path in zip(("velocity", "diffusivity"), paths):
            draft = Path(work) / (key + ".txt")
            routing_utils.generate_composite_grid(str(directions[station]), str(draft),
                                                 effective[station][key], infos, key)
            _, written = _routing_cells(draft)
            expected = {coord: effective[owner][key] for coord, owner in owners.items()}
            if written != expected:
                raise ValueError("Routing values/positions disagree with the owner map")
            outputs.append((path, draft.read_bytes()))
    _publish_new(outputs)
    return {"owners": dict(Counter(owners.values())), "protocol_sha256": protocol_hash()}


def score_period(obs, sim, start, end):
    """Explicit common window. Invalid/missing simulated dates invalidate the candidate.

    Missing observations are allowed and excluded using the historical rule; zero
    observations remain. Metrics and diagnostic signatures use the identical pairs.
    """
    if start > end:
        raise ValueError("Invalid scoring interval")
    expected = {start + dt.timedelta(days=i) for i in range((end - start).days + 1)}
    if not expected <= sim.keys():
        raise ValueError("Incomplete simulation date coverage")
    if any(not math.isfinite(float(sim[d])) for d in expected):
        raise ValueError("Nonfinite simulated discharge")
    selected = {d: float(obs[d]) for d in expected & obs.keys()
                if math.isfinite(float(obs[d])) and float(obs[d]) >= 0}
    if len(selected) < 10:
        raise ValueError("Insufficient valid observations")
    simulated = {d: float(sim[d]) for d in selected}
    values = vic_runner.compute_metrics(selected, simulated)
    metrics = dict(zip(("NSE", "RMSE", "PBIAS", "KGE", "peak_ratio", "lowflow_ratio"), values))
    if not all(math.isfinite(metrics[k]) for k in ("NSE", "RMSE", "PBIAS")):
        raise ValueError("Invalid primary objective/metric")
    # Legacy temporal signatures collapse missing dates into contiguous indices.
    # They are not optimizer objectives; omit them rather than bridge gaps here.
    diagnostic_status = "complete_daily_observations"
    if len(selected) == len(expected):
        metrics.update(vic_runner.compute_signatures(selected, simulated))
    else:
        diagnostic_status = "temporal_signatures_omitted_for_observation_gaps"
    return {"start": start.isoformat(), "end": end.isoformat(),
            "n_simulated_days": len(expected), "n_scored_days": len(selected),
            "diagnostic_status": diagnostic_status, "metrics": metrics}


if __name__ == "__main__":
    print(json.dumps(protocol_description(), indent=2))
