#!/usr/bin/env python3
"""Wrapper of the toy model: what a user writes to connect a model through "run_command".

usage: run_toy.py <request.json> <output.csv>

It reads the parameters of the evaluated station and of the stations above it from the
request, simulates daily discharge and writes "date,discharge" lines. A real wrapper
would write the parameters into the model's input files, start the model and convert
its output; this one computes a linear reservoir driven by a fixed synthetic rainfall.
"""
import datetime as dt
import hashlib
import json
import sys


def rainfall(station, days):
    out = []
    for index in range(days):
        u = int(hashlib.sha256(f"{station}-{index}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        out.append(40.0 * u if u > 0.7 else 0.0)  # wet on three days in ten
    return out


def local_runoff(station, params, days):
    storage, flow = 50.0, []
    for rain in rainfall(station, days):
        storage += params["c"] * rain
        release = storage / params["k"]
        storage -= release
        flow.append(release)
    lag = int(round(params["lag"]))
    return [flow[0]] * lag + flow[:days - lag] if lag else flow


def main():
    request = json.loads(open(sys.argv[1]).read())
    period = request["simulation_period"]
    start = dt.date(period["start_year"], 1, 1)
    days = (dt.date(period["end_year"], 12, 31) - start).days + 1
    stations = [request["station"], *request["upstream_stations"]]
    total = [0.0] * days
    for station in stations:  # a station's discharge is its own runoff plus that of every station above it
        for index, value in enumerate(local_runoff(station, request["parameters"][station], days)):
            total[index] += value
    with open(sys.argv[2], "w") as stream:
        stream.write("date,discharge\n")
        for index, value in enumerate(total):
            stream.write(f"{(start + dt.timedelta(days=index)).isoformat()},{value:.5f}\n")


if __name__ == "__main__":
    main()
