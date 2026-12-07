#!/usr/bin/env python3
# WRF-Hydro runner. scripts/models/wrfhydro_command.py calls run_once_batched() and uses the simulated
# daily series only; the metrics computed here are not shown to the agents
# (scripts/execution_protocol.score_period scores every model). Dates and restart files come from the
# caller. Hourly output is averaged over days of UTC-5 (fixed below, no daylight saving).
"""Lower-level WRF-Hydro (NWM/Reach configuration) wrapper.

Writes calibrated parameters into per-run copies of the four mutable domain
NetCDFs, patches the calibration namelists, runs WRF-Hydro via mpirun, parses
hourly CHANOBS streamflow at each worker's feature_id, aggregates to EST
(UTC-5, no DST) days, and computes performance metrics.

Mirrors ``wflow_runner.py`` EXACTLY in structure (run_once_batched, the
exclusive-set logic, obs parsing, metric computation). The substantive
differences are HOW parameters are applied and HOW output is read:

Parameter application (see apply_params_batched; NCAR PyWrfHydroCalib
semantics — "mult" multiplies the template's spatial field, "absval"
replaces it):

  * bexp / smcmax / dksat (4D, soil layers) and refkdt / slope (3D)
        -> DOMAIN/soil_properties.nc, masked per worker's LSM cell_ids
           (broadcast over the layer dim; only finite/non-zero template
           cells are touched).
  * retdeprtfac / lksatfac -> DOMAIN/Fulldom_hires.nc (vars RETDEPRTFAC /
        LKSATFAC), masked per worker's hires fine_cell_ids.
  * Coeff / Zmax / Expon -> DOMAIN/GWBUCKPARM.nc, per worker's bucket_ids
        rows (BasinDim indices).
  * MannN -> DOMAIN/Route_Link.nc var "n", multiplied on the worker's
        reach rows (matched by ComID via the "link" variable).

Per-worker parameters are scoped to DISJOINT id sets in EVERY space (reaches,
LSM cells, hires cells, GW buckets) via compute_exclusive_hru_sets on each
space separately: apply_order arrives OUTER(downstream)-FIRST, so the inner
(upstream) worker keeps its full sets and the outer worker's sets have every
inner id removed — each reach/cell/bucket receives exactly one worker's
parameters.

Output handling:
  * Hourly CHANOBS files (out_dt=60 in the calib hydro.namelist) are
    aggregated to EST days — day of (t_utc - 5h), keeping only days with all
    24 hourly samples — BEFORE metric computation.
  * All CHANOBS (and any stray LDASOUT) files are DELETED before returning,
    regardless of the cleanup flag; the whole run dir is additionally
    rmtree'd when cleanup=True.
  * Runs start from the restart files the caller names (base_cfg.restart_lsm,
    base_cfg.restart_hydro), symlinked into the run dir and wired into the
    namelists.
  * Namelist edits are VERIFIED by re-reading the written files, so that an
    edit that matched nothing cannot go unnoticed.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .streamflow_metrics import compute_all_metrics  # shared metric math

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Batched per-worker spec (used by run_once_batched)
# ---------------------------------------------------------------------------

@dataclass
class WorkerSpec:
    """Per-worker info bundled into a single batched WRF-Hydro run.

    Field name ``hru_fids`` is kept identical to the SWAT+/wflow WorkerSpec so
    the shared exclusive-set helper works verbatim; for WRF-Hydro Reach
    routing these are the worker's upstream REACH ComIDs (from Route_Link
    link/to tracing), not SWAT HRU FIDs. The LSM-grid / hires-grid / GW
    bucket scopings ride along in their own fields and get the same
    exclusive-set treatment.
    """
    subbasin_id: str
    hru_fids: List[int]                       # upstream reach ComIDs
    obs_file: str
    start_date: str = "2003-10-01"
    end_date: str = "2008-09-30"
    gauge_id: str = ""                        # USGS gauge string ("01374559")
    feature_id: int = 0                       # NHD ComID at the gauge
    # 任务书18: reaches whose CHANOBS flow is ADDED to feature_id's (a gauge sitting just below a confluence inside a
    # long NHDPlus reach is represented by the sum of the immediate upstream reaches; see gauge_reach_audit.json)
    extra_feature_ids: List[int] = field(default_factory=list)
    cell_ids: List[int] = field(default_factory=list)       # linear LSM ids
    fine_cell_ids: List[int] = field(default_factory=list)  # linear hires ids
    bucket_ids: List[int] = field(default_factory=list)     # GW bucket rows


# ---------------------------------------------------------------------------
# Exclusive id sets (VERBATIM from swatplus_runner.compute_exclusive_hru_sets)
# ---------------------------------------------------------------------------

def compute_exclusive_hru_sets(
    apply_order: List[str],
    hru_by_sid: Dict[str, List[int]],
) -> Dict[str, List[int]]:
    """Return per-sid id lists with INNER gauges' ids removed from OUTER.

    *apply_order* is the outer-first ordering. For nested basins this yields:

        outer ids minus union(every later gauge in apply_order).
        inner ids unchanged.

    The result is that every id appears in AT MOST ONE block, so each
    worker's parameters are applied to that id exactly once. Identical logic
    to the SWAT+ HRU-exclusivity used for nested locking; here it is applied
    to each WRF-Hydro id space (reaches, LSM cells, hires cells, buckets)
    separately.
    """
    exclusive: Dict[str, List[int]] = {}
    later_union: set = set()
    for sid in reversed(apply_order):
        hrus = hru_by_sid.get(sid, []) or []
        own = sorted(set(int(h) for h in hrus) - later_union)
        exclusive[sid] = own
        later_union.update(int(h) for h in hrus)
    return exclusive


# ---------------------------------------------------------------------------
# Working-copy management (mirrors wflow_runner's staged cache + per-run copy)
# ---------------------------------------------------------------------------

# DOMAIN NetCDFs that are mutated per run; everything else is symlinked.
_MUTABLE_DOMAIN_FILES = (
    "soil_properties.nc",
    "Fulldom_hires.nc",
    "GWBUCKPARM.nc",
    "Route_Link.nc",
)

_NAMELIST_FILES = ("namelist.hrldas", "hydro.namelist")

_STAGED_CACHES: Dict[str, Path] = {}
_STAGE_LOCK = threading.Lock()


def _stage_template_local(template_dir: Path, work_root: Path) -> Path:
    """Stage a local cache of the MUTABLE calib-template payload once.

    The cache holds only the files each run must own privately: the four
    mutable DOMAIN NetCDFs, the two calibration namelists, and the *.TBL
    files. Subsequent per-run copies are made local-to-local (fast). All
    other template content (forcing, exe, restarts, static DOMAIN NetCDFs)
    is symlinked straight from the template at run staging. Mirrors the
    wflow template staging (sentinel-file pattern).
    """
    template_key = str(template_dir.resolve())
    cached = _STAGED_CACHES.get(template_key)
    if cached is not None and (cached / ".staged_ok").exists():
        return cached

    with _STAGE_LOCK:
        cached = _STAGED_CACHES.get(template_key)
        if cached is not None and (cached / ".staged_ok").exists():
            return cached

        digest = hashlib.sha1(template_key.encode("utf-8")).hexdigest()[:12]
        cache_root = work_root.parent / "_wrfhydro_template_cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        cache = cache_root / digest
        marker = cache / ".staged_ok"
        if marker.exists():
            _STAGED_CACHES[template_key] = cache
            return cache
        if cache.exists():
            shutil.rmtree(cache)
        (cache / "DOMAIN").mkdir(parents=True, exist_ok=True)
        logger.info("Staging WRF-Hydro mutable payload -> %s (one-time copy from %s)",
                    cache, template_dir)
        dom_src = (template_dir / "DOMAIN").resolve()
        for name in _MUTABLE_DOMAIN_FILES:
            src = dom_src / name
            if not src.exists():
                raise FileNotFoundError(f"mutable DOMAIN file missing: {src}")
            shutil.copy2(str(src), str(cache / "DOMAIN" / name))
        for name in _NAMELIST_FILES:
            src = template_dir / name
            if not src.exists():
                raise FileNotFoundError(f"calib namelist missing: {src}")
            shutil.copy2(str(src), str(cache / name))
        for entry in sorted(template_dir.iterdir()):
            if entry.name.endswith(".TBL") and entry.is_file():
                shutil.copy2(str(entry), str(cache / entry.name))
        marker.write_text("ok")
        _STAGED_CACHES[template_key] = cache
        return cache


def _make_working_run_dir(base_cfg, work_root: Path, run_tag: str) -> Path:
    """Create a per-run working copy of the WRF-Hydro calib setup.

    Copies (private, mutable): the 4 DOMAIN NetCDFs, the 2 namelists, the
    *.TBL files — all from the local template cache. Symlinks (shared,
    read-only): every other DOMAIN file, the FORCING dir, wrfhydro.exe and
    the two spinup restart files.
    """
    template = Path(base_cfg.calib_template_dir)
    cache = _stage_template_local(template, work_root)

    run_dir = work_root / f"wrfhydro_{run_tag}"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    domain_dst = run_dir / "DOMAIN"
    domain_dst.mkdir(parents=True, exist_ok=True)

    # Private copies of the mutable payload.
    for name in _MUTABLE_DOMAIN_FILES:
        shutil.copy2(str(cache / "DOMAIN" / name), str(domain_dst / name))
    for name in _NAMELIST_FILES:
        shutil.copy2(str(cache / name), str(run_dir / name))
    for entry in sorted(cache.iterdir()):
        if entry.name.endswith(".TBL") and entry.is_file():
            shutil.copy2(str(entry), str(run_dir / entry.name))

    # Symlink every non-mutable DOMAIN file from the (resolved) template.
    dom_src = (template / "DOMAIN").resolve()
    for entry in sorted(dom_src.iterdir()):
        if entry.name in _MUTABLE_DOMAIN_FILES or not entry.is_file():
            continue
        os.symlink(str(entry), str(domain_dst / entry.name))

    # Symlink the executable, the two restart files, and the forcing dir.
    exe_src = template / "wrfhydro.exe"
    if exe_src.exists():
        os.symlink(str(exe_src.resolve()), str(run_dir / "wrfhydro.exe"))
    for rst_name in (base_cfg.restart_lsm, base_cfg.restart_hydro):
        rst_src = template / rst_name
        if rst_src.exists():
            os.symlink(str(rst_src.resolve()), str(run_dir / rst_name))
        else:
            raise FileNotFoundError(f"restart file missing in template: {rst_src}")
    forcing = Path(base_cfg.forcing_dir)
    if forcing.is_dir():
        os.symlink(str(forcing.resolve()), str(run_dir / "FORCING"))
    else:
        raise FileNotFoundError(f"forcing dir missing: {forcing}")

    return run_dir


# ---------------------------------------------------------------------------
# Namelist patching (with mandatory grep-back verification)
# ---------------------------------------------------------------------------

def _sub_one(text: str, pattern: str, replacement: str, path: Path) -> str:
    new_text, n = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
    if n != 1:
        raise RuntimeError(f"namelist patch failed: no match for {pattern!r} in {path}")
    return new_text


def patch_namelists(run_dir: Path, base_cfg) -> int:
    """Wire dates, KDAY, restarts and INDIR into the per-run namelists.

    START_* and KDAY come from base_cfg.start_date/end_date (ISO dates;
    KDAY = inclusive day count). RESTART_FILENAME_REQUESTED / RESTART_FILE
    point at the restart files symlinked into the run dir; INDIR points at
    the symlinked FORCING dir. Every edit is VERIFIED by re-reading the
    written file, so that an edit that matched nothing cannot go unnoticed.
    """
    start = datetime.fromisoformat(str(base_cfg.start_date))
    end = datetime.fromisoformat(str(base_cfg.end_date))
    kday = (end - start).days + 1
    if kday <= 0:
        raise ValueError(f"end_date {base_cfg.end_date} before start_date {base_cfg.start_date}")

    hrldas_path = run_dir / "namelist.hrldas"
    hydro_path = run_dir / "hydro.namelist"

    hrldas_lines = {
        r"^\s*START_YEAR\s*=.*$":  f"START_YEAR  = {start.year}",
        r"^\s*START_MONTH\s*=.*$": f"START_MONTH = {start.month:02d}",
        r"^\s*START_DAY\s*=.*$":   f"START_DAY   = {start.day:02d}",
        r"^\s*START_HOUR\s*=.*$":  f"START_HOUR  = {start.hour:02d}",
        r"^\s*START_MIN\s*=.*$":   "START_MIN   = 00",
        r"^\s*KDAY\s*=.*$":        f"KDAY = {kday}",
        r"^\s*RESTART_FILENAME_REQUESTED\s*=.*$":
            f'RESTART_FILENAME_REQUESTED = "{base_cfg.restart_lsm}"',
        r"^\s*INDIR\s*=.*$":       'INDIR = "./FORCING"',
    }
    text = hrldas_path.read_text()
    for pattern, replacement in hrldas_lines.items():
        text = _sub_one(text, pattern, replacement, hrldas_path)
    hrldas_path.write_text(text)

    hydro_lines = {
        r"^\s*RESTART_FILE\s*=.*$": f"RESTART_FILE = '{base_cfg.restart_hydro}'",
    }
    text = hydro_path.read_text()
    for pattern, replacement in hydro_lines.items():
        text = _sub_one(text, pattern, replacement, hydro_path)
    hydro_path.write_text(text)

    # VERIFY: re-read both files and grep-back every expected line.
    written = hrldas_path.read_text()
    for expected in hrldas_lines.values():
        if expected not in written:
            raise RuntimeError(
                f"namelist verification failed: {expected!r} not found in {hrldas_path}")
    written = hydro_path.read_text()
    for expected in hydro_lines.values():
        if expected not in written:
            raise RuntimeError(
                f"namelist verification failed: {expected!r} not found in {hydro_path}")
    return kday


# ---------------------------------------------------------------------------
# Parameter application into the four mutable DOMAIN NetCDFs
# ---------------------------------------------------------------------------

# Calibration param -> NetCDF variable, per target file (PyWrfHydroCalib map).
_SOIL_VARS = {"bexp": "bexp", "smcmax": "smcmax", "dksat": "dksat",
              "refkdt": "refkdt", "slope": "slope"}
_FULLDOM_VARS = {"retdeprtfac": "RETDEPRTFAC", "lksatfac": "LKSATFAC"}
_GW_VARS = {"Coeff": "Coeff", "Zmax": "Zmax", "Expon": "Expon"}

# Physical clamps applied AFTER "mult" scaling: {param: (lo, hi)}. Empty by
# default; populated from the team config via WRFHydroConfig.param_clamps ->
# run_once_batched (same pattern as wflow_runner._PARAM_CLAMPS).
_PARAM_CLAMPS: Dict[str, tuple] = {}


def _linear_ids_to_mask(cell_ids: List[int], nrow: int, ncol: int):
    """Boolean (nrow, ncol) mask from linear ids (row-major: id = r*ncol + c)."""
    import numpy as np
    m = np.zeros((nrow, ncol), dtype=bool)
    for cid in cell_ids:
        r, c = divmod(int(cid), ncol)
        if 0 <= r < nrow and 0 <= c < ncol:
            m[r, c] = True
    return m


def _apply_gridded(var, mask2d, value: float, ctype: str, pname: str) -> None:
    """Apply one param to a gridded var (2D..4D; trailing dims = grid).

    "mult" multiplies the template values; "absval" replaces them. Only
    finite / non-zero / non-fill template cells are touched, preserving
    no-data patterns and spatial parameter distributions.
    """
    import numpy as np
    arr = np.asarray(var[:], dtype=np.float64)
    full_mask = np.broadcast_to(mask2d, arr.shape)
    active = full_mask & np.isfinite(arr) & (arr != 0)
    fill = getattr(var, "_FillValue", None)
    if fill is not None:
        active = active & (arr != float(fill))
    if not active.any():
        return
    if ctype == "mult":
        new = np.where(active, arr * float(value), arr)
        clamp = _PARAM_CLAMPS.get(pname)
        if clamp:
            lo, hi = clamp
            new = np.where(active, np.clip(new, lo, hi), new)
    else:
        new = np.where(active, float(value), arr)
    var[:] = new


def apply_params_batched(
    run_dir: Path,
    per_worker_blocks: List[Tuple[str, Dict[str, float], Dict[str, str],
                                  List[int], List[int], List[int], List[int]]],
) -> None:
    """Apply per-worker params to disjoint id sets in the per-run DOMAIN files.

    Each entry of *per_worker_blocks* is
    ``(sid, params, change_types, cell_ids, fine_cell_ids, bucket_ids,
    reach_ids)`` where every id list is EXCLUSIVE (disjoint across blocks,
    computed by compute_exclusive_hru_sets per id space), so each target
    receives at most one worker's value and "mult" factors never compound.
    """
    import netCDF4 as nc
    import numpy as np

    domain = run_dir / "DOMAIN"

    # --- soil_properties.nc: bexp/smcmax/dksat (4D) + refkdt/slope (3D) ----
    with nc.Dataset(str(domain / "soil_properties.nc"), "r+") as ds:
        ds.set_auto_mask(False)
        nrow = len(ds.dimensions["south_north"])
        ncol = len(ds.dimensions["west_east"])
        for sid, params, ct, cell_ids, _f, _b, _r in per_worker_blocks:
            if not cell_ids:
                continue
            mask2d = _linear_ids_to_mask(cell_ids, nrow, ncol)
            for pname, varname in _SOIL_VARS.items():
                if pname not in params or varname not in ds.variables:
                    continue
                _apply_gridded(ds.variables[varname], mask2d,
                               float(params[pname]),
                               ct.get(pname, "absval"), pname)

    # --- Fulldom_hires.nc: RETDEPRTFAC / LKSATFAC on the hires grid --------
    with nc.Dataset(str(domain / "Fulldom_hires.nc"), "r+") as ds:
        ds.set_auto_mask(False)
        nrow = len(ds.dimensions["y"])
        ncol = len(ds.dimensions["x"])
        for sid, params, ct, _c, fine_cell_ids, _b, _r in per_worker_blocks:
            if not fine_cell_ids:
                continue
            mask2d = _linear_ids_to_mask(fine_cell_ids, nrow, ncol)
            for pname, varname in _FULLDOM_VARS.items():
                if pname not in params or varname not in ds.variables:
                    continue
                var = ds.variables[varname]
                arr = np.asarray(var[:], dtype=np.float64)
                full_mask = np.broadcast_to(mask2d, arr.shape)
                active = full_mask & np.isfinite(arr)
                if not active.any():
                    continue
                if ct.get(pname, "absval") == "mult":
                    new = np.where(active, arr * float(params[pname]), arr)
                    clamp = _PARAM_CLAMPS.get(pname)
                    if clamp:
                        lo, hi = clamp
                        new = np.where(active, np.clip(new, lo, hi), new)
                else:
                    new = np.where(active, float(params[pname]), arr)
                var[:] = new

    # --- GWBUCKPARM.nc: Coeff / Zmax / Expon per bucket row ----------------
    with nc.Dataset(str(domain / "GWBUCKPARM.nc"), "r+") as ds:
        ds.set_auto_mask(False)
        nbuckets = len(ds.dimensions["BasinDim"])
        for sid, params, ct, _c, _f, bucket_ids, _r in per_worker_blocks:
            rows = [int(b) for b in bucket_ids if 0 <= int(b) < nbuckets]
            if not rows:
                continue
            for pname, varname in _GW_VARS.items():
                if pname not in params or varname not in ds.variables:
                    continue
                var = ds.variables[varname]
                arr = np.asarray(var[:], dtype=np.float64)
                if ct.get(pname, "absval") == "mult":
                    arr[rows] = arr[rows] * float(params[pname])
                    clamp = _PARAM_CLAMPS.get(pname)
                    if clamp:
                        lo, hi = clamp
                        arr[rows] = np.clip(arr[rows], lo, hi)
                else:
                    arr[rows] = float(params[pname])
                var[:] = arr

    # --- Route_Link.nc: MannN multiplier on "n" per reach (match by ComID) -
    with nc.Dataset(str(domain / "Route_Link.nc"), "r+") as ds:
        ds.set_auto_mask(False)
        link = np.asarray(ds.variables["link"][:]).astype(np.int64)
        idx_of = {int(cid): i for i, cid in enumerate(link)}
        n_var = ds.variables["n"]
        n_arr = np.asarray(n_var[:], dtype=np.float64)
        for sid, params, ct, _c, _f, _b, reach_ids in per_worker_blocks:
            if "MannN" not in params or not reach_ids:
                continue
            rows = [idx_of[int(r)] for r in reach_ids if int(r) in idx_of]
            missing = len(reach_ids) - len(rows)
            if missing:
                logger.warning("wrfhydro: %d/%d reach ComIDs for %s not in "
                               "Route_Link", missing, len(reach_ids), sid)
            if not rows:
                continue
            v = float(params["MannN"])
            if ct.get("MannN", "mult") == "mult":
                n_arr[rows] = n_arr[rows] * v
            else:
                n_arr[rows] = v
            clamp = _PARAM_CLAMPS.get("MannN")
            if clamp:
                lo, hi = clamp
                n_arr[rows] = np.clip(n_arr[rows], lo, hi)
        n_var[:] = n_arr


# ---------------------------------------------------------------------------
# Observed-flow parser (obs CSVs are simple ``date,Q_m3s`` daily files)
# ---------------------------------------------------------------------------

def parse_obs_file(obs_path: Path) -> Dict[str, float]:
    """Parse observed-flow file into {date_str (YYYY-MM-DD): flow}.

    Expects ``date,Q_m3s`` daily CSV files. Negative / sentinel values are
    filtered. Header lines and comments are skipped.
    """
    if not obs_path.exists():
        return {}
    out: Dict[str, float] = {}
    for line in obs_path.read_text(errors="replace").strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.replace(",", " ").split()
        if len(parts) < 2:
            continue
        date_str = parts[0].replace("/", "-")
        try:
            d = datetime.strptime(date_str, "%Y-%m-%d")
            flow = float(parts[1])
        except (ValueError, IndexError):
            continue
        if flow < 0 or math.isnan(flow):
            continue
        out[d.strftime("%Y-%m-%d")] = flow
    return out


# ---------------------------------------------------------------------------
# CHANOBS extraction + EST daily aggregation
# ---------------------------------------------------------------------------

_EST_OFFSET = timedelta(hours=5)  # EST = UTC-5, fixed (no DST)


def extract_hourly_chanobs(
    run_dir: Path, feature_ids: List[int],
) -> Dict[int, Dict[datetime, float]]:
    """Read every hourly CHANOBS file once and index streamflow per feature_id.

    File names are ``YYYYMMDDHHMM.CHANOBS_DOMAIN1`` (UTC model time). Each
    file holds one time step with a small feature_id vector (the gage
    points). Returns {feature_id: {utc_datetime: Q_m3s}}.
    """
    import netCDF4 as nc
    import numpy as np

    wanted = [int(f) for f in feature_ids]
    out: Dict[int, Dict[datetime, float]] = {f: {} for f in wanted}
    for name in sorted(os.listdir(run_dir)):
        if not name.endswith(".CHANOBS_DOMAIN1") or name.startswith("._"):
            continue
        try:
            ts = datetime.strptime(name[:12], "%Y%m%d%H%M")
        except ValueError:
            continue
        try:
            with nc.Dataset(str(run_dir / name)) as ds:
                ds.set_auto_mask(False)
                fids = np.asarray(ds.variables["feature_id"][:]).astype(np.int64)
                sf = np.asarray(ds.variables["streamflow"][:], dtype=np.float64).ravel()
        except Exception as e:  # noqa: BLE001 — skip unreadable step files
            logger.warning("wrfhydro: cannot read %s: %s", name, e)
            continue
        pos_of = {int(f): i for i, f in enumerate(fids)}
        for f in wanted:
            i = pos_of.get(f)
            if i is not None and i < sf.size:
                out[f][ts] = float(sf[i])
    return out


def aggregate_est_daily(hourly: Dict[datetime, float]) -> Dict[str, float]:
    """Aggregate hourly UTC values to EST (UTC-5) daily means.

    Each hourly value is assigned to the EST calendar day of (t_utc - 5h).
    Only days with all 24 hourly samples are kept (partial boundary days are
    dropped).
    """
    bucket: Dict[str, List[float]] = {}
    for t, q in hourly.items():
        if math.isnan(q) or math.isinf(q):
            continue
        key = (t - _EST_OFFSET).date().isoformat()
        bucket.setdefault(key, []).append(q)
    return {d: (sum(vs) / 24.0) for d, vs in bucket.items() if len(vs) == 24}


def delete_run_outputs(run_dir: Path) -> None:
    """Delete every CHANOBS (and any stray LDASOUT) file in the run dir.

    A 5-year hourly run leaves about 44,000 CHANOBS files; they must be
    removed before returning, independently of the cleanup flag.
    """
    try:
        for name in os.listdir(run_dir):
            if name.endswith(".CHANOBS_DOMAIN1") or name.endswith(".LDASOUT_DOMAIN1"):
                try:
                    os.unlink(str(run_dir / name))
                except OSError:
                    pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Metric helpers (same keys/pattern as wflow_runner)
# ---------------------------------------------------------------------------

def _batched_nan_metrics() -> Dict[str, float]:
    return {
        "NSE": float("nan"), "KGE": float("nan"), "PBIAS": float("nan"),
        "RMSE": float("nan"), "R2": float("nan"),
        "peak_ratio": float("nan"), "lowflow_ratio": float("nan"),
        "peak_timing_bias_days": float("nan"), "peak_magnitude_bias_pct": float("nan"),
        "recession_k_ratio": float("nan"), "baseflow_index_bias_pct": float("nan"),
    }


def _filter_metrics_window(
    common: List[str], eval_start: str, eval_end: str, label: str,
) -> List[str]:
    if not (eval_start or eval_end):
        return common
    kept = [d for d in common
            if (not eval_start or d >= eval_start) and (not eval_end or d <= eval_end)]
    if len(kept) != len(common):
        logger.info("Evaluation window [%s..%s] keeps %d/%d dates for %s.",
                    eval_start or "-", eval_end or "-", len(kept), len(common), label)
    if not kept:
        logger.warning("Evaluation window [%s..%s] leaves no sim/obs overlap for %s.",
                       eval_start or "-", eval_end or "-", label)
    return kept


# ---------------------------------------------------------------------------
# mpirun execution, with a watchdog for a process that does not exit
# ---------------------------------------------------------------------------

def _run_wrfhydro_subprocess(
    run_dir: Path, base_cfg, log_path: str, run_id: int,
    final_expected_name: str, timeout: int = 4 * 3600,
) -> Tuple[bool, str]:
    """Run WRF-Hydro via mpirun in *run_dir*. Returns (success, err_tail).

    Success is either (a) "The model finished successfully" in stdout, or
    (b) the FINAL expected CHANOBS file exists (WRF-Hydro/mpich sometimes
    gets SIGKILL'd or livelocks in MPI finalize AFTER writing all output;
    both have been observed). An exit-livelock watchdog polls the run
    dir: once the final CHANOBS has existed for >180 s with the process
    still alive, the whole process group is killed and the complete output
    is treated as success. Mid-run crashes fail the final-file check.
    """
    mpirun = str(getattr(base_cfg, "mpirun_exe", "mpirun"))
    nproc = int(getattr(base_cfg, "nproc", 1) or 1)
    cmd = [mpirun, "-n", str(nproc), "./wrfhydro.exe"]

    t0 = time.time()
    log_lines = [f"=== wrfhydro run {run_id} ===",
                 f"cmd: {' '.join(cmd)}", f"work_dir: {run_dir}"]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(run_dir),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
    except OSError as e:
        logger.error("wrfhydro launch failed for run %d: %s", run_id, e)
        _write_log(log_path, log_lines + [f"LAUNCH FAILED: {e}"])
        return False, str(e)

    final_path = run_dir / final_expected_name
    final_seen_at: Optional[float] = None
    deadline = t0 + timeout
    stdout, stderr = "", ""
    timed_out = False
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=60)
                break
            except subprocess.TimeoutExpired:
                if time.time() >= deadline:
                    raise
                if final_path.exists() and final_seen_at is None:
                    final_seen_at = time.time()
                if final_seen_at and time.time() - final_seen_at > 180:
                    log_lines.append("exit-livelock watchdog: output complete, "
                                     "killing lingering ranks")
                    _killpg(proc)
                    try:
                        stdout, stderr = proc.communicate(timeout=60)
                    except Exception:  # noqa: BLE001
                        pass
                    break
    except subprocess.TimeoutExpired:
        timed_out = True
        _killpg(proc)
        try:
            proc.communicate(timeout=60)
        except Exception:  # noqa: BLE001
            pass

    elapsed = time.time() - t0
    stdout = stdout or ""
    stderr = stderr or ""
    clean_success = "The model finished successfully" in stdout
    produced = final_path.exists()
    success = clean_success or produced
    log_lines += [
        f"exit_code: {proc.returncode}", f"elapsed: {elapsed:.1f}s",
        f"timed_out: {timed_out}", f"clean_success: {clean_success}",
        f"final_chanobs ({final_expected_name}) present: {produced}",
        f"success: {success}",
        "", "--- STDOUT(tail) ---", stdout[-3000:],
        "--- STDERR(tail) ---", stderr[-3000:],
    ]
    _write_log(log_path, log_lines)
    if not success:
        logger.error("wrfhydro run %d failed (rc=%s, timed_out=%s)",
                     run_id, proc.returncode, timed_out)
    return success, stderr[-2000:]


def _killpg(proc) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError) as e:
        logger.warning("killpg failed: %s", e)


def _write_log(log_path: str, lines: List[str]) -> None:
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Daily-discharge CSV writer (mirrors wflow_runner)
# ---------------------------------------------------------------------------

def _write_discharge_csv(csv_path: Path, sim_by_date: Dict[str, float],
                         obs_by_date: Dict[str, float],
                         start_date: str, end_date: str) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        if not sim_by_date:
            return
        keys = sorted(sim_by_date.keys())
        start = datetime.strptime(keys[0], "%Y-%m-%d")
        end = datetime.strptime(keys[-1], "%Y-%m-%d")
    lines = ["date,Q_sim_m3s,Q_obs_m3s"]
    cur = start
    while cur <= end:
        key = cur.strftime("%Y-%m-%d")
        sim_v = sim_by_date.get(key)
        obs_v = obs_by_date.get(key)
        sim_s = f"{sim_v:.4f}" if sim_v is not None else ""
        obs_s = f"{obs_v:.4f}" if obs_v is not None else ""
        lines.append(f"{key},{sim_s},{obs_s}")
        cur += timedelta(days=1)
    csv_path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# One full WRF-Hydro run (single-worker; fallback path)
# ---------------------------------------------------------------------------

def run_once(
    cfg,
    run_id: int,
    params: Dict[str, float],
    phase_tag: str,
    log_path: str,
    output_csv_path: Optional[str] = None,
    cleanup: bool = True,
) -> Tuple[bool, Dict[str, float]]:
    """Execute WRF-Hydro once for the given config and parameter set.

    Applies *params* to the worker's own scoping sets (single-worker
    fallback; the normal nested path is run_once_batched). Returns
    (ok, metrics).
    """
    ok, metrics_by_sid, _sim, _obs = run_once_batched(
        base_cfg=cfg,
        run_id=run_id,
        per_worker_params={cfg.basin_name: params},
        worker_specs=[WorkerSpec(
            subbasin_id=cfg.basin_name,
            hru_fids=list(getattr(cfg, "reach_ids", [])),
            obs_file=cfg.obs_file,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
            gauge_id=str(getattr(cfg, "gauge_id", "") or ""),
            feature_id=int(getattr(cfg, "feature_id", 0) or 0),
            cell_ids=list(getattr(cfg, "cell_ids", [])),
            fine_cell_ids=list(getattr(cfg, "fine_cell_ids", [])),
            bucket_ids=list(getattr(cfg, "bucket_ids", [])),
        )],
        apply_order=[cfg.basin_name],
        phase_tag=phase_tag,
        log_path=log_path,
        output_csv_paths=({cfg.basin_name: output_csv_path}
                          if output_csv_path else None),
        change_types=getattr(cfg, "change_types", None),
        cleanup=cleanup,
    )
    return ok, metrics_by_sid.get(cfg.basin_name, _batched_nan_metrics())


# ---------------------------------------------------------------------------
# Batched single-run entry point (one WRF-Hydro call covers all sub-basins)
# ---------------------------------------------------------------------------

def run_once_batched(
    base_cfg,
    run_id: int,
    per_worker_params: Dict[str, Dict[str, float]],
    worker_specs: List[WorkerSpec],
    apply_order: List[str],
    phase_tag: str,
    log_path: str,
    output_csv_paths: Optional[Dict[str, str]] = None,
    change_types: Optional[Dict[str, str]] = None,
    cleanup: bool = True,
) -> Tuple[bool, Dict[str, Dict[str, float]],
           Dict[str, Dict[str, float]], Dict[str, Dict[str, float]]]:
    """Run WRF-Hydro exactly once with every worker's params on disjoint sets.

    Parameters mirror ``wflow_runner.run_once_batched``:

    base_cfg
        Object exposing basin-wide fields: ``basin_name``,
        ``base_output_dir`` (scratch), ``calib_template_dir``,
        ``forcing_dir``, ``start_date`` / ``end_date``, ``restart_lsm`` /
        ``restart_hydro``, ``mpirun_exe``, ``nproc``, ``change_types``,
        ``param_clamps`` (and optionally ``eval_start_date`` /
        ``eval_end_date`` attached dynamically by graph_nodes).
    per_worker_params
        ``{subbasin_id: {param: value}}``.
    worker_specs
        One WorkerSpec per participating worker (reach/cell/bucket ids +
        obs + gauge/feature ids).
    apply_order
        Outer(downstream)-first ordering; inner sets kept, outer sets minus
        inner (see compute_exclusive_hru_sets), applied independently in
        every id space.

    Returns ``(ok, metrics_by_sid, sim_by_sid, obs_by_sid)``. Both series
    dicts are keyed by EST calendar day ("YYYY-MM-DD").
    """
    ct = dict(getattr(base_cfg, "change_types", {}) or {})
    if change_types:
        ct.update(change_types)

    # Exclusive id sets per space, so each target is touched at most once.
    reaches_by_sid = {s.subbasin_id: [int(x) for x in s.hru_fids] for s in worker_specs}
    cells_by_sid = {s.subbasin_id: [int(x) for x in s.cell_ids] for s in worker_specs}
    fines_by_sid = {s.subbasin_id: [int(x) for x in s.fine_cell_ids] for s in worker_specs}
    buckets_by_sid = {s.subbasin_id: [int(x) for x in s.bucket_ids] for s in worker_specs}
    ex_reaches = compute_exclusive_hru_sets(apply_order, reaches_by_sid)
    ex_cells = compute_exclusive_hru_sets(apply_order, cells_by_sid)
    ex_fines = compute_exclusive_hru_sets(apply_order, fines_by_sid)
    ex_buckets = compute_exclusive_hru_sets(apply_order, buckets_by_sid)

    # Build per-worker blocks preserving apply_order.
    sid_to_spec = {s.subbasin_id: s for s in worker_specs}
    blocks: List[Tuple[str, Dict[str, float], Dict[str, str],
                       List[int], List[int], List[int], List[int]]] = []
    for sid in apply_order:
        if sid not in per_worker_params or sid not in sid_to_spec:
            continue
        blocks.append((sid, per_worker_params[sid], ct,
                       ex_cells.get(sid, []), ex_fines.get(sid, []),
                       ex_buckets.get(sid, []), ex_reaches.get(sid, [])))

    # ─── Stage the run dir ────────────────────────────────────────────
    work_root = Path(base_cfg.base_output_dir) / f"{base_cfg.basin_name}_wrfhydro_cali_batched"
    work_root.mkdir(parents=True, exist_ok=True)
    run_tag = f"run{run_id}_{phase_tag}".replace(" ", "_")

    nan = _batched_nan_metrics()
    try:
        run_dir = _make_working_run_dir(base_cfg, work_root, run_tag)
    except Exception as e:  # noqa: BLE001
        logger.error("wrfhydro staging failed for run %d: %s", run_id, e)
        import traceback
        logger.error(traceback.format_exc())
        return False, {s.subbasin_id: dict(nan) for s in worker_specs}, {}, {}

    # ─── Apply parameters + wire namelists ────────────────────────────
    try:
        _PARAM_CLAMPS.clear()
        _PARAM_CLAMPS.update({k: tuple(v) for k, v in
                              (getattr(base_cfg, "param_clamps", {}) or {}).items()})
        apply_params_batched(run_dir, blocks)
        kday = patch_namelists(run_dir, base_cfg)
    except Exception as e:  # noqa: BLE001
        logger.error("wrfhydro param application failed for run %d: %s", run_id, e)
        import traceback
        logger.error(traceback.format_exc())
        delete_run_outputs(run_dir)
        if cleanup and run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        return False, {s.subbasin_id: dict(nan) for s in worker_specs}, {}, {}

    # ─── Run WRF-Hydro ────────────────────────────────────────────────
    start_dt = datetime.fromisoformat(str(base_cfg.start_date))
    final_expected = (start_dt + timedelta(days=kday)).strftime("%Y%m%d%H%M") \
        + ".CHANOBS_DOMAIN1"
    ok, _err = _run_wrfhydro_subprocess(
        run_dir, base_cfg, log_path, run_id, final_expected)
    if not ok:
        delete_run_outputs(run_dir)
        if cleanup and run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        return False, {s.subbasin_id: dict(nan) for s in worker_specs}, {}, {}

    # ─── Extract hourly CHANOBS once, aggregate to EST days, score ────
    hourly_by_fid = extract_hourly_chanobs(
        run_dir, [int(s.feature_id) for s in worker_specs]
        + [int(x) for s in worker_specs for x in (getattr(s, "extra_feature_ids", None) or [])])

    eval_start = str(getattr(base_cfg, "eval_start_date", "") or "")
    eval_end = str(getattr(base_cfg, "eval_end_date", "") or "")

    metrics_by_sid: Dict[str, Dict[str, float]] = {}
    sim_by_sid: Dict[str, Dict[str, float]] = {}
    obs_by_sid: Dict[str, Dict[str, float]] = {}

    for spec in worker_specs:
        hourly = dict(hourly_by_fid.get(int(spec.feature_id), {}))
        for extra in (getattr(spec, "extra_feature_ids", None) or []):      # summed multi-reach gauge (任务书18)
            for ts, q in hourly_by_fid.get(int(extra), {}).items():
                hourly[ts] = hourly.get(ts, 0.0) + q
        sim_by_date = aggregate_est_daily(hourly)
        # Restrict to the worker's declared window (dates are ISO -> string
        # comparison is chronological).
        if spec.start_date or spec.end_date:
            sim_by_date = {d: v for d, v in sim_by_date.items()
                           if (not spec.start_date or d >= spec.start_date)
                           and (not spec.end_date or d <= spec.end_date)}
        try:
            obs_by_date = parse_obs_file(Path(spec.obs_file)) if spec.obs_file else {}
        except Exception:  # noqa: BLE001
            obs_by_date = {}

        common = sorted(set(sim_by_date) & set(obs_by_date))
        common = _filter_metrics_window(common, eval_start, eval_end, spec.subbasin_id)
        if not common:
            metrics_by_sid[spec.subbasin_id] = _batched_nan_metrics()
        else:
            sim = [sim_by_date[d] for d in common]
            obs = [obs_by_date[d] for d in common]
            dates = [_date.fromisoformat(d) for d in common]
            m = compute_all_metrics(sim, obs, dates)
            m["n_days"] = len(common)
            metrics_by_sid[spec.subbasin_id] = m

        sim_by_sid[spec.subbasin_id] = sim_by_date
        obs_by_sid[spec.subbasin_id] = obs_by_date

        if output_csv_paths and output_csv_paths.get(spec.subbasin_id):
            try:
                _write_discharge_csv(
                    Path(output_csv_paths[spec.subbasin_id]),
                    sim_by_date, obs_by_date, spec.start_date, spec.end_date)
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to write discharge CSV for %s: %s",
                               spec.subbasin_id, e)

    # CHANOBS/LDASOUT are deleted BEFORE returning, always.
    delete_run_outputs(run_dir)
    if cleanup and run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)

    return True, metrics_by_sid, sim_by_sid, obs_by_sid
