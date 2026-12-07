"""CaMa-Flood side of the VIC + CaMa-Flood combination.

One evaluation of one station:

    1. VIC for the station's grid cells (vic_runner; started by models/vic_cama_flood.py)
    2. raw VIC fluxes -> one runoff NetCDF per year on the grid of the basin map   fluxes_to_runoff
    3. Hc, Hmin, Wc, Wmin into map/<basin_map>/src_param/s01-channel_params.sh     write_channel_params
    4. that script rebuilds the channel width, depth and roughness maps            regenerate_channel_geometry
    5. the channel maps of every station upstream are spliced into the grid        apply_upstream_channel_lock
    6. MAIN_cmf year by year, each year restarting from the state of the last      run_cama_flood
    7. daily discharge at the outlet cell                                          read_outlet_series

Files written outside the run directory: the script and the channel maps
inside the CaMa-Flood package (steps 3 to 5, also in the maps of the upstream stations), the
runoff files in forcing_dir (step 2) and CaMa-Flood's working directory
<cmf_pkg_dir>/out/<station> (step 6). A calibration therefore needs a CaMa-Flood package of its
own: two runs must not use the same package at the same time.

cama_flood_config of a station (top-level values are shared, per-worker values win):

    cmf_pkg_dir         CaMa-Flood package; src/MAIN_cmf is the executable
    basin_map           directory name inside <cmf_pkg_dir>/map/
    diminfo             file name inside the basin map; gives the grid of the runoff files
    inpmat_file         optional; default inpmat_<basin_map with _15min replaced by _025deg>.bin
    forcing_dir         where the yearly runoff files are written
    forcing_prefix      optional; default <station>_runoff_1d (files <prefix>_<year>.nc)
    forcing_var         optional; default Runoff
    outlet              {"ix": column, "iy": row}, counted from 0, row 0 in the north
    manning_river, manning_floodplain, omp_threads   optional; defaults 0.03, 0.10 and 4

Upstream maps are spliced from the station nearest the evaluated gauge to the most upstream
one, so that with three or more nested stations each reach gets the values of its own station.
A flux file that cannot be read, a channel script without one of the four calibrated
variables, and an outlet cell that is not a river cell stop the evaluation.
"""
from __future__ import annotations

import datetime as dt
import glob
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

CHANNEL_KEYS = ("Hc", "Hmin", "Wc", "Wmin")
# depth = max(Hmin, Hc x Q^HP + HO), width = max(Wmin, Wc x Q^WP + WO); Q is the mean discharge.
# The exponents and offsets are not calibrated: CaMa-Flood's defaults.
FIXED = {"HP": 0.5, "HO": 0.0, "WP": 0.6, "WO": 0.0}
RESOLUTION = 0.25            # degrees; grid of the VIC cells and of the runoff files
GEOMETRY_MAPS = ("rivwth", "rivhgt", "rivman", "rivwth_gwdlr")
MISSING_ABOVE = 1e19         # CaMa-Flood writes 1e20 where a cell has no river
YEAR_TIMEOUT_SEC = 4 * 3600  # one simulated year of MAIN_cmf


def map_dir(cama: Dict[str, Any]) -> Path:
    return Path(cama["cmf_pkg_dir"]) / "map" / cama["basin_map"]


def grid_of(diminfo) -> Tuple[float, float, float, float, int, int]:
    """(west, east, north, south, columns, rows) of a basin map, from its diminfo file."""
    lines = Path(diminfo).read_text().split("\n")
    columns, rows = int(lines[0].split()[0]), int(lines[1].split()[0])
    numbers = [float(line.split()[0]) for line in lines
               if line.strip() and line.strip().split()[0].replace(".", "").replace("-", "").isdigit()]
    west, east, north, south = numbers[-4:]
    return west, east, north, south, columns, rows


def runoff_file(cama: Dict[str, Any], year: int) -> Path:
    return Path(cama["forcing_dir"]) / f"{cama['forcing_prefix']}_{year}.nc"


def _days_in(year: int) -> int:
    return 366 if (year % 4 == 0 and year % 100 != 0) or year % 400 == 0 else 365


# ---- step 2: raw VIC fluxes -> yearly runoff NetCDF ---------------------------------------
def fluxes_to_runoff(station: str, vic_result_dir, cama: Dict[str, Any]) -> Dict[str, int]:
    """Write <forcing_prefix>_<year>.nc for every simulated year; runoff = OUT_RUNOFF + OUT_BASEFLOW (mm/day).

    The grid and its edges come from the diminfo file of the basin map. A cell without a flux
    file keeps the fill value -9999. Returns the number of flux files and of cells converted."""
    import netCDF4
    import numpy as np
    import pandas as pd

    west, east, north, south, columns, rows = grid_of(map_dir(cama) / cama["diminfo"])
    nlon = int(round((east - west) / RESOLUTION))
    nlat = int(round((north - south) / RESOLUTION))
    if (nlon, nlat) != (columns, rows):
        raise RuntimeError(f"[{station}] grid mismatch {nlon}x{nlat} vs diminfo {columns}x{rows}")
    lons = west + (np.arange(nlon) + 0.5) * RESOLUTION
    lats = north - (np.arange(nlat) + 0.5) * RESOLUTION   # north -> south

    files = sorted(path for path in glob.glob(os.path.join(str(vic_result_dir), "*fluxes_*.txt"))
                   if not os.path.basename(path).startswith("._"))
    if not files:
        raise FileNotFoundError(f"no VIC flux files (*fluxes_*.txt) in {vic_result_dir}")

    # Header: the line that starts with YEAR names the columns.
    header_skip, runoff_column, baseflow_column = 0, None, None
    with open(files[0]) as stream:
        for index, line in enumerate(stream):
            if line.startswith("#"):
                continue
            if line.strip().startswith("YEAR"):
                names = line.strip().split()
                runoff_column = next((j for j, name in enumerate(names) if "OUT_RUNOFF" in name), None)
                baseflow_column = next((j for j, name in enumerate(names) if "OUT_BASEFLOW" in name), None)
                header_skip = index + 1
                break
    if runoff_column is None or baseflow_column is None:
        raise RuntimeError(f"[{station}] OUT_RUNOFF/OUT_BASEFLOW not found in the header of {files[0]}")

    pattern = re.compile(r"fluxes_(-?\d+\.\d+)_(-?\d+\.\d+)\.txt$")
    series = []   # (row, column, year of each record, runoff + baseflow of each record)
    for path in files:
        match = pattern.search(os.path.basename(path))
        if not match:
            continue
        lat, lon = float(match.group(1)), float(match.group(2))
        row = int(round((north - lat) / RESOLUTION - 0.5))
        column = int(round((lon - west) / RESOLUTION - 0.5))
        if not (0 <= row < nlat and 0 <= column < nlon):
            continue
        try:
            table = pd.read_csv(path, sep=r"\s+", skiprows=header_skip, header=None, engine="c")
            total = (table.iloc[:, runoff_column].values + table.iloc[:, baseflow_column].values).astype(np.float32)
            series.append((row, column, table.iloc[:, 0].to_numpy(), total))
        except Exception as error:
            raise RuntimeError(f"[{station}] cannot read {os.path.basename(path)}: {error}") from error
    if not series:
        raise RuntimeError(f"[{station}] no VIC flux file lies on the grid of {cama['diminfo']}")

    variable = cama["forcing_var"]
    Path(cama["forcing_dir"]).mkdir(parents=True, exist_ok=True)
    for year in range(int(cama["start_year"]), int(cama["end_year"]) + 1):
        ndays = _days_in(year)
        runoff = np.full((ndays, nlat, nlon), -9999.0, dtype=np.float32)
        for row, column, years, total in series:
            values = total[years == year]
            count = min(len(values), ndays)
            if count:
                runoff[:count, row, column] = values[:count]
        with netCDF4.Dataset(runoff_file(cama, year), "w", format="NETCDF4") as dataset:
            dataset.createDimension("time", ndays)
            dataset.createDimension("lat", nlat)
            dataset.createDimension("lon", nlon)
            time = dataset.createVariable("time", "i4", ("time",))
            time.units = f"days since {year}-01-01 00:00:00"
            time.calendar = "standard"
            time[:] = np.arange(ndays)
            latitude = dataset.createVariable("lat", "f4", ("lat",))
            latitude.units = "degrees_north"
            latitude[:] = lats
            longitude = dataset.createVariable("lon", "f4", ("lon",))
            longitude.units = "degrees_east"
            longitude[:] = lons
            field = dataset.createVariable(variable, "f4", ("time", "lat", "lon"),
                                           zlib=True, complevel=4, fill_value=-9999.0)
            field.units = "mm/day"
            field.long_name = "VIC surface+baseflow runoff"
            field[:] = runoff
    return {"flux_files": len(files), "cells_converted": len(series)}


def require_runoff_files(cama: Dict[str, Any]) -> None:
    missing = [year for year in range(int(cama["start_year"]), int(cama["end_year"]) + 1)
               if not runoff_file(cama, year).is_file()]
    if missing:
        raise FileNotFoundError(f"runoff files missing in {cama['forcing_dir']} for {missing}")


# ---- steps 3 and 4: channel coefficients -> channel maps ----------------------------------
def channel_script(basin_map: Path) -> Path:
    return Path(basin_map) / "src_param" / "s01-channel_params.sh"


def write_channel_params(basin_map: Path, params: Dict[str, float]) -> None:
    """Rewrite the assignments of HC, HP, HO, HMIN, WC, WP, WO and WMIN in the channel script.

    Everything else in the script (paths, the calls that rebuild the maps, comments) is kept. An
    assignment is NAME=value outside a comment, alone on its line or next to others."""
    script = channel_script(basin_map)
    if not script.is_file():
        raise FileNotFoundError(f"channel parameter script not found: {script}")
    values = {"HC": params["Hc"], "HMIN": params["Hmin"], "WC": params["Wc"], "WMIN": params["Wmin"], **FIXED}
    lines, seen = [], set()
    for line in script.read_text(encoding="utf-8").splitlines():
        code, mark, comment = line.partition("#")
        for name, value in values.items():
            code, count = re.subn(rf"(?<![A-Za-z0-9_$]){name}=[^\s;]*", f"{name}={float(value):.4f}", code)
            if count:
                seen.add(name)
        lines.append(code + mark + comment)
    missing = sorted({"HC", "HMIN", "WC", "WMIN"} - seen)
    if missing:
        raise ValueError(f"{script} has no assignment of {', '.join(missing)}: the calibrated channel "
                         "parameters would not reach CaMa-Flood")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")


def regenerate_channel_geometry(basin_map: Path) -> None:
    """Run the channel script of the basin map; it rewrites the channel maps from its coefficients."""
    script = channel_script(basin_map)
    done = subprocess.run(["sh", script.name], cwd=str(script.parent), capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"{script.name} of {Path(basin_map).name} exited {done.returncode}:\n"
                           f"stdout={done.stdout[-2000:]}\nstderr={done.stderr[-2000:]}")


# ---- step 5: channel maps of the upstream stations ----------------------------------------
def apply_upstream_channel_lock(down_map: Path, down_cama: Dict[str, Any],
                                upstream: List[Dict[str, Any]]) -> int:
    """Give every reach above an upstream gauge the channel maps of that station's accepted values.

    `upstream`: one {"params": {Hc, Hmin, Wc, Wmin}, "cama_flood_config": ...} per station above
    the evaluated one, ordered from the station nearest the evaluated gauge to the most upstream
    one. For each, the station's own basin map is rebuilt from its values and its river cells are
    copied into the evaluated station's grid at the same latitude and longitude; a later station
    overwrites an earlier one, so every reach ends with the values of the station it belongs to.
    The evaluated station's own cells keep the candidate's maps. Returns the number of cells copied."""
    import numpy as np

    west, _, north, _, columns, rows = grid_of(Path(down_map) / down_cama["diminfo"])
    down = {name: np.fromfile(Path(down_map) / f"{name}.bin", dtype="<f4").reshape(rows, columns)
            for name in GEOMETRY_MAPS}
    copied = 0
    for info in upstream:
        up_cama = info["cama_flood_config"]
        up_map = map_dir(up_cama)
        write_channel_params(up_map, info["params"])
        regenerate_channel_geometry(up_map)
        up_west, _, up_north, _, up_columns, up_rows = grid_of(up_map / up_cama["diminfo"])
        up = {name: np.fromfile(up_map / f"{name}.bin", dtype="<f4").reshape(up_rows, up_columns)
              for name in GEOMETRY_MAPS}
        for up_row in range(up_rows):
            lat = up_north - (up_row + 0.5) * RESOLUTION
            row = int(round((north - lat) / RESOLUTION - 0.5))
            if not 0 <= row < rows:
                continue
            for up_column in range(up_columns):
                if up["rivwth"][up_row, up_column] <= 0:   # river cells only
                    continue
                lon = up_west + (up_column + 0.5) * RESOLUTION
                column = int(round((lon - west) / RESOLUTION - 0.5))
                if not 0 <= column < columns:
                    continue
                for name in GEOMETRY_MAPS:
                    down[name][row, column] = up[name][up_row, up_column]
                copied += 1
    for name in GEOMETRY_MAPS:
        down[name].tofile(Path(down_map) / f"{name}.bin")
    return copied


# ---- step 6: MAIN_cmf ---------------------------------------------------------------------
def build_namelist(cama: Dict[str, Any], year: int, first: bool) -> str:
    """Namelist of one simulated year: NetCDF runoff input and output, restart from the previous year."""
    basin_map = map_dir(cama)
    inpmat = basin_map / (cama.get("inpmat_file")
                          or f"inpmat_{cama['basin_map'].replace('_15min', '_025deg')}.bin")
    restart = ".FALSE." if first else ".TRUE."
    restart_file = "''" if first else f"'./restart{year}010100.nc'"
    return f"""&NRUNVER
  LADPSTP=.TRUE.
  LPTHOUT=.FALSE.
  LRESTART={restart}
/
&NDIMTIME
  CDIMINFO='{basin_map / cama["diminfo"]}'
  DT=86400
  IFRQ_INP=24
/
&NPARAM
  PMANRIV={cama.get("manning_river", 0.03)}D0
  PMANFLD={cama.get("manning_floodplain", 0.10)}D0
  PDSTMTH=10000.D0
  PCADP=0.7
/
&NSIMTIME
  SYEAR={year}
  SMON=1
  SDAY=1
  SHOUR=0
  EYEAR={year + 1}
  EMON=1
  EDAY=1
  EHOUR=0
/
&NMAP
  LMAPCDF=.FALSE.
  CNEXTXY='{basin_map}/nextxy.bin'
  CGRAREA='{basin_map}/ctmare.bin'
  CELEVTN='{basin_map}/elevtn.bin'
  CNXTDST='{basin_map}/nxtdst.bin'
  CRIVLEN='{basin_map}/rivlen.bin'
  CFLDHGT='{basin_map}/fldhgt.bin'
  CRIVWTH='{basin_map}/rivwth_gwdlr.bin'
  CRIVHGT='{basin_map}/rivhgt.bin'
  CRIVMAN='{basin_map}/rivman.bin'
/
&NRESTART
  CRESTSTO={restart_file}
  CRESTDIR='./'
  CVNREST='restart'
  LRESTCDF=.TRUE.
  IFRQ_RST=0
/
&NFORCE
  LINPCDF=.TRUE.
  LINTERP=.TRUE.
  CINPMAT='{inpmat}'
  CROFCDF='{runoff_file(cama, year)}'
  CVNROF='{cama["forcing_var"]}'
  SYEARIN={year}
  SMONIN=1
  SDAYIN=1
  SHOURIN=0
/
&NOUTPUT
  COUTDIR='./'
  CVARSOUT='outflw'
  COUTTAG='{year}'
  LOUTCDF=.TRUE.
  NDLEVEL=0
  IFRQ_OUT=24
/
&NBOUND
/
&NDAMOUT
/
&NLEVEE
/
"""


def run_cama_flood(work_dir: Path, cama: Dict[str, Any], event: Callable[..., None]) -> None:
    """Run MAIN_cmf once per simulated year in a fresh working directory.

    CaMa-Flood opens one runoff file per run, so the years are run in order and each year after
    the first starts from the restart file the previous year wrote."""
    binary = Path(cama["cmf_pkg_dir"]) / "src" / "MAIN_cmf"
    if not binary.is_file():
        raise FileNotFoundError(f"MAIN_cmf not found at {binary}")
    work_dir = Path(work_dir)
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    os.symlink(str(binary), str(work_dir / "MAIN_cmf"))   # the namelist is read from the working directory
    environment = os.environ.copy()
    environment.setdefault("OMP_NUM_THREADS", str(cama.get("omp_threads", 4)))
    first_year, last_year = int(cama["start_year"]), int(cama["end_year"])
    require_runoff_files(cama)
    for year in range(first_year, last_year + 1):
        (work_dir / "input_cmf.nam").write_text(build_namelist(cama, year, first=year == first_year),
                                                encoding="utf-8")
        log = work_dir / f"log_CaMa_{year}.txt"
        with log.open("w") as stream:
            process = subprocess.Popen(["./MAIN_cmf"], cwd=str(work_dir), env=environment,
                                       stdout=stream, stderr=subprocess.STDOUT)
            try:
                if year == first_year:   # one routing launch per evaluation in the audit's counters
                    event("routing_launched", pid=process.pid, executable=str(binary),
                          routing_directory=str(work_dir), years=[first_year, last_year])
                code = process.wait(timeout=YEAR_TIMEOUT_SEC)
            except BaseException:
                process.kill()
                process.wait()
                raise
        if code != 0:
            raise RuntimeError(f"MAIN_cmf exited {code} in year {year}; see {log}")


# ---- step 7: discharge at the outlet cell -------------------------------------------------
def read_outlet_series(work_dir: Path, cama: Dict[str, Any]) -> Dict[dt.date, float]:
    """Daily discharge (m3/s) of the outlet cell for every simulated year, by calendar date.

    Output files are o_outflw<year>.nc with shape (time, rows, columns); each starts on 1 January."""
    import netCDF4
    import numpy as np

    column, row = int(cama["outlet"]["ix"]), int(cama["outlet"]["iy"])
    series: Dict[dt.date, float] = {}
    for year in range(int(cama["start_year"]), int(cama["end_year"]) + 1):
        path = Path(work_dir) / f"o_outflw{year}.nc"
        if not path.is_file():
            raise FileNotFoundError(f"CaMa-Flood wrote no {path.name} in {work_dir}")
        with netCDF4.Dataset(str(path)) as dataset:
            name = "outflw" if "outflw" in dataset.variables else \
                next(key for key in dataset.variables if "outflw" in key.lower())
            values = np.ma.filled(dataset.variables[name][:, row, column].astype("float64"), np.nan)
        if not np.all(np.isfinite(values)) or np.any(np.abs(values) >= MISSING_ABOVE):
            raise ValueError(f"outlet cell ix={column}, iy={row} of {cama['basin_map']} has no discharge in "
                             f"{path.name}: it is not a river cell of this map")
        first = dt.date(year, 1, 1)
        for index, value in enumerate(values):
            series[first + dt.timedelta(days=index)] = float(value)
    return series


def read_observations(path, first: dt.date, last: dt.date) -> Dict[dt.date, float]:
    """Observed discharge by date. Tab- or comma-separated text with a column date (or dates) and a
    column Q (otherwise the last column is read). Rows without a readable date or value, and negative
    values, are left out."""
    import pandas as pd

    with open(path, encoding="utf-8-sig", errors="ignore") as stream:
        separator = "\t" if "\t" in stream.readline() else ","
    table = pd.read_csv(path, sep=separator, encoding="utf-8-sig")
    table.columns = [str(name).strip() for name in table.columns]
    date_column = next((name for name in ("date", "dates") if name in table.columns), None)
    if date_column is None:
        raise ValueError(f"{path}: no column named date or dates")
    value_column = "Q" if "Q" in table.columns else table.columns[-1]
    dates = pd.to_datetime(table[date_column], errors="coerce")
    values = pd.to_numeric(table[value_column], errors="coerce")
    observed: Dict[dt.date, float] = {}
    for stamp, value in zip(dates, values):
        if pd.isna(stamp) or pd.isna(value):
            continue
        day = stamp.date()
        if value >= 0 and first <= day <= last and day not in observed:   # negative values mark missing days
            observed[day] = float(value)
    return observed


def write_discharge_csv(path, simulated: Dict[dt.date, float], observed: Dict[dt.date, float]) -> None:
    """The simulated discharge of one evaluation next to the observations, in the format of the other models."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    lines = ["date,Q_sim_m3s,Q_obs_m3s"]
    for day in sorted(simulated):
        value = observed.get(day)
        lines.append(f"{day.isoformat()},{simulated[day]:.4f},{'' if value is None else format(value, '.4f')}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
