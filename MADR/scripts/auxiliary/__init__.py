"""Auxiliary information for the agents: ten optional components, all off by default.

The manuscript version of MADR gave the agents code-generated material next to the
measurements. The core loop sends measurements only. This package holds that
material unchanged (A-F) and switches it on one component at a time:

  A  stagnation              per-station trend, rounds without improvement and
                             stagnation mark; one sentence in each role's system prompt
  F  exploration_directions  the initial exploration as a "higher" or "lower" label per
                             parameter: the side on which the ten samples with the highest
                             NSE lie against the ten with the lowest
  B  rule_text               which metric crossed a threshold (statements of the rule
                             table), for the Leader per station and for each Worker
  C  rule_hints              up to three parameter/direction/magnitude hints per station
  D  cross_station           cross-station hypotheses and the global trend label
  E  global_score            J_total in place of the mean station NSE

H, I, M and R are not part of the manuscript version. They state counts, measured values
and one general search rule, name no parameter of a hydrological model and work for
every model file:

  H  coverage_directions     per station and parameter that may change, for a decrease and
                             an increase apart: rounds tried, rounds accepted and the NSE
                             gain of the accepted single-parameter moves, with the lowest
                             and highest value evaluated; for the Leader and each Worker
  I  step_rule               one sentence for the Leader and one for each Worker: after an
                             accepted change, the same direction again with a larger step
  M  stagnation_count        A without the labels the code derives: for the Leader each
                             station's rounds without improvement, and the sentence of A
                             worded on that count. An alternative to A
  R  exploration_samples     the initial exploration as the ten samples with the highest NSE
                             at each station and the values they used. Measured values only.
                             An alternative to F

Team configuration:

    "auxiliary_information": {"components": ["stagnation", "exploration_directions"],
                              "objective_weights": {"mean_nse": 0.9, "consistency": 0.1}}

Letters are accepted as well ("components": "AF"). With A-F on, the requests equal
those of the manuscript version (see docs/auxiliary_information.md).

Two rules keep a partial selection clean:

- A cross-station hypothesis is shown only if the component it is derived from is on
  as well: the stagnation cluster and the global trend label need A, a parameter
  cluster needs C, a cascade or routing-mismatch hypothesis needs B and loses its
  parameter recommendation without C.
- Everything is computed in every run and archived with the round
  (`station_reports[].auxiliary`, `coordination_result`, `J_total`), the coverage
  record included. A switch decides
  only whether the agents see it, so a run without rule hints still records which
  hints the rule table would have given.

The rule table, the cross-station rules and the direction labels are written for the
VIC + routing parameters. B, C, D and F are refused for any other model file; A, E, H,
I, M and R work for every model.

The initial exploration is an optional stage, and F and R are the two forms in which it
reaches the agents; there is no third. A run with the exploration has exactly one of
them on, and a run without it has neither (check_exploration()).
"""
from __future__ import annotations

NAMES = ("stagnation", "exploration_directions", "rule_text", "rule_hints", "cross_station", "global_score",
         "coverage_directions", "step_rule", "stagnation_count", "exploration_samples")
LETTERS = {"A": "stagnation", "F": "exploration_directions", "B": "rule_text", "C": "rule_hints",
           "D": "cross_station", "E": "global_score", "H": "coverage_directions", "I": "step_rule",
           "M": "stagnation_count", "R": "exploration_samples"}
# Components of which only one may be on.
ALTERNATIVES = (("stagnation", "stagnation_count"), ("exploration_directions", "exploration_samples"))
# The two forms in which the initial exploration reaches the agents.
EXPLORATION_FORMS = ("exploration_directions", "exploration_samples")
# The components of the manuscript version; together they reproduce its requests.
MANUSCRIPT = NAMES[:6]
_LETTER_OF = {name: letter for letter, name in LETTERS.items()}
VIC_ONLY = ("rule_text", "rule_hints", "cross_station", "exploration_directions")
DEFAULT_WEIGHTS = {"mean_nse": 0.90, "consistency": 0.10}
PROTOCOL = "auxiliary_information_v1"

_active: frozenset = frozenset()
_weights: dict = dict(DEFAULT_WEIGHTS)


def parse(config) -> tuple:
    """(components, objective weights) of a team configuration, validated."""
    block = (config or {}).get("auxiliary_information")
    if block is None:
        return frozenset(), dict(DEFAULT_WEIGHTS)
    if not isinstance(block, dict) or set(block) - {"components", "objective_weights"}:
        raise ValueError('auxiliary_information must be {"components": [...], "objective_weights": {...}}')
    listed = block.get("components", [])
    if isinstance(listed, str):
        text = listed.replace("+", "").replace(",", "").replace(" ", "")
        if listed in NAMES:
            listed = [listed]
        elif all(letter in LETTERS for letter in text.upper()):
            listed = [LETTERS[letter] for letter in text.upper()]
        else:
            raise ValueError("Unknown auxiliary_information components: " + listed)
    if not isinstance(listed, (list, tuple)):
        raise ValueError("auxiliary_information.components must be a list of names or a string of letters")
    names = [LETTERS.get(item, item) if isinstance(item, str) else item for item in listed]
    unknown = [item for item in names if item not in NAMES]
    if unknown or len(set(names)) != len(names):
        raise ValueError("auxiliary_information.components may list each of " + ", ".join(NAMES)
                         + " (or the letters A-F, H, I, M, R) once; got " + repr(listed))
    for pair in ALTERNATIVES:
        if set(pair) <= set(names):
            raise ValueError("auxiliary_information: " + " and ".join(pair) + " are alternatives; choose one")
    weights = dict(DEFAULT_WEIGHTS)
    given = block.get("objective_weights")
    if given is not None:
        if (not isinstance(given, dict) or set(given) != set(DEFAULT_WEIGHTS)
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in given.values())):
            raise ValueError('auxiliary_information.objective_weights must give "mean_nse" and "consistency"')
        weights = {key: float(given[key]) for key in DEFAULT_WEIGHTS}
    return frozenset(names), weights


def activate(config) -> frozenset:
    """Select the components of this process from its team configuration."""
    global _active, _weights
    components, weights = parse(config)
    if components & set(VIC_ONLY):
        from .. import model_spec
        spec = model_spec.of(config) if isinstance(config, dict) else model_spec.active()
        if spec.name != "vic_routing":
            raise ValueError("auxiliary_information components " + ", ".join(sorted(components & set(VIC_ONLY)))
                             + " use the VIC + routing rule table and are not available for " + spec.name)
    if "rule_text" in components:
        evidence = (config or {}).get("current_evidence_protocol", {})
        if isinstance(evidence, dict) and evidence.get("enabled") is False:
            raise ValueError("auxiliary_information rule_text needs current_evidence_protocol.enabled")
    _active, _weights = components, weights
    return components


def check_exploration(config, dry_run=False):
    """The form in which this run's exploration reaches the agents; None without exploration.

    Refused: an exploration that no agent would see, and a form without an exploration.
    A dry run calls no LLM, so the run that only makes the samples for later reuse needs
    no form.
    """
    components, _ = parse(config)
    forms = [name for name in EXPLORATION_FORMS if name in components]
    enabled = bool(((config or {}).get("initial_exploration") or {}).get("enabled"))
    if forms and not enabled:
        raise ValueError(f"auxiliary_information: {forms[0]} shows the initial exploration, which is off "
                         "(initial_exploration.enabled). Switch the exploration on or leave the component out")
    if enabled and not forms and not dry_run:
        raise ValueError("initial_exploration is enabled, but the agents would receive nothing from it. Add "
                         "exploration_samples (R; every model) or exploration_directions (F; VIC + routing) to "
                         "auxiliary_information.components, or set initial_exploration.enabled to false. "
                         "A --dry-run that only makes the samples for reuse needs neither")
    return forms[0] if forms else None


def drop_exploration_forms(config) -> list:
    """Take F and R out of a configuration whose exploration is being switched off.

    Returns the names removed. For the arms that leave the exploration out of a reference
    run: without the samples there is nothing for either form to show.
    """
    block = (config or {}).get("auxiliary_information")
    if not block:
        return []
    components, _ = parse(config)
    removed = [name for name in EXPLORATION_FORMS if name in components]
    if removed:
        block["components"] = [name for name in NAMES if name in components and name not in removed]
    return removed


def reset() -> None:
    """All components off; for tests that build several configurations in one process."""
    global _active, _weights
    _active, _weights = frozenset(), dict(DEFAULT_WEIGHTS)


def on(name: str) -> bool:
    if name not in NAMES:
        raise KeyError(name)
    return name in _active


def active() -> tuple:
    """Active component names in the fixed order of NAMES."""
    return tuple(name for name in NAMES if name in _active)


def letters() -> str:
    """Active components as letters in alphabetical order; "none" when all are off."""
    return "".join(sorted(_LETTER_OF[name] for name in _active)) or "none"


def weights() -> dict:
    return dict(_weights)


def identity() -> dict:
    """What a run records about its auxiliary information."""
    return {"protocol": PROTOCOL, "components": list(active()), "letters": letters(),
            "objective_weights": weights() if on("global_score") else None,
            "computed_and_archived_in_every_run": True}
