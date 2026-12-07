"""What the calibration loop needs to know about a hydrological model.

One run calibrates one model. Everything that depends on the model is written in
one file, prompts/models/<name>.md:

- model_spec: the parameters (precision, range, starting value), the phases and
  what each phase may change, the Worker's reply groups, and how the model is run;
- refined_worker_system and refined_leader_system: the expert knowledge.

The graph, the agents and the audits read the active specification; none of them
names a parameter. A specification holds no symptom-to-parameter rule.

A team configuration selects the model with "model_combination": "<name>" or with
"model_file": "<path>", so a new model needs no change in this package unless it
also needs a new way of being run (see "executor" below and docs/models.md).
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple

DEFAULT = "vic_routing"
MODEL_DIR = Path(__file__).resolve().parents[1] / "prompts" / "models"
# How a model is run. "command" starts an external program per evaluation and needs no
# code here; the others are the built-in adapters in scripts/models/ and vic_executor.py.
EXECUTORS = ("vic_routing", "wflow", "swat", "vic_cama_flood", "command")
_SPEC_KEYS = {"title", "executor", "parameters", "phases", "routing_phase", "strict_order", "fixed_bounds",
              "runtime_note"}
_PARAMETER_KEYS = {"kind", "group", "decimals", "range", "default"}
# Optional per parameter. "scale": "log" samples the parameter on a logarithmic axis in the
# initial exploration (equal ratios are equal steps); the default is "linear".
_PARAMETER_OPTIONS = {"scale"}


@dataclass(frozen=True)
class ModelSpec:
    name: str
    title: str
    executor: str
    # Parameters of the runoff-generating part and of the separate routing part (may be empty).
    land_keys: Tuple[str, ...]
    routing_keys: Tuple[str, ...]
    decimals: Dict[str, int]
    # Ordered phase name -> parameters a Worker may change in that phase.
    phases: Dict[str, Tuple[str, ...]]
    # Worker reply group -> parameters it may carry.
    output_groups: Dict[str, Tuple[str, ...]]
    # Executable bounds every configuration must use exactly; None lets the configuration decide.
    frozen_bounds: Optional[Dict[str, Tuple[float, float]]] = None
    # (lower, upper, gap): `lower < upper` must hold after quantization; gap is used to restore it.
    strict_order: Tuple[Tuple[str, str, float], ...] = ()
    # Phase that changes only routing parameters on fixed land-surface output, when one exists.
    routing_phase: Optional[str] = None
    # Ranges and starting point of the model file; a configuration that omits its own inherits them.
    example_bounds: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    example_center: Dict[str, float] = field(default_factory=dict)
    # One sentence about the parameters that every request repeats next to the bounds.
    runtime_note: str = ""
    source: Optional[Path] = None
    # Parameters explored on a logarithmic axis ("scale": "log" in the model file).
    log_keys: Tuple[str, ...] = ()

    @property
    def keys(self) -> Tuple[str, ...]:
        return self.land_keys + self.routing_keys

    @property
    def phase_names(self) -> Tuple[str, ...]:
        return tuple(self.phases)

    @property
    def first_phase(self) -> str:
        return next(iter(self.phases))

    @property
    def vic_lohmann(self) -> bool:
        """Run by the VIC + Lohmann implementation, with its files, caches and record formats."""
        return self.executor == "vic_routing"

    @property
    def hold_note(self) -> str:
        groups = list(self.output_groups)
        if len(groups) == 1:
            return f"An empty or omitted {groups[0]} object means hold."
        return "Empty/omitted " + " and ".join(groups) + " mean hold."

    def active_keys(self, phase) -> Tuple[str, ...]:
        name = str(getattr(phase, "value", phase)).upper()
        return self.phases.get(name, ())

    def locked_keys(self, phase) -> Tuple[str, ...]:
        active = set(self.active_keys(phase))
        return tuple(k for k in self.keys if k not in active)


def _fail(path, message):
    raise ValueError(f"{path}: model_spec {message}")


def load(path) -> ModelSpec:
    """Read and check one model file."""
    from .prompt_source import MODEL_SECTIONS, parse_bundle
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Model file not found: {path}")
    sections = parse_bundle(path.read_text(encoding="utf-8"))
    missing = [name for name in ("model_spec", *MODEL_SECTIONS) if name not in sections]
    if missing:
        raise ValueError(f"{path}: missing section(s) " + ", ".join(missing))
    try:
        raw = json.loads(sections["model_spec"])
    except json.JSONDecodeError as error:
        _fail(path, f"is not valid JSON ({error})")
    if not isinstance(raw, dict) or set(raw) - _SPEC_KEYS or not {"executor", "parameters", "phases"} <= set(raw):
        _fail(path, "needs executor, parameters and phases; allowed keys: " + ", ".join(sorted(_SPEC_KEYS)))
    if raw["executor"] not in EXECUTORS:
        _fail(path, "executor must be one of " + ", ".join(EXECUTORS))
    parameters = raw["parameters"]
    if not isinstance(parameters, dict) or not parameters:
        _fail(path, "parameters must list at least one parameter")
    land, routing, decimals, bounds, center, groups, log_keys = [], [], {}, {}, {}, {}, []
    for key, row in parameters.items():
        if not isinstance(row, dict) or not _PARAMETER_KEYS <= set(row) <= _PARAMETER_KEYS | _PARAMETER_OPTIONS:
            _fail(path, f"parameter {key} needs " + ", ".join(sorted(_PARAMETER_KEYS))
                  + "; optional: " + ", ".join(sorted(_PARAMETER_OPTIONS)))
        if row.get("scale", "linear") not in ("linear", "log"):
            _fail(path, f"parameter {key}: scale must be linear or log")
        if row["kind"] not in ("land", "routing"):
            _fail(path, f"parameter {key}: kind must be land or routing")
        if type(row["decimals"]) is not int or not 0 <= row["decimals"] <= 8:
            _fail(path, f"parameter {key}: decimals must be an integer from 0 to 8")
        if not isinstance(row["group"], str) or not row["group"].isidentifier() or row["group"] == "reasoning":
            _fail(path, f"parameter {key}: group must be a name")
        numbers = [*row["range"], row["default"]] if isinstance(row["range"], list) else []
        if len(numbers) != 3 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in numbers):
            _fail(path, f"parameter {key}: range must be [low, high] and default a number")
        low, high, start = numbers  # kept as written: 1 stays an integer, 1.0 a float
        if not low < high or not low <= start <= high:
            _fail(path, f"parameter {key}: needs low < high and a default inside the range")
        if round(start, row["decimals"]) != start:
            _fail(path, f"parameter {key}: default has more decimals than the stated precision")
        if row.get("scale") == "log":
            if not low > 0:
                _fail(path, f"parameter {key}: a log scale needs a range above zero")
            log_keys.append(key)
        (land if row["kind"] == "land" else routing).append(key)
        decimals[key], bounds[key], center[key] = row["decimals"], (low, high), start
        groups.setdefault(row["group"], []).append(key)
    keys = tuple(land + routing)
    if not land:
        _fail(path, "needs at least one parameter of kind land")
    if not isinstance(raw["phases"], dict) or not raw["phases"]:
        _fail(path, "phases must name at least one phase")
    phases = {}
    for name, members in raw["phases"].items():
        if not isinstance(name, str) or name != name.upper() or not name.replace("_", "").isalnum():
            _fail(path, f"phase name {name!r} must be upper-case letters, digits and underscores")
        members = {"all": keys, "land": tuple(land), "routing": tuple(routing)}.get(members, members) \
            if isinstance(members, str) else members
        if not isinstance(members, (list, tuple)) or not members or set(members) - set(keys):
            _fail(path, f"phase {name}: use all, land, routing or a list of this model's parameters")
        phases[name] = tuple(k for k in keys if k in members)
    routing_phase = raw.get("routing_phase")
    if routing_phase is not None and (routing_phase not in phases or set(phases[routing_phase]) != set(routing)):
        _fail(path, "routing_phase must be a phase that changes exactly the routing parameters")
    order = []
    for row in raw.get("strict_order", []):
        if (not isinstance(row, list) or len(row) != 3 or row[0] not in keys or row[1] not in keys
                or not isinstance(row[2], (int, float)) or row[2] <= 0):
            _fail(path, "strict_order entries are [lower parameter, upper parameter, gap]")
        order.append((row[0], row[1], float(row[2])))
    for low_key, high_key, _ in order:
        if not center[low_key] < center[high_key]:
            _fail(path, f"defaults violate {low_key} < {high_key}")
    note = raw.get("runtime_note", "")
    if not isinstance(note, str) or "{" in note or "}" in note:
        _fail(path, "runtime_note must be plain text without braces")
    spec = ModelSpec(
        name=path.stem, title=str(raw.get("title") or path.stem), executor=raw["executor"],
        land_keys=tuple(land), routing_keys=tuple(routing), decimals=decimals, phases=phases,
        output_groups={g: tuple(v) for g, v in groups.items()},
        frozen_bounds=dict(bounds) if raw.get("fixed_bounds") else None, strict_order=tuple(order),
        routing_phase=routing_phase, example_bounds=bounds, example_center=center, runtime_note=note, source=path,
        log_keys=tuple(log_keys))
    if spec.vic_lohmann and path != (MODEL_DIR / (DEFAULT + ".md")).resolve():
        # The VIC + Lohmann implementation writes exactly these parameters; only the knowledge may differ.
        reference = get(DEFAULT)
        same = all(getattr(spec, name) == getattr(reference, name) for name in (
            "land_keys", "routing_keys", "decimals", "phases", "output_groups", "strict_order", "routing_phase"))
        if not same or spec.frozen_bounds != reference.frozen_bounds:
            _fail(path, "with executor vic_routing must keep the parameters, phases and bounds of vic_routing.md")
    return spec


class _Specs(dict):
    """Model files of the package, read on first use."""
    _loaded = False

    def _ensure(self):
        if not self._loaded:
            self._loaded = True
            for path in sorted(MODEL_DIR.glob("*.md")):
                if path.stem not in self:
                    self[path.stem] = load(path)

    def __getitem__(self, key):
        if not dict.__contains__(self, key):
            path = MODEL_DIR / (str(key) + ".md")
            if path.is_file():
                dict.__setitem__(self, key, load(path))
        return dict.__getitem__(self, key)

    def items(self):
        self._ensure()
        return dict.items(self)

    def __iter__(self):
        self._ensure()
        return dict.__iter__(self)


SPECS: Dict[str, ModelSpec] = _Specs()
_active: Optional[ModelSpec] = None
_bounds: Optional[Dict[str, Tuple[float, float]]] = None
_activated = None


def get(name: Optional[str]) -> ModelSpec:
    name = name or DEFAULT
    try:
        return SPECS[name]
    except KeyError:
        known = ", ".join(sorted(p.stem for p in MODEL_DIR.glob("*.md")))
        raise ValueError(f"Unknown model_combination {name!r}; model files: {known}") from None


def of(config) -> ModelSpec:
    """Specification a configuration selects: model_file (a path) or model_combination (default vic_routing)."""
    if isinstance(config, dict) and config.get("model_file"):
        return load(config["model_file"])
    return get(config.get("model_combination") if isinstance(config, dict) else None)


def activate(config) -> ModelSpec:
    """Select the model of this process from its team configuration.

    A configuration that omits param_ranges, initial_param_center or initial_radius
    inherits the model file's ranges and starting values; the dictionary is completed
    in place so that every later reader and the saved configuration show them.

    One process runs one model. Activating a second, different model is refused,
    because agents and executors built earlier would keep the first one's names.
    """
    global _active, _bounds, _activated
    spec = of(config)
    if isinstance(config, dict):
        config.setdefault("param_ranges", {k: [low, high] for k, (low, high) in spec.example_bounds.items()})
        config.setdefault("initial_param_center", dict(spec.example_center))
        config.setdefault("initial_radius", {k: round((high - low) * 0.1, 8)
                                             for k, (low, high) in spec.example_bounds.items()})
    ranges = config.get("param_ranges") if isinstance(config, dict) else None
    bounds = None
    if spec.frozen_bounds is None:
        if not isinstance(ranges, dict) or set(ranges) != set(spec.keys):
            raise ValueError("param_ranges must list exactly the parameters of " + spec.name + ": "
                             + ", ".join(spec.keys))
        bounds = {}
        for key in spec.keys:
            lo, hi = (float(v) for v in ranges[key])
            if not lo < hi:
                raise ValueError("Empty parameter range: " + key)
            if key in spec.log_keys and not lo > 0:
                raise ValueError("A log-scale parameter needs a range above zero: " + key)
            bounds[key] = (lo, hi)
    identity = (str(spec.source), spec.name, bounds)
    if _activated is not None and _activated != identity:
        raise RuntimeError("One process calibrates one model configuration; start a new process for another")
    _active, _bounds, _activated = spec, bounds, identity
    return spec


def reset() -> None:
    """Back to the default model; for tests that build several configurations in one process."""
    global _active, _bounds, _activated
    _active, _bounds, _activated = None, None, None


def active() -> ModelSpec:
    return _active if _active is not None else get(DEFAULT)


def effective_bounds() -> Dict[str, Tuple[float, float]]:
    """Executable bounds of the active run: the fixed table, or the activated configuration's ranges."""
    spec = active()
    if spec.frozen_bounds is not None:
        return copy.deepcopy(spec.frozen_bounds)
    if _bounds is None:
        raise RuntimeError(spec.name + " takes its bounds from the configuration; call activate(config) first")
    return dict(_bounds)
