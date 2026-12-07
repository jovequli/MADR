"""SWAT+ with its internal channel routing.

Configuration, top level or per worker: txtinout_template (read-only TxtInOut
directory), swatplus_exe and subbasin_attrs_file (JSON listing every HRU with
its area). Per worker: obs_file and hru_fids (HRUs draining to the gauge);
optional channel_id to score routed channel outflow instead of HRU water yield.
"""
from __future__ import annotations

from types import SimpleNamespace

from . import swatplus_runner
from .whole_basin import WholeBasinExecutor

# Every parameter this adapter can write; a model file calibrates a subset of them.
# "pctchg": percent change of the model's own value. "absval": set the value.
# HRU, soil and aquifer parameters are written for each station's own HRUs and aquifers.
# surlag (basin) and chn (channels) are written once for the whole basin from the outlet
# station's value, so they cannot be calibrated per station (see whole_basin.py): give
# them in "fixed_parameters" or leave the model's own values.
CHANGE_TYPES = {"cn2": "pctchg", "cn3_swf": "absval", "esco": "absval", "epco": "absval", "petco": "absval",
                "perco": "absval", "ovn": "pctchg", "lat_ttime": "absval", "canmx": "absval",
                "awc": "pctchg", "k": "pctchg",
                "alpha": "absval", "bf_max": "pctchg", "revap_co": "absval", "revap_min": "absval",
                "flo_min": "absval", "deep_seep": "absval",
                "surlag": "absval", "chn": "pctchg",
                "snofall_tmp": "absval", "snomelt_tmp": "absval", "snomelt_max": "absval",
                "snomelt_min": "absval", "snomelt_lag": "absval"}
BASIN_WIDE = ("surlag", "chn")


class SwatStationExecutor(WholeBasinExecutor):
    runner = swatplus_runner
    unit_field = "hru_fids"
    change_types = CHANGE_TYPES

    def configure(self, config, worker_cfgs, output_root):
        from .. import model_spec
        shared = [key for key in BASIN_WIDE if key in model_spec.active().keys]
        if shared and len(worker_cfgs) > 1:
            raise ValueError(", ".join(shared) + ": SWAT+ keeps one value for the whole basin, taken from the outlet "
                             "station; it cannot be calibrated per station. Remove it from the model file and, "
                             "to set a constant, give it in fixed_parameters")
        super().configure(config, worker_cfgs, output_root)

    def station_fields(self, config, worker):
        def field(name):
            return worker.get(name, config.get(name, ""))
        return {"units": list(worker.get("hru_fids", [])), "channel_id": int(worker.get("channel_id", 0) or 0),
                "txtinout_template": field("txtinout_template"), "swatplus_exe": field("swatplus_exe"),
                "subbasin_attrs_file": field("subbasin_attrs_file")}

    def spec_extras(self, station):
        return {"channel_id": station["channel_id"]}

    def base_config(self, station):
        return SimpleNamespace(txtinout_template=station["txtinout_template"], swatplus_exe=station["swatplus_exe"],
                               subbasin_attrs_file=station["subbasin_attrs_file"], change_types=dict(CHANGE_TYPES))

    def input_files(self, subbasin_id):
        station = self._stations[subbasin_id]
        return {"obs_file": station["obs_file"], "swatplus_exe": station["swatplus_exe"],
                "subbasin_attrs_file": station["subbasin_attrs_file"],
                "file_cio": station["txtinout_template"] + "/file.cio"}
