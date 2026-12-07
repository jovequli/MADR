"""VIC + CaMa-Flood in real mode, with stand-ins for the two programs.

The adapter (MADR/scripts/models/vic_cama_flood.py and cama_runner.py) is driven on a small
nested domain: station "up" (two cells) inside station "down" (five cells, a 3 x 2 grid).
The stand-ins are a VIC that writes flux files from the soil file it is given, a channel
script that writes the channel maps from its eight coefficients, and a MAIN_cmf that routes
the yearly runoff files with a storage it carries from year to year. Everything between
them is the code a real run uses: composite soil file, flux-to-runoff conversion, channel
script, upstream channel maps, yearly namelists with restart, outlet series and scoring.

What these tests cannot show is that the real VIC and CaMa-Flood accept the files; one
evaluation on the real installation (tools/check_model.py) shows that.
"""
import csv
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lean_pipeline import FAKE, MADR, read_jsonl  # noqa: E402
from test_models import run_graph  # noqa: E402

try:
    import netCDF4
    import numpy as np
    import pandas as pd
except ImportError:  # the adapter needs them in real mode only
    netCDF4 = None

SOIL_COLUMNS = {"binfilt": 4, "Ds": 5, "Dsmax": 6, "Ws": 7, "soil_d2": 23, "soil_d3": 24}
# (latitude, longitude) of the VIC cells; "down" contains "up".
CELLS = {"up": [(30.875, 100.375), (30.875, 100.625)],
         "down": [(30.875, 100.125), (30.875, 100.375), (30.875, 100.625), (30.625, 100.125), (30.625, 100.375)]}
# Basin maps: west, east, north, south of the 0.25-degree grid; the two grids start at different longitudes.
GRIDS = {"up": (100.25, 100.75, 31.0, 30.75), "down": (100.0, 100.75, 31.0, 30.5)}
START = {"binfilt": 0.2, "Ds": 0.01, "Dsmax": 10.0, "Ws": 0.7, "soil_d2": 0.3, "soil_d3": 1.5,
         "Hc": 0.1, "Hmin": 1.0, "Wc": 2.5, "Wmin": 5.0}
TRUTH = {"up": {**START, "binfilt": 0.12, "Dsmax": 14.0, "Hc": 0.2, "Wc": 3.0},
         "down": {**START, "binfilt": 0.26, "Ds": 0.03, "soil_d2": 0.5, "Hc": 0.14, "Wmin": 6.0}}

FAKE_VIC = r'''#!{python}
"""Stand-in for VIC: one flux file per line of the soil file, from that line's parameters."""
import datetime as dt, json, math, os, sys
settings = dict(line.split()[:2] for line in open(sys.argv[sys.argv.index("-g") + 1]) if len(line.split()) >= 2)
first, last = dt.date(int(settings["STARTYEAR"]), 1, 1), dt.date(int(settings["ENDYEAR"]), 12, 31)
cells = []
for line in open(settings["SOIL"]):
    p = line.split()
    if len(p) < 25:
        continue
    lat, lon, binfilt, ds, dsmax, ws, d2, d3 = (float(p[i]) for i in (2, 3, 4, 5, 6, 7, 23, 24))
    cells.append([lat, lon, binfilt, ds, dsmax, ws, d2, d3])
    with open(os.path.join(settings["RESULT_DIR"], "fluxes_%.3f_%.3f.txt" % (lat, lon)), "w") as out:
        out.write("# SIMULATION: stand-in\n# MODEL_VERSION: stand-in\nYEAR\tMONTH\tDAY\tOUT_PREC\tOUT_RUNOFF\tOUT_BASEFLOW\n")
        day = first
        while day <= last:
            rain = 4.0 + 3.0 * math.sin(day.timetuple().tm_yday / 29.0) + (day.year - first.year) * 0.5
            runoff = rain * (0.15 + binfilt)
            baseflow = 0.4 * ds * dsmax + 0.2 * ws + 0.3 * (d3 - d2)
            out.write("%d\t%d\t%d\t%.4f\t%.4f\t%.4f\n" % (day.year, day.month, day.day, rain, runoff, baseflow))
            day += dt.timedelta(days=1)
with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "vic_calls.jsonl"), "a") as record:
    record.write(json.dumps({{"cwd": os.getcwd(), "cells": cells, "years": [first.year, last.year]}}) + "\n")
'''

CHANNEL_SCRIPT = '''#!/bin/sh
# Stand-in for map/<basin>/src_param/s01-channel_params.sh; HC=9 in a comment is not an assignment.
HC=0.1                 ## depth coefficient; depth = max(HMIN, HC*Q**HP+HO)
HP=0.50
HO=0.00
HMIN=1.0
WC=2.50; WP=0.60; WO=0.00; WMIN=5.0
"{python}" ./calc_rivwth.py $HC $HP $HO $HMIN $WC $WP $WO $WMIN
'''

CALC_RIVWTH = '''"""Stand-in for calc_rivwth: channel maps from the mean discharge map and the eight coefficients."""
import sys
import numpy as np
hc, hp, ho, hmin, wc, wp, wo, wmin = (float(x) for x in sys.argv[1:9])
mean = np.fromfile("../outclm.bin", dtype="<f4")
river = mean > 0
safe = np.where(river, mean, 1.0)
for name, values in (("rivhgt", np.maximum(hmin, hc * safe ** hp + ho)),
                     ("rivwth", np.maximum(wmin, wc * safe ** wp + wo)),
                     ("rivman", np.full(mean.shape, 0.03))):
    np.where(river, values, -9999.0).astype("<f4").tofile("../" + name + ".bin")
np.where(river, np.maximum(wmin, wc * safe ** wp + wo), -9999.0).astype("<f4").tofile("../rivwth_gwdlr.bin")
'''

FAKE_CMF = r'''#!{python}
"""Stand-in for MAIN_cmf: one year of routing from the namelist in the working directory."""
import json, os, re, sys
import netCDF4
import numpy as np
text = open("input_cmf.nam").read()
nam = {{k: v.strip().strip("'") for k, v in re.findall(r"^\s*(\w+)=(.*)$", text, re.M)}}
dims = open(nam["CDIMINFO"]).read().split("\n")
columns, rows = int(dims[0].split()[0]), int(dims[1].split()[0])
storage = 0.0
if nam["LRESTART"] == ".TRUE.":
    if not os.path.isfile(nam["CRESTSTO"]):
        sys.exit("restart file missing: " + nam["CRESTSTO"])
    storage = float(open(nam["CRESTSTO"]).read())
with netCDF4.Dataset(nam["CROFCDF"]) as forcing:
    runoff = np.ma.filled(forcing.variables[nam["CVNROF"]][:], 0.0)
runoff = np.where(runoff < 0, 0.0, runoff)
width = np.fromfile(nam["CRIVWTH"], dtype="<f4").reshape(rows, columns)
depth = np.fromfile(nam["CRIVHGT"], dtype="<f4").reshape(rows, columns)
river = width > 0
release = 1.0 / (1.0 + 0.05 * float((width[river] * depth[river]).mean()))
discharge = []
for day in range(runoff.shape[0]):
    storage += float(runoff[day].sum())
    discharge.append(release * storage * 10.0)
    storage -= release * storage
year = int(nam["SYEAR"])
with netCDF4.Dataset("o_outflw%s.nc" % nam["COUTTAG"], "w") as out:
    out.createDimension("time", len(discharge)), out.createDimension("lat", rows), out.createDimension("lon", columns)
    field = out.createVariable("outflw", "f4", ("time", "lat", "lon"))
    field[:] = np.where(river[None, :, :], np.array(discharge)[:, None, None], 1e20)
open("restart%d010100.nc" % (year + 1), "w").write(repr(storage))
with open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "cmf_calls.jsonl"), "a") as record:
    record.write(json.dumps({{"cwd": os.getcwd(), "year": year, "restart": nam["LRESTART"], "restart_file": nam["CRESTSTO"],
                             "forcing": nam["CROFCDF"], "width": width.tolist(), "depth": depth.tolist()}}) + "\n")
'''


def channel_maps(params, mean):
    """What the stand-in channel script writes for these coefficients (depth, width)."""
    mean = np.where(mean > 0, mean, 1.0)
    depth = np.maximum(params["Hmin"], params["Hc"] * mean ** 0.5)
    width = np.maximum(params["Wmin"], params["Wc"] * mean ** 0.6)
    return depth.astype("<f4"), width.astype("<f4")


def build_domain(tmp, years=(2000, 2001)):
    """A CaMa-Flood package, VIC inputs and a team configuration for the two nested stations."""
    sys.path.insert(0, str(MADR / "tools"))
    from linux_common import configure_provider
    tmp = Path(tmp)
    package = tmp / "cmf_pkg"
    (package / "src").mkdir(parents=True)
    for path, text in ((package / "src" / "MAIN_cmf", FAKE_CMF), (tmp / "vic", FAKE_VIC)):
        path.write_text(text.format(python=sys.executable))
        path.chmod(0o755)
    mean_discharge = {}
    for sid, (west, east, north, south) in GRIDS.items():
        basin = package / "map" / f"{sid}_15min"
        (basin / "src_param").mkdir(parents=True)
        columns, rows = round((east - west) / 0.25), round((north - south) / 0.25)
        (basin / f"diminfo_{sid}_025deg.txt").write_text(
            f"{columns}  !! nXX\n{rows}  !! nYY\n1  !! nFlp\n{columns}  !! nXXin\n{rows}  !! nYYin\n"
            f"inpmat_{sid}_025deg.bin\n{west}  !! west\n{east}  !! east\n{north}  !! north\n{south}  !! south\n")
        mean = np.full((rows, columns), -9999.0, dtype="<f4")
        for lat, lon in CELLS[sid]:   # every VIC cell is a river cell; mean discharge grows eastwards
            mean[round((north - lat) / 0.25 - 0.5), round((lon - west) / 0.25 - 0.5)] = 20.0 + 400.0 * (lon - 100.0)
        mean.tofile(basin / "outclm.bin")
        mean_discharge[sid] = mean
        (basin / "nextxy.bin").write_bytes(b"stand-in")
        (basin / "src_param" / "s01-channel_params.sh").write_text(CHANNEL_SCRIPT.format(python=sys.executable))
        (basin / "src_param" / "calc_rivwth.py").write_text(CALC_RIVWTH)
        soil = tmp / f"soil_{sid}.txt"
        rows_of_soil = []
        for index, (lat, lon) in enumerate(CELLS[sid]):
            fields = ["1", str(index + 1), f"{lat:.4f}", f"{lon:.4f}"] + ["0.5"] * 22
            rows_of_soil.append(" ".join(fields))
        soil.write_text("\n".join(rows_of_soil) + "\n")
        (tmp / f"global_{sid}.txt").write_text(
            "NLAYER 3\nSTARTYEAR 1990\nSTARTMONTH 1\nSTARTDAY 1\nENDYEAR 1990\nENDMONTH 12\nENDDAY 31\n"
            "SOIL placeholder\nRESULT_DIR placeholder\nOUTFILE fluxes\n")
    cfg = json.loads((MADR / "configs" / "vic_cama_flood_example.json").read_text())
    configure_provider(cfg, "claude_cli")
    llm = {key: cfg["workers"][0][key] for key in ("model", "provider", "max_tokens", "api_key_env", "timeout_sec",
           "memory_window", "max_retries", "retry_delay_sec", "base_url", "extra_params")}
    first, last = dt.date(years[0], 1, 1), dt.date(years[1], 12, 31)
    workers = []
    for sid, downstream, outlet in (("up", ["down"], (1, 0)), ("down", [], (1, 1))):
        obs = tmp / f"obs_{sid}.csv"   # placeholder until observations() writes the stand-in's own discharge
        obs.write_text("date,Q\n" + "".join(f"{first + dt.timedelta(days=i)},{1 + i % 7}.0\n"
                                              for i in range((last - first).days + 1)))
        workers.append({"agent_id": f"worker_{sid}", "subbasin_id": sid, "station_code": sid.upper(),
                        **json.loads(json.dumps(llm)), "obs_file": str(obs), "neighbors_downstream": downstream,
                        "is_outlet": not downstream, "soil_base": str(tmp / f"soil_{sid}.txt"),
                        "global_base": str(tmp / f"global_{sid}.txt"),
                        "cama_flood_config": {"basin_map": f"{sid}_15min", "diminfo": f"diminfo_{sid}_025deg.txt",
                                              "forcing_dir": str(tmp / "forcing" / sid),
                                              "outlet": {"ix": outlet[0], "iy": outlet[1]}}})
    cfg.update(workers=workers, outlet_subbasin_id="down", vic_exe=str(tmp / "vic"), test_only=True, run_name="cama",
               cama_flood_config={"cmf_pkg_dir": str(package), "omp_threads": 1},
               simulation_period={"start_year": years[0], "end_year": years[1]},
               warmup_period={"start_year": years[0], "end_year": years[0]},
               evaluation_period={"start_year": years[0] + 1, "end_year": years[1]}, max_rounds=6)
    cfg["leader"]["agent_id"] = "leader_down"
    cfg["phase_config"]["pipeline"] = [
        {"name": "VIC_ONLY", "max_rounds": 3, "mc_rounds": 2, "mc_candidates": 2, "patience_rounds": None},
        {"name": "CAMA_FLOOD_ONLY", "max_rounds": 2, "mc_rounds": 0, "mc_candidates": 0, "patience_rounds": None},
        {"name": "JOINT", "max_rounds": 1, "mc_rounds": 0, "mc_candidates": 0, "patience_rounds": None}]
    cfg["llm_failure_policy"]["retry_delay_sec"] = 0
    cfg.pop("output_root", None)
    for agent in [cfg["leader"], *cfg["workers"]]:
        agent["extra_params"].update(cli_binary=str(FAKE / "claude"))
    return cfg, mean_discharge


def executor_of(cfg, out):
    sys.path.insert(0, str(MADR))
    from scripts import model_spec
    from scripts.model_executors import build_executor
    model_spec.activate(cfg)
    executor = build_executor(cfg, cfg["workers"], str(out), "real")
    executor.configure_runtime_audit(str(out))
    return executor


def upstream_records(params_by_station):
    from scripts import model_spec
    from scripts.upstream_info import STATION_TOKEN, UpstreamLand, UpstreamRouting
    spec = model_spec.active()
    land = [UpstreamLand(STATION_TOKEN + sid, {k: p[k] for k in spec.land_keys}) for sid, p in params_by_station.items()]
    routing = [UpstreamRouting(STATION_TOKEN + sid, {k: p[k] for k in spec.routing_keys})
               for sid, p in params_by_station.items()]
    return land, routing


def observations(cfg, tmp):
    """Observations = the stand-in's discharge for TRUTH; one file tab-separated, one comma-separated."""
    executor = executor_of(cfg, Path(tmp) / "truth_run")
    for sid, above in (("up", {}), ("down", {"up": TRUTH["up"]})):
        series = Path(tmp) / f"truth_{sid}.csv"
        ok, _ = executor.evaluate(sid, 0, 0, dict(TRUTH[sid]), above, "truth", str(Path(tmp) / "truth.log"),
                                  lambda *a, **k: None, discharge_file=series)
        assert ok
        with series.open() as stream:
            rows = list(csv.DictReader(stream))
        separator = "\t" if sid == "up" else ","
        worker = next(w for w in cfg["workers"] if w["subbasin_id"] == sid)
        Path(worker["obs_file"]).write_text(
            separator.join(("dates" if sid == "up" else "date", "Q")) + "\n"
            + "".join(f"{row['date']}{separator}{row['Q_sim_m3s']}\n" for row in rows))
    for name in ("vic_calls.jsonl",):
        (Path(tmp) / name).unlink()
    (Path(tmp) / "cmf_pkg" / "src" / "cmf_calls.jsonl").unlink()


def reference_runoff(vic_result_dir, west, north, nlat, nlon, years):
    """A reference flux-to-runoff conversion (one read of every flux file per year), as arrays by year."""
    import glob
    import re
    files = sorted(glob.glob(os.path.join(vic_result_dir, "*fluxes_*.txt")))
    header_skip = ridx = bidx = None
    with open(files[0]) as f:
        for i, ln in enumerate(f):
            if ln.startswith("#"):
                continue
            if ln.strip().startswith("YEAR"):
                cols = ln.strip().split()
                ridx = next(j for j, c in enumerate(cols) if "OUT_RUNOFF" in c)
                bidx = next(j for j, c in enumerate(cols) if "OUT_BASEFLOW" in c)
                header_skip = i + 1
                break
    pat = re.compile(r"fluxes_(-?\d+\.\d+)_(-?\d+\.\d+)\.txt$")
    cells = []
    for p in files:
        m = pat.search(os.path.basename(p))
        lat, lon = float(m.group(1)), float(m.group(2))
        li, xi = int(round((north - lat) / 0.25 - 0.5)), int(round((lon - west) / 0.25 - 0.5))
        if 0 <= li < nlat and 0 <= xi < nlon:
            cells.append((li, xi, p))
    result = {}
    for year in years:
        ndays = 366 if (year % 4 == 0 and year % 100 != 0) or year % 400 == 0 else 365
        R = np.full((ndays, nlat, nlon), -9999.0, dtype=np.float32)
        for li, xi, path in cells:
            df = pd.read_csv(path, sep=r"\s+", skiprows=header_skip, header=None, engine="c")
            yr = df[df.iloc[:, 0] == year]
            if not len(yr):
                continue
            r = (yr.iloc[:, ridx].values + yr.iloc[:, bidx].values).astype(np.float32)
            n = min(len(r), ndays)
            R[:n, li, xi] = r[:n]
        result[year] = R
    return result


@unittest.skipIf(netCDF4 is None, "real mode of VIC + CaMa-Flood needs numpy, pandas and netCDF4")
class VicCamaFloodRealMode(unittest.TestCase):
    def test_one_evaluation_of_each_station(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, mean = build_domain(tmp)
            observations(cfg, tmp)
            executor = executor_of(cfg, tmp / "run")
            package = tmp / "cmf_pkg"
            up_accepted = {**START, "binfilt": 0.1, "Dsmax": 12.0, "Hc": 0.3, "Wmin": 7.0}
            ok, metrics = executor.run("up", 1, 1, dict(up_accepted), phase_tag="round_1_c1")
            self.assertTrue(ok, metrics)
            self.assertEqual(metrics["diagnostic_status"], "complete_daily_observations")
            candidate = {**START, "binfilt": 0.3, "soil_d2": 0.6, "Hc": 0.05, "Wc": 3.5}
            land, routing = upstream_records({"up": up_accepted})
            ok, metrics = executor.run("down", 1, 1, dict(candidate), phase_tag="round_1_c1",
                                       upstream_soil_info=land, upstream_routing_info=routing)
            self.assertTrue(ok, metrics)
            for key in ("NSE", "KGE", "PBIAS", "peak_timing_bias_days", "recession_k_ratio", "baseflow_index_bias_pct"):
                self.assertIn(key, metrics)
            self.assertEqual((metrics["evaluation_start"], metrics["evaluation_end"]), ("2001-01-01", "2001-12-31"))

            # VIC: the cells of "up" inside "down" carry the accepted parameters of "up", the others the candidate.
            vic_calls = read_jsonl(tmp / "vic_calls.jsonl")
            self.assertEqual(len(vic_calls), 2)
            self.assertEqual(vic_calls[1]["years"], [2000, 2001])
            written = {(lat, lon): dict(zip(("binfilt", "Ds", "Dsmax", "Ws", "soil_d2", "soil_d3"), rest))
                       for lat, lon, *rest in vic_calls[1]["cells"]}
            for cell in CELLS["down"]:
                owner = up_accepted if cell in CELLS["up"] else candidate
                self.assertEqual(written[cell], {key: owner[key] for key in SOIL_COLUMNS}, cell)

            # Runoff files: one per year on the grid of the basin map, runoff + baseflow of each cell's flux file.
            with netCDF4.Dataset(tmp / "forcing" / "down" / "down_runoff_1d_2000.nc") as forcing:
                field = forcing.variables["Runoff"]
                self.assertEqual(field.shape, (366, 2, 3))
                self.assertTrue(np.ma.is_masked(field[0, 1, 2]))          # no VIC cell there
                self.assertEqual(list(np.round(forcing.variables["lon"][:], 3)), [100.125, 100.375, 100.625])
                first_day = float(field[0, 0, 1])
            flux = (tmp / "run" / "model_scratch" / "down_calibration_ai" / "current_run" / "vic_result"
                    / "fluxes_30.875_100.375.txt").read_text().split("\n")[3].split()
            self.assertAlmostEqual(first_day, float(flux[4]) + float(flux[5]), places=4)

            # Channel script and maps: the candidate's coefficients, and the fixed exponents and offsets.
            script = (package / "map" / "down_15min" / "src_param" / "s01-channel_params.sh").read_text()
            for line in ("HC=0.0500", "HP=0.5000", "HO=0.0000", "HMIN=1.0000",
                         "WC=3.5000; WP=0.6000; WO=0.0000; WMIN=5.0000"):
                self.assertIn(line, script)
            self.assertIn("HC=9 in a comment", script)
            depth = np.fromfile(package / "map" / "down_15min" / "rivhgt.bin", dtype="<f4").reshape(2, 3)
            width = np.fromfile(package / "map" / "down_15min" / "rivwth_gwdlr.bin", dtype="<f4").reshape(2, 3)
            own_depth, own_width = channel_maps(candidate, mean["down"])
            up_depth, up_width = channel_maps(up_accepted, mean["up"])
            np.testing.assert_allclose(depth[:, 0], own_depth[:, 0])       # own cells: the candidate
            np.testing.assert_allclose(depth[1, 1], own_depth[1, 1])
            np.testing.assert_allclose(depth[0, 1:], up_depth[0, :])       # the reach of "up": its accepted values,
            np.testing.assert_allclose(width[0, 1:], up_width[0, :])       # one column to the east in this grid
            self.assertFalse(np.allclose(depth[0, 1:], own_depth[0, 1:]))

            # CaMa-Flood: one start per year, the second year from the first year's state, with these maps.
            cmf = [c for c in read_jsonl(package / "src" / "cmf_calls.jsonl") if c["cwd"].endswith("/out/down")]
            self.assertEqual([(c["year"], c["restart"]) for c in cmf], [(2000, ".FALSE."), (2001, ".TRUE.")])
            self.assertEqual(cmf[1]["restart_file"], "./restart2001010100.nc")
            self.assertTrue(cmf[1]["forcing"].endswith("forcing/down/down_runoff_1d_2001.nc"))
            np.testing.assert_allclose(np.array(cmf[0]["depth"]), depth)

            # The discharge behind the metrics is kept with the evaluation record; counters as for other models.
            saved = sorted((tmp / "run" / "native_audit" / "candidates").glob("*/discharge.csv"))
            self.assertEqual(len(saved), 2)
            with saved[0].open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual((rows[0]["date"], rows[-1]["date"], len(rows)), ("2000-01-01", "2001-12-31", 731))
            counts = executor.get_accounting()
            self.assertEqual((counts["candidate_evaluations"], counts["actual_vic_launches"], counts["routing_launches"]),
                             (2, 2, 2))

            # The answer is the stand-in's truth: evaluating it gives a perfect score at both stations.
            land, routing = upstream_records({"up": TRUTH["up"]})
            ok, at_truth = executor.run("down", 2, 1, dict(TRUTH["down"]), phase_tag="round_2_c1",
                                        upstream_soil_info=land, upstream_routing_info=routing)
            self.assertTrue(ok and at_truth["NSE"] > 0.9999, at_truth)
            self.assertLess(metrics["NSE"], at_truth["NSE"])

    def test_the_runoff_files_equal_those_of_release_0_3_0(self):
        """A flux file is now read once instead of once per year; the arrays written are the same."""
        sys.path.insert(0, str(MADR))
        from scripts.models import cama_runner
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp, years=(1999, 2001))
            executor = executor_of(cfg, tmp / "run")
            cama = executor._stations["down"]["cama"]
            result = tmp / "vic_result"
            result.mkdir()
            rng = np.random.default_rng(7)
            for index, (lat, lon) in enumerate(CELLS["down"] + [(40.125, 100.125)]):   # the last one is off the grid
                first = dt.date(1999, 1, 1) if index != 2 else dt.date(1999, 7, 1)     # one cell starts in mid-year
                days = [first + dt.timedelta(days=i) for i in range((dt.date(2001, 12, 31) - first).days + 1)]
                with (result / f"fluxes_{lat:.3f}_{lon:.3f}.txt").open("w") as out:
                    out.write("# a\n# b\nYEAR\tMONTH\tDAY\tOUT_PREC\tOUT_RUNOFF\tOUT_EVAP\tOUT_BASEFLOW\n")
                    for day in days:
                        a, b = rng.random(2)
                        out.write(f"{day.year}\t{day.month}\t{day.day}\t1.0\t{a * 9:.4f}\t0.5\t{b:.4f}\n")
            done = cama_runner.fluxes_to_runoff("down", result, cama)
            self.assertEqual(done, {"flux_files": 6, "cells_converted": 5})
            expected = reference_runoff(str(result), 100.0, 31.0, 2, 3, (1999, 2000, 2001))
            for year, array in expected.items():
                with netCDF4.Dataset(tmp / "forcing" / "down" / f"down_runoff_1d_{year}.nc") as forcing:
                    written = np.ma.filled(forcing.variables["Runoff"][:], -9999.0)
                np.testing.assert_array_equal(written, array)
            self.assertEqual(expected[2000].shape[0], 366)

    def test_the_channel_phase_runs_vic_once(self):
        """In the CaMa-Flood-only phase VIC and the runoff files are made once; a changed land value is refused."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp)
            observations(cfg, tmp)
            executor = executor_of(cfg, tmp / "run")
            status = executor.prepare_routing_cache("up", dict(START))
            self.assertEqual((status["status"], status["native_calls"]), ("prepared", 1))
            results = []
            for index, change in enumerate(({"Hc": 0.2}, {"Wc": 3.2, "Hmin": 1.4}, {})):
                ok, metrics = executor.run("up", 5, index + 1, {**START, **change}, phase_tag=f"round_5_c{index + 1}")
                self.assertTrue(ok, metrics)
                results.append(metrics["NSE"])
            self.assertEqual(len(read_jsonl(tmp / "vic_calls.jsonl")), 1)           # the preparation only
            self.assertEqual(len(set(results)), 3)                                   # the channel values reach CaMa-Flood
            counts = executor.get_accounting()
            self.assertEqual((counts["actual_vic_launches"], counts["routing_launches"], counts["cache_hits"]), (1, 3, 3))
            ok, metrics = executor.run("up", 6, 1, {**START, "binfilt": 0.25}, phase_tag="round_6_c1")
            self.assertFalse(ok)
            self.assertIn("Land-surface parameters changed", metrics["native_error"])
            executor.clear_routing_cache()
            ok, _ = executor.run("up", 7, 1, {**START, "binfilt": 0.25}, phase_tag="round_7_c1")
            self.assertTrue(ok)
            self.assertEqual(len(read_jsonl(tmp / "vic_calls.jsonl")), 2)

    def test_three_nested_stations_keep_their_own_reaches(self):
        """Upstream maps are applied from the nearest station to the most upstream one."""
        sys.path.insert(0, str(MADR))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp)
            executor = executor_of(cfg, tmp / "run")
            executor.above = {"top": set(), "up": {"top"}, "down": {"up", "top"}}
            executor._stations["top"] = executor._stations["up"]
            for given in ({"top": {}, "up": {}}, {"up": {}, "top": {}}):
                self.assertEqual(executor._upstream_order("down", given), ["up", "top"])
            with self.assertRaisesRegex(ValueError, "without configuration"):
                executor._upstream_order("down", {"elsewhere": {}})

    def test_wrong_inputs_are_refused(self):
        sys.path.insert(0, str(MADR))
        from scripts.models import cama_runner
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp)
            observations(cfg, tmp)

            def refused(pattern, change, error=ValueError):
                changed = json.loads(json.dumps(cfg))
                change(changed)
                with self.assertRaisesRegex(error, pattern):
                    executor_of(changed, tmp / "refused")
            refused("reuse_runoff", lambda c: c["cama_flood_config"].update(reuse_runoff=True))
            refused("differs from the configured period", lambda c: c["cama_flood_config"].update(start_year=1990))
            refused("whole calendar years", lambda c: c["simulation_period"].update(start_date="2000-03-01"))
            refused("share one basin map", lambda c: c["workers"][0]["cama_flood_config"].update(basin_map="down_15min"))
            refused("outlet", lambda c: c["workers"][1]["cama_flood_config"].update(outlet={"lat": 30.6, "lon": 100.4}),
                    RuntimeError)
            refused("outside the 2 x 1 grid", lambda c: c["workers"][0]["cama_flood_config"].update(outlet={"ix": 2, "iy": 0}),
                    RuntimeError)
            refused("cama_main", lambda c: c["cama_flood_config"].update(cmf_pkg_dir=str(tmp / "nowhere")), RuntimeError)
            # An outlet that is not a river cell: CaMa-Flood writes its missing value there.
            changed = json.loads(json.dumps(cfg))
            changed["workers"][1]["cama_flood_config"]["outlet"] = {"ix": 2, "iy": 1}
            executor = executor_of(changed, tmp / "no_river")
            ok, metrics = executor.run("down", 1, 1, dict(START), phase_tag="round_1_c1",
                                       upstream_soil_info=upstream_records({"up": START})[0],
                                       upstream_routing_info=upstream_records({"up": START})[1])
            self.assertFalse(ok)
            self.assertIn("not a river cell", metrics["native_error"])
            # A failing CaMa-Flood year is a failed evaluation that names the log.
            main = tmp / "cmf_pkg" / "src" / "MAIN_cmf"
            main.write_text("#!/bin/sh\necho no licence\nexit 3\n")
            executor = executor_of(cfg, tmp / "failing")
            ok, metrics = executor.run("up", 1, 1, dict(START), phase_tag="round_1_c1")
            self.assertFalse(ok)
            self.assertRegex(metrics["native_error"], r"MAIN_cmf exited 3 in year 2000; see .*log_CaMa_2000.txt")
            # Observations: tab or comma, date or dates, Q or the last column; negative values are missing days.
            path = tmp / "obs.txt"
            path.write_text("date,flow\n2000-01-01,5\n2000-01-02,-9999\nnot a date,4\n2000-01-03,7.5\n2003-01-01,1\n")
            self.assertEqual(cama_runner.read_observations(path, dt.date(2000, 1, 1), dt.date(2001, 12, 31)),
                             {dt.date(2000, 1, 1): 5.0, dt.date(2000, 1, 3): 7.5})

    def test_one_evaluation_without_an_llm(self):
        """tools/check_model.py: the outlet with the starting values at every station; a failing step is named."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp)
            observations(cfg, tmp)
            (tmp / "team.json").write_text(json.dumps(cfg))
            command = [sys.executable, "-B", str(MADR / "tools" / "check_model.py"), "--team-config",
                       str(tmp / "team.json"), "--workdir", str(tmp / "check")]
            done = subprocess.run(command, capture_output=True, text=True, cwd=MADR)
            self.assertEqual(done.returncode, 0, done.stdout[-2000:] + done.stderr[-2000:])
            self.assertIn("model run: ok", done.stdout)
            self.assertIn("evaluated station: down", done.stdout)
            self.assertIn('"n_scored_days": 365', done.stdout)
            cells = read_jsonl(tmp / "vic_calls.jsonl")[-1]["cells"]
            self.assertTrue(all(rest == [START[key] for key in SOIL_COLUMNS] for _, _, *rest in cells))
            (tmp / "vic").write_text("#!/bin/sh\nexit 2\n")
            done = subprocess.run(command, capture_output=True, text=True, cwd=MADR)
            self.assertEqual(done.returncode, 1)
            self.assertIn("model run: FAILED", done.stdout)
            self.assertIn("VIC failed", done.stdout)

    def test_monthly_observations(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp, years=(2000, 2002))
            observations(cfg, tmp)
            worker = cfg["workers"][0]
            with Path(worker["obs_file"]).open() as stream:
                daily = list(csv.DictReader(stream, delimiter="\t"))
            months = {}
            for row in daily:
                months.setdefault(row["dates"][:7], []).append(float(row["Q"]))
            Path(worker["obs_file"]).write_text("date\tQ\n" + "".join(
                f"{month}-01\t{sum(values) / len(values):.4f}\n" for month, values in months.items()))
            executor = executor_of(cfg, tmp / "run")
            ok, metrics = executor.run("up", 1, 1, dict(TRUTH["up"]), phase_tag="round_1_c1")
            self.assertTrue(ok, metrics)
            self.assertEqual(metrics["diagnostic_status"], "monthly_observations_daily_signatures_omitted")
            self.assertGreater(metrics["NSE"], 0.9999)
            self.assertNotIn("recession_k_ratio", metrics)

    def test_a_calibration_run(self):
        """The whole loop in real mode: three phases, six rounds, two stations, the recommended configuration."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cfg, _ = build_domain(tmp)
            observations(cfg, tmp)
            done, summary = run_graph(cfg, tmp, tmp / "run")
            self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])
            self.assertTrue(summary["audit_complete"], json.dumps(summary)[:1500])
            self.assertEqual((summary["mode"], summary["rounds_executed"]), ("real", 6))
            counts = summary["execution_accounting"]
            self.assertEqual(counts["candidate_failures"], 0)
            self.assertEqual(counts["cache_preparation_attempts"], 2)                # one VIC run per station
            self.assertGreater(counts["cache_hits"], 0)                              # for the channel-only phase
            self.assertEqual(counts["routing_launches"], counts["candidate_evaluations"]
                             - counts.get("duplicate_candidate_reuses", 0))
            self.assertEqual(counts["actual_vic_launches"],
                             counts["routing_launches"] - counts["cache_hits"] + counts["cache_preparation_attempts"])
            selection = json.loads((tmp / "run" / "representative_result" / "selection.json").read_text())
            self.assertEqual(selection["mode"], "real")
            self.assertTrue(selection["upstream_vector_audit"]["consistent"])
            # Every VIC run of "down" used, at the cells of "up", parameters that "up" had accepted.
            accepted = [row["params"] for row in read_jsonl(tmp / "run" / "up_ledger.jsonl")] + [START]
            for call in read_jsonl(tmp / "vic_calls.jsonl"):
                if "down_calibration_ai" not in call["cwd"]:
                    continue
                by_cell = {(lat, lon): rest for lat, lon, *rest in call["cells"]}
                for cell in CELLS["up"]:
                    self.assertTrue(any(by_cell[cell] == [row[key] for key in SOIL_COLUMNS] for row in accepted))


class VicWatchdog(unittest.TestCase):
    def test_the_end_of_vic_is_noticed_without_waiting_for_the_next_poll(self):
        """vic_runner polls every 20 s for the heartbeat and the time limit, but waits on the process itself."""
        import time
        sys.path.insert(0, str(MADR))
        from scripts import vic_runner
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name, body in (("vic_ok", "sleep 1\nexit 0\n"), ("vic_bad", "echo broken >&2\nexit 4\n")):
                (tmp / name).write_text("#!/bin/sh\n" + body)
                (tmp / name).chmod(0o755)
            events = []
            for name, expected in (("vic_ok", True), ("vic_bad", False)):
                cfg = vic_runner.RuntimeConfig(
                    basin_name="s", base_output_dir=str(tmp), soil_base="", global_base="", obs_file="",
                    rout_template_dir="", vic_exe=str(tmp / name), rout_exe="", start_year=2000, end_year=2000,
                    runtime_event=lambda event, **details: events.append(event))
                vic_runner.reset_dir(cfg.current_dir)
                started = time.time()
                done = vic_runner.run_vic_with_watchdog(cfg, 1, str(tmp / "global.txt"), str(tmp / "run.log"))
                self.assertEqual(done, expected)
                self.assertLess(time.time() - started, 10)
            self.assertEqual(events, ["vic_launched", "vic_launched"])
            self.assertIn("VIC failed. returncode=4", (tmp / "run.log").read_text())


if __name__ == "__main__":
    unittest.main()
