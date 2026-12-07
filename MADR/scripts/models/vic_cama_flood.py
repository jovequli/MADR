"""Three-layer VIC with CaMa-Flood river routing.

Every station has its own VIC inputs and its own CaMa-Flood basin map, and both cover
everything above its gauge: a downstream station contains the cells of the stations above
it. One evaluation of a station:

    VIC on the station's cells, its own cells with the candidate and the cells of every
    station above it with that station's accepted land-surface parameters
    -> yearly runoff files
    -> channel maps from the candidate's Hc, Hmin, Wc and Wmin, with the channel maps of
       every station above it built from that station's accepted values
    -> CaMa-Flood -> daily discharge at the outlet cell, scored like every other model.

In the CaMa-Flood-only phase the land-surface parameters are fixed: VIC and the runoff
files are made once when the phase starts and reused by every evaluation of the phase.

Configuration. Top level: vic_exe; optional cama_flood_config with values shared by all
stations. Per worker: obs_file, soil_base, global_base and cama_flood_config (keys in
cama_runner.py). Periods are whole calendar years. Real mode needs numpy, pandas and netCDF4.

models/cama_runner.py lists the steps. Before a calibration, run one evaluation on your
installation: tools/check_model.py --team-config TEAM.json.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any, Dict, List

from .. import model_spec, vic_runner
from ..execution_protocol import period_dates
from ..model_executors import StationExecutor
from ..upstream_info import station_of
from . import cama_runner
from .scoring import score_daily
from .whole_basin import MONTHLY_STATUS


class VicCamaStationExecutor(StationExecutor):
    def configure(self, config, worker_cfgs, output_root):
        spec = model_spec.active()
        if set(spec.routing_keys) != set(cama_runner.CHANNEL_KEYS) or not set(spec.land_keys) <= set(vic_runner.INDEX_MAP):
            raise ValueError("vic_cama_flood writes the VIC soil parameters " + ", ".join(vic_runner.INDEX_MAP)
                             + " and exactly the channel parameters " + ", ".join(cama_runner.CHANNEL_KEYS))
        self.sim_first, self.sim_last, self.eval_first, self.eval_last = period_dates(config)
        whole_years = all((first.month, first.day, last.month, last.day) == (1, 1, 12, 31)
                          for first, last in ((self.sim_first, self.sim_last), (self.eval_first, self.eval_last)))
        if not whole_years:
            raise ValueError("vic_cama_flood works in whole calendar years: give start_year and end_year only")
        self.scratch = str(Path(output_root) / "model_scratch")
        shared = dict(config.get("cama_flood_config") or {})
        direct = {worker["subbasin_id"]: [] for worker in worker_cfgs}
        for worker in worker_cfgs:
            for downstream in worker.get("neighbors_downstream", []):
                if downstream in direct:
                    direct[downstream].append(worker["subbasin_id"])

        def above(sid, seen=()):
            if sid in seen:
                raise ValueError("Cyclic basin topology")
            return {up for parent in direct[sid] for up in {parent} | above(parent, (*seen, sid))}
        self.above = {sid: above(sid) for sid in direct}
        for worker in worker_cfgs:
            sid = worker["subbasin_id"]
            cama = {**shared, **(worker.get("cama_flood_config") or {})}
            if cama.get("reuse_runoff") or cama.get("converter_script"):
                raise ValueError(f"{sid}: cama_flood_config.reuse_runoff and converter_script "
                                 "are not supported: the runoff files are always made from this run's VIC output")
            for key, year in (("start_year", self.sim_first.year), ("end_year", self.sim_last.year),
                              ("eval_start_year", self.eval_first.year), ("eval_end_year", self.eval_last.year)):
                if cama.get(key) is not None and int(cama[key]) != year:
                    raise ValueError(f"{sid}: cama_flood_config.{key}={cama[key]} differs from the configured "
                                     f"period ({year}); remove it or make them equal")
                cama[key] = year
            obs_file = worker.get("obs_file") or cama.get("obs_file") or ""
            if cama.get("obs_file") and cama["obs_file"] != obs_file:
                raise ValueError(f"{sid}: cama_flood_config.obs_file differs from the worker's obs_file")
            cama.setdefault("forcing_prefix", f"{sid}_runoff_1d")
            cama.setdefault("forcing_var", "Runoff")
            self.register_basin(sid, {
                "obs_file": obs_file, "soil_base": worker.get("soil_base", ""),
                "global_base": worker.get("global_base", ""),
                "vic_exe": worker.get("vic_exe", config.get("vic_exe", "")),
                "flux_prefix": worker.get("flux_prefix", "fluxes_"), "cama": cama})
        for label, values in (
                ("basin map", [str(cama_runner.map_dir(s["cama"])) if s["cama"].get("cmf_pkg_dir") and
                               s["cama"].get("basin_map") else None for s in self._stations.values()]),
                ("runoff files", [(s["cama"].get("forcing_dir"), s["cama"]["forcing_prefix"])
                                  for s in self._stations.values()])):
            given = [value for value in values if value is not None]
            if len(set(given)) != len(given):
                raise ValueError(f"Two stations share one {label}: every station needs its own")

    # ---- inputs --------------------------------------------------------------------
    def input_files(self, subbasin_id):
        station = self._stations[subbasin_id]
        cama = station["cama"]
        files = {key: station[key] for key in ("obs_file", "soil_base", "global_base", "vic_exe")}
        if cama.get("cmf_pkg_dir") and cama.get("basin_map") and cama.get("diminfo"):
            basin_map = cama_runner.map_dir(cama)
            files.update(cama_main=str(Path(cama["cmf_pkg_dir"]) / "src" / "MAIN_cmf"),
                         cama_diminfo=str(basin_map / cama["diminfo"]),
                         cama_nextxy=str(basin_map / "nextxy.bin"))
        return files

    def validate_station(self, subbasin_id: str) -> List[str]:
        cama = self._stations[subbasin_id]["cama"]
        issues = [f"cama_flood_config.{key}: missing" for key in ("cmf_pkg_dir", "basin_map", "diminfo", "forcing_dir")
                  if not cama.get(key)]
        outlet = cama.get("outlet") or {}
        if not all(type(outlet.get(key)) is int and outlet[key] >= 0 for key in ("ix", "iy")):
            issues.append("cama_flood_config.outlet: give the outlet cell as {\"ix\": column, \"iy\": row}, from 0")
        if issues:
            return issues
        basin_map = cama_runner.map_dir(cama)
        script = cama_runner.channel_script(basin_map)
        if not script.is_file():
            issues.append(f"channel parameter script: {script}")
        try:
            _, _, _, _, columns, rows = cama_runner.grid_of(basin_map / cama["diminfo"])
            if not (outlet["ix"] < columns and outlet["iy"] < rows):
                issues.append(f"cama_flood_config.outlet: outside the {columns} x {rows} grid of {cama['diminfo']}")
        except (OSError, ValueError, IndexError):
            issues.append(f"diminfo cannot be read: {basin_map / cama['diminfo']}")
        for module in ("numpy", "pandas", "netCDF4"):
            try:
                __import__(module)
            except ImportError:
                issues.append("Python package missing: " + module)
        return issues

    def _upstream_order(self, subbasin_id, upstream) -> List[str]:
        """Stations above the evaluated one, from the nearest to the most upstream.

        The soil writer and the channel maps both let a later station overwrite an earlier one,
        so in this order every cell ends with the values of the innermost station it lies in."""
        unknown = sorted(set(upstream) - set(self._stations))
        if unknown:
            raise ValueError("Upstream station(s) without configuration: " + ", ".join(unknown))
        return sorted(upstream, key=lambda sid: (-len(self.above[sid]), sid))

    # ---- land surface: VIC and the runoff files --------------------------------------
    def _land_surface(self, subbasin_id, run_id, params, upstream_land, tag, log_path, event) -> None:
        station = self._stations[subbasin_id]
        cfg = vic_runner.RuntimeConfig(
            basin_name=subbasin_id, base_output_dir=self.scratch, soil_base=station["soil_base"],
            global_base=station["global_base"], obs_file=station["obs_file"], rout_template_dir="",
            vic_exe=station["vic_exe"], rout_exe="", start_year=self.sim_first.year, end_year=self.sim_last.year,
            flux_prefix=station["flux_prefix"], eval_start_year=self.eval_first.year,
            eval_end_year=self.eval_last.year, runtime_event=event)
        land_keys = model_spec.active().land_keys
        infos = [vic_runner.UpstreamSoilInfo(soil_base=self._stations[sid]["soil_base"],
                                             params={key: upstream_land[sid][key] for key in land_keys})
                 for sid in self._upstream_order(subbasin_id, upstream_land)]
        current = cfg.current_dir
        vic_runner.reset_dir(current)
        event("workspace_ready", current_dir=current)
        result = os.path.join(current, "vic_result")
        vic_runner.ensure_dir(result)
        soil = os.path.join(current, "SOIL_PARAM_COMPLETE.txt")
        vic_runner.write_soil_params(station["soil_base"], soil, params, upstream_soil_infos=infos)
        global_path = os.path.join(current, "global_param.txt")
        vic_runner.write_global_param(station["global_base"], global_path, soil, result,
                                      self.sim_first.year, self.sim_last.year)
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"Run {run_id} VIC for CaMa-Flood: tag={tag}, params={params}\n")
        if not vic_runner.run_vic_with_watchdog(cfg, run_id, global_path, log_path):
            raise RuntimeError("VIC failed; see " + log_path)
        event("runoff_converted", **cama_runner.fluxes_to_runoff(subbasin_id, result, station["cama"]))

    def prepare_fixed_land(self, subbasin_id, params, upstream_soil_info, event) -> Dict[str, Any]:
        """Start of the CaMa-Flood-only phase: one VIC run, whose runoff files every evaluation of the phase reads."""
        log = Path(self.scratch) / "logs" / f"{subbasin_id}_fixed_land.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        upstream_land = {station_of(record): dict(record.params) for record in upstream_soil_info or []}
        self._land_surface(subbasin_id, 99999, params, upstream_land, "fixed_land_for_cama", str(log), event)
        return {"native_calls": 1, "runoff_dir": self._stations[subbasin_id]["cama"]["forcing_dir"]}

    # ---- one evaluation ----------------------------------------------------------------
    def evaluate(self, subbasin_id, run_id, candidate_id, params, upstream, tag, log_path, event,
                 discharge_file=None):
        station = self._stations[subbasin_id]
        cama = station["cama"]
        if subbasin_id in self._fixed_land:
            cama_runner.require_runoff_files(cama)   # written by prepare_fixed_land for these land parameters
        else:
            self._land_surface(subbasin_id, run_id, params, upstream, tag, log_path, event)
        basin_map = cama_runner.map_dir(cama)
        cama_runner.write_channel_params(basin_map, params)
        cama_runner.regenerate_channel_geometry(basin_map)
        order = self._upstream_order(subbasin_id, upstream)
        if order:
            copied = cama_runner.apply_upstream_channel_lock(basin_map, cama, [
                {"params": {key: upstream[sid][key] for key in cama_runner.CHANNEL_KEYS},
                 "cama_flood_config": self._stations[sid]["cama"]} for sid in order])
            event("upstream_channel_maps", stations=order, cells_copied=copied)
        work_dir = Path(cama["cmf_pkg_dir"]) / "out" / subbasin_id
        cama_runner.run_cama_flood(work_dir, cama, event)
        simulated = cama_runner.read_outlet_series(work_dir, cama)
        observed = cama_runner.read_observations(station["obs_file"], self.sim_first, self.sim_last)
        if discharge_file is not None:
            cama_runner.write_discharge_csv(discharge_file, simulated, observed)
        return True, self.score(simulated, observed)

    def score(self, simulated, observed):
        """Daily observations: the shared scoring. Monthly observations (every date on day 1): the six
        volume and fit statistics on monthly means; the daily hydrograph statistics are not computed."""
        if observed and all(day.day == 1 for day in observed):
            sums: Dict[dt.date, List[float]] = {}
            for day, value in simulated.items():
                sums.setdefault(day.replace(day=1), []).append(value)
            months = sorted(month for month in observed
                            if self.eval_first <= month <= self.eval_last and month in sums)
            if len(months) < 10:
                raise ValueError("Insufficient valid observations")
            values = vic_runner.compute_metrics({month: observed[month] for month in months},
                                                {month: sum(sums[month]) / len(sums[month]) for month in months})
            metrics = dict(zip(("NSE", "RMSE", "PBIAS", "KGE", "peak_ratio", "lowflow_ratio"), values))
            metrics.update(evaluation_start=self.eval_first.isoformat(), evaluation_end=self.eval_last.isoformat(),
                           n_scored_days=None, diagnostic_status=MONTHLY_STATUS)
            return metrics
        return score_daily(observed, simulated, self.eval_first, self.eval_last)
