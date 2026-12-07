"""wflow_sbm (Wflow.jl) with its kinematic-wave routing.

Configuration, top level: wflow_model_dir (read-only model directory with
sbm_config.toml and staticmaps.nc) and wflow_run_cmd (command that runs Wflow.jl;
"{config}" is replaced by the run's configuration file). Per worker: obs_file,
gauge_id (column Q_<gauge_id> of the model's gauge output) and cell_ids (linear
grid-cell ids draining to the gauge). Real mode needs xarray and netCDF4.

Optional, top level: wflow_param_clamps, {parameter: [low, high]}: physical limits
applied to a map after it was multiplied; the default keeps Manning roughness
inside 0.01-1.0 on land and 0.015-0.15 in the river.
"""
from __future__ import annotations

from types import SimpleNamespace

from . import wflow_runner
from .whole_basin import WholeBasinExecutor

# "mult": multiply the model's gridded map cell by cell (the map must be a variable of
# staticmaps.nc with this name). "absval": set the value in the station's cells.
CHANGE_TYPES = {"KsatHorFrac": "absval", "KsatVer": "mult", "f": "mult", "SoilThickness": "mult",
                "N": "mult", "N_River": "mult", "TT": "absval", "Cfmax": "absval"}
PARAM_CLAMPS = {"N": [0.01, 1.0], "N_River": [0.015, 0.15]}


class WflowStationExecutor(WholeBasinExecutor):
    runner = wflow_runner
    unit_field = "cell_ids"
    change_types = CHANGE_TYPES

    def station_fields(self, config, worker):
        clamps = config.get("wflow_param_clamps", PARAM_CLAMPS)
        if not isinstance(clamps, dict) or any(
                key not in CHANGE_TYPES or CHANGE_TYPES[key] != "mult" or len(value) != 2 or not value[0] < value[1]
                for key, value in clamps.items()):
            raise ValueError("wflow_param_clamps must map multiplied parameters to [low, high]")
        return {"units": list(worker.get("cell_ids", [])), "gauge_id": int(worker.get("gauge_id", 0) or 0),
                "wflow_model_dir": worker.get("wflow_model_dir", config.get("wflow_model_dir", "")),
                "wflow_run_cmd": worker.get("wflow_run_cmd", config.get("wflow_run_cmd", "")),
                "param_clamps": {key: list(value) for key, value in clamps.items()}}

    def spec_extras(self, station):
        return {"gauge_id": station["gauge_id"]}

    def validate_station(self, subbasin_id):
        """A multiplier needs a map: without one the runner would write the multiplier as the value."""
        issues = super().validate_station(subbasin_id)
        try:
            import netCDF4
            with netCDF4.Dataset(self._stations[subbasin_id]["wflow_model_dir"] + "/staticmaps.nc") as maps:
                names = set(maps.variables)
        except Exception:  # unreadable here: the model run reports it
            return issues
        missing = sorted(key for key, how in CHANGE_TYPES.items() if how == "mult" and key not in names)
        if missing:
            issues.append("staticmaps.nc has no map named " + ", ".join(missing) + "; a multiplier needs one")
        return issues

    def base_config(self, station):
        return SimpleNamespace(wflow_model_dir=station["wflow_model_dir"], wflow_run_cmd=station["wflow_run_cmd"],
                               change_types=dict(CHANGE_TYPES), param_clamps=dict(station["param_clamps"]))

    def input_files(self, subbasin_id):
        station = self._stations[subbasin_id]
        model = station["wflow_model_dir"]
        return {"obs_file": station["obs_file"], "sbm_config": model + "/sbm_config.toml",
                "staticmaps": model + "/staticmaps.nc"}
