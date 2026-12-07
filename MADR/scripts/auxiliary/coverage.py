"""Component coverage_directions: how far each parameter of a station has been searched.

Counts taken from the trial records the calibration rounds already keep
(`experiment_feedback`: the center a round started from, the candidates it
evaluated, whether the selected one became the new center, and its NSE change
against that center on the same upstream background). Nothing is interpreted and
no parameter or direction is suggested; the record is the same for every
hydrological model. The initial exploration samples are not calibration rounds and
are not counted.

Per parameter:
  rounds_tried                rounds in which at least one evaluated candidate
                              changed it from the round's center
  rounds_accepted             rounds in which the accepted center changed in it
  NSE_gain_of_accepted_moves  summed NSE change of those accepted moves; a move
                              that changed several parameters counts in each
  lowest/highest_value_evaluated  over the centers and all evaluated candidates

The agents see the record with the two directions apart. Per parameter and
direction (decrease, increase):
  rounds_tried     rounds in which at least one evaluated candidate moved it that way
  rounds_accepted  rounds in which the accepted center moved that way
  NSE_gain_alone   summed NSE change of the accepted moves that changed this parameter
                   only; the gain of a move that changed several parameters is not divided
"""
from __future__ import annotations

import math

DIRECTIONS = ("decrease", "increase")
DIRECTION_COLUMNS = ("rounds_tried", "rounds_accepted", "NSE_gain_alone")


def _number(value):
    return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) else None)


def _candidates(feedback):
    """Parameter values of every candidate a round evaluated (active parameters at least)."""
    rows = feedback.get("mc_candidates") or []
    if len(rows) > 1 and all(isinstance(row.get("effective_active_params"), dict) for row in rows):
        return [row["effective_active_params"] for row in rows]
    selected = feedback.get("effective_params")
    return [selected] if isinstance(selected, dict) else []


def station_record(feedbacks) -> dict:
    """Coverage of one station from its trial records, oldest first.

    Returns {"through_round_id": int or None, "parameters": {name: {column: value}}}
    for every parameter the records carry; each parameter also has the counts of
    DIRECTION_COLUMNS under "decrease" and "increase". A round without a center to
    compare with (the evaluation of the starting values) adds its values to the
    evaluated range only.
    """
    by_round = {}
    for feedback in feedbacks or []:
        if isinstance(feedback, dict) and isinstance(feedback.get("round_id"), int):
            by_round[feedback["round_id"]] = feedback          # a repeated round keeps its last record
    table = {}

    def row(name):
        return table.setdefault(name, {
            "rounds_tried": 0, "rounds_accepted": 0, "NSE_gain_of_accepted_moves": 0.0,
            "lowest_value_evaluated": None, "highest_value_evaluated": None,
            **{way: {"rounds_tried": 0, "rounds_accepted": 0, "NSE_gain_alone": 0.0} for way in DIRECTIONS}})

    def moved(values):
        """Parameters of one parameter set that differ from the round's center, with their direction."""
        return {name: "decrease" if value < center[name] else "increase" for name, value in values.items()
                if name in center and _number(value) is not None and value != center[name]}

    def seen(name, value):
        value = _number(value)
        if value is None:
            return
        entry = row(name)
        low, high = entry["lowest_value_evaluated"], entry["highest_value_evaluated"]
        entry["lowest_value_evaluated"] = value if low is None else min(low, value)
        entry["highest_value_evaluated"] = value if high is None else max(high, value)

    for round_id in sorted(by_round):
        feedback = by_round[round_id]
        center = (feedback.get("comparison_anchor") or {}).get("params")
        candidates = _candidates(feedback)
        for values in ([center] if isinstance(center, dict) else []) + candidates:
            for name, value in values.items():
                seen(name, value)
        if not isinstance(center, dict):
            continue
        tried = {pair for values in candidates for pair in moved(values).items()}
        for name in {name for name, _ in tried}:
            row(name)["rounds_tried"] += 1
        for name, way in tried:
            row(name)[way]["rounds_tried"] += 1
        selected = feedback.get("effective_params")
        if (feedback.get("acceptance") or {}).get("accepted_as_center") is True and isinstance(selected, dict):
            gain = _number((feedback.get("metric_change_from_anchor") or {}).get("NSE"))
            accepted = moved(selected)
            for name, way in accepted.items():
                entry = row(name)
                entry["rounds_accepted"] += 1
                entry[way]["rounds_accepted"] += 1
                if gain is not None:
                    entry["NSE_gain_of_accepted_moves"] += gain
                    if len(accepted) == 1:
                        entry[way]["NSE_gain_alone"] += gain
    for entry in table.values():
        entry["NSE_gain_of_accepted_moves"] = round(entry["NSE_gain_of_accepted_moves"], 4)
        for way in DIRECTIONS:
            entry[way]["NSE_gain_alone"] = round(entry[way]["NSE_gain_alone"], 4)
    return {"through_round_id": max(by_round) if by_round else None, "parameters": table}


def shown_by_direction(record, keys) -> dict:
    """What an agent sees: the record of the listed parameters with the two directions apart.

    {"parameters": {name: {"decrease": [values in the order of DIRECTION_COLUMNS],
                           "increase": [...], "range": [lowest, highest value evaluated]}},
     "not_yet_tried": [names without a trial in either direction]}.
    """
    table = (record or {}).get("parameters") or {}
    rows, untried = {}, []
    for name in keys:
        entry = table.get(name) or {}
        rows[name] = {**{way: [(entry.get(way) or {}).get(column, 0.0 if column == "NSE_gain_alone" else 0)
                               for column in DIRECTION_COLUMNS] for way in DIRECTIONS},
                      "range": [entry.get("lowest_value_evaluated"), entry.get("highest_value_evaluated")]}
        if not entry.get("rounds_tried"):
            untried.append(name)
    return {"parameters": rows, "not_yet_tried": untried}
