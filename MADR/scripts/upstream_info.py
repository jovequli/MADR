"""Upstream parameter records for models whose inputs are not VIC soil files or Lohmann masks.

A downstream evaluation depends on the accepted parameters of every station above
it. VIC + Lohmann identify those stations by their soil file and routing mask
(vic_runner.UpstreamSoilInfo, routing_utils.UpstreamRoutingInfo). Other models
identify them by station; the field names match the VIC records so the shared
identity, evidence and audit code reads both.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

STATION_TOKEN = "station:"


@dataclass(frozen=True)
class UpstreamLand:
    soil_base: str            # "station:<id>"
    params: Dict[str, float]  # land-surface parameters of that station


@dataclass(frozen=True)
class UpstreamRouting:
    direc_path: str           # "station:<id>"
    params: Dict[str, float]  # routing parameters of that station


def station_of(record) -> str:
    """Station an upstream record belongs to."""
    token = getattr(record, "soil_base", None) or getattr(record, "direc_path", "")
    if not str(token).startswith(STATION_TOKEN):
        raise ValueError("Upstream record is not bound to a station")
    return str(token)[len(STATION_TOKEN):]
