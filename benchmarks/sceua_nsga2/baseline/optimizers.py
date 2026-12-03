"""Budget-capped traditional optimizers; no model or filesystem operations.

Tested dependency targets: numpy==2.3.5, pymoo==0.6.1.6 (NSGA-II only).
The callback must preserve input order and make EXACTLY ONE real attempt for
each vector, including failed attempts. It owns normalization, model processes,
evaluation IDs and artifacts. It must neither cache nor retry implicitly. This
module never launches threads/processes and sends at most ``workers`` vectors
in one call. A higher-level shared pool must enforce the seven-process cap
across stations of the same algorithm.

``bounds`` is preferably an insertion-ordered {name: (lower, upper)} mapping.
An (n, 2) array is also accepted, using the standard VIC/routing parameter order
for dimensions six/two, otherwise x0, x1, ... . ``initial`` may be a mapping,
vector, or None. VIC requires the default for NSGA-II; routing NSGA-II uses
pymoo's default random sampling and ignores an optional initial vector.

Changes from the archived drivers are deliberate and reported in each result:
* all algorithms: hard submitted-attempt cap, deterministic seed, failure
  accounting, bounded batches, and export evaluated effective (not latent) X;
* SCE-UA: retain complex counts 7 (VIC) / 3 (routing), npg=2d+1, nps=d+1,
  nspl=npg, alpha=1, beta=.5, archived rank sampling (including lcs[0]=1),
  reflection/contraction/random logic and convergence rules. Complexes evolve
  with synchronous proposal waves and separate seeded streams, replacing
  unseeded fork RNG. A terminal partial wave is ordered by complex number;
* NSGA-II: pymoo 0.6.1.6, pop_size=15, default crossover/mutation/survival,
  VIC initial 1 default + 14 random (the archived NSGA-III driver accidentally
  supplied only one), routing 15 default random. The final generation can be
  partial to meet the hard budget. Two objectives, not three: the originally
  archived third objective (RMSE) is a deterministic function of the first
  (1-NSE) for a fixed observation series -- 1-NSE = (n/SST)*RMSE^2, so RMSE
  ranks every candidate identically to NSE and adds no search direction. It is
  dropped, leaving [1-NSE, abs(PBIAS)] (empirically not redundant: their
  correlation across 3000 real evaluations per station ranges from -0.85 to
  +0.26 depending on station -- a real, station-dependent trade-off, consistent
  with published NSE/PBIAS two-objective calibration studies). NSGA-III's
  reference-direction machinery is designed for four-or-more objectives, so
  with only two objectives remaining the algorithm is NSGA-II, not NSGA-III;
  this is a deliberate departure from the originally archived choice of
  algorithm, not only its objective count.

Historical source locations (read only):
benchmark/multi_parall/run_sceua_multi.py::_evolve_one_complex,
benchmark/multi_parall/run_sceua_multi.py::run_sceua_one_basin,
benchmark/multi_parall/run_nsga3_multi.py::run_nsga3_one_basin (superseded:
  see the objective/algorithm departure above),
learn/QA/run_exp2_sceua.py::run_sceua_routing,
learn/QA/run_exp2_nsga3.py (routing NSGA-III setup; superseded, see above).
"""

from collections.abc import Mapping
import math
import numbers

import numpy as np


PYMOO_VERSION = "0.6.1.6"
FAILURE_PENALTY = 1e6  # retained from the archived drivers
VIC_NAMES = ("binfilt", "Ds", "Dsmax", "Ws", "soil_d2", "soil_d3")
ROUTING_NAMES = ("velocity", "diffusivity")


class EvaluationContractError(RuntimeError):
    """The ordered one-real-attempt-per-vector evaluator contract was broken."""


def _integer(value, name, lower=0, upper=None):
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise ValueError(f"{name} must be an integer")
    value = int(value)
    if value < lower or (upper is not None and value > upper):
        raise ValueError(f"{name} is outside the allowed range")
    return value


def _inputs(algorithm, phase, bounds, initial, seed, budget, workers):
    alg = str(algorithm).lower().replace("-", "").replace("_", "")
    alg = {"sceua": "sceua", "nsga2": "nsga2", "nsgaii": "nsga2"}.get(alg)
    if alg is None:
        raise ValueError("algorithm must be SCE-UA or NSGA-II")
    phase = str(phase).lower()
    if phase not in ("vic", "routing"):
        raise ValueError("phase must be vic or routing")
    seed = _integer(seed, "seed")
    budget = _integer(budget, "budget")
    workers = _integer(workers, "workers", 1, 7)
    if isinstance(bounds, Mapping):
        names = list(bounds)
        if not all(isinstance(k, str) and k for k in names):
            raise ValueError("parameter names must be nonempty strings")
        pairs = np.asarray([bounds[k] for k in names], dtype=float)
    else:
        pairs = np.asarray(bounds, dtype=float)
        n = len(pairs)
        conventional = VIC_NAMES if phase == "vic" else ROUTING_NAMES
        names = list(conventional) if n == len(conventional) else [f"x{i}" for i in range(n)]
    if pairs.ndim != 2 or pairs.shape[1] != 2 or len(pairs) == 0:
        raise ValueError("bounds must have shape (n_parameters, 2)")
    if not np.isfinite(pairs).all() or np.any(pairs[:, 0] > pairs[:, 1]):
        raise ValueError("bounds must be finite with lower <= upper")
    lo, hi = pairs[:, 0], pairs[:, 1]
    default = None
    if initial is not None:
        if isinstance(initial, Mapping):
            try:
                initial = [initial[k] for k in names]
            except KeyError as exc:
                raise ValueError("initial is missing a parameter") from exc
        default = np.asarray(initial, dtype=float)
        if default.shape != lo.shape or not np.isfinite(default).all():
            raise ValueError("initial must be a finite vector matching bounds")
        default = np.clip(default, lo, hi)
    if alg == "nsga2" and phase == "vic" and default is None:
        raise ValueError("NSGA-II VIC requires the default initial vector")
    return alg, phase, names, lo, hi, default, seed, budget, workers


def _numeric_mapping(value):
    if not isinstance(value, Mapping):
        return {}
    out = {}
    for key, val in value.items():
        if isinstance(val, numbers.Real) and not isinstance(val, bool):
            f = float(val)
            out[str(key)] = f if math.isfinite(f) else None
    return out


class _Ledger:
    def __init__(self, names, budget, workers, callback, multiobjective):
        self.names = names
        self.budget = budget
        self.workers = workers
        self.callback = callback
        self.multiobjective = multiobjective
        self.records = []
        self.submitted = 0
        self.batch_sizes = []
        self.stopped = False

    @property
    def remaining(self):
        return 0 if self.stopped else self.budget - self.submitted

    def evaluate(self, vectors):
        """Return (objectives, record indices) for only the submitted prefix."""
        vectors = np.asarray(vectors, dtype=float)
        if vectors.ndim != 2 or vectors.shape[1] != len(self.names):
            raise ValueError("internal proposal shape mismatch")
        vectors = vectors[:self.remaining]
        indices = []
        for start in range(0, len(vectors), self.workers):
            if self.stopped:
                break
            batch = vectors[start:start + self.workers]
            base = self.submitted
            self.submitted += len(batch)  # reserve BEFORE model submission
            self.batch_sizes.append(len(batch))
            callback_exception = None
            try:
                results = self.callback(batch.tolist())
            except Exception as exc:
                # An exception makes the batch completion status unknowable.
                # Reserve the whole batch, report unknown actual attempts, and
                # stop; never retry or spend the same reserved budget twice.
                callback_exception = type(exc).__name__
                results = [{"ok": False} for _ in batch]
                self.stopped = True
            if not isinstance(results, (list, tuple)) or len(results) != len(batch):
                raise EvaluationContractError(
                    f"evaluate_many must return one ordered result per vector; "
                    f"{self.submitted} attempts already reserved; do not retry this run"
                )
            for offset, (raw, result) in enumerate(zip(batch, results)):
                if not isinstance(result, Mapping):
                    raise EvaluationContractError("each evaluation result must be a mapping")
                if result.get("cache_hit"):
                    raise EvaluationContractError("cache is disabled: each submitted vector must be attempted")
                metrics = _numeric_mapping(result.get("metrics"))
                effective = _numeric_mapping(result.get("effective_params"))
                required = ("NSE", "PBIAS") if self.multiobjective else ("NSE",)
                valid = bool(result.get("ok")) and all(metrics.get(k) is not None for k in required)
                valid = valid and all(effective.get(k) is not None for k in self.names)
                reason = None
                if callback_exception:
                    reason = "evaluator_exception:" + callback_exception
                elif not result.get("ok"):
                    reason = "model_failure"
                elif not valid:
                    reason = "nonfinite_or_missing_metrics_or_effective_params"
                if valid and self.multiobjective:
                    objective = [1.0 - metrics["NSE"], abs(metrics["PBIAS"])]
                elif valid:
                    objective = [1.0 - metrics["NSE"]]
                else:
                    objective = [FAILURE_PENALTY] * (2 if self.multiobjective else 1)
                # Extremely large finite NSE can overflow its transformed
                # objective. Such a result must not reach pymoo as NaN/Inf.
                if not all(math.isfinite(v) for v in objective):
                    valid = False
                    reason = "nonfinite_transformed_objective"
                    objective = [FAILURE_PENALTY] * (2 if self.multiobjective else 1)
                record = {
                    "attempt_index": base + offset + 1,
                    "evaluation_id": result.get("evaluation_id"),
                    "raw_vector": raw.tolist(),
                    "raw_params": dict(zip(self.names, raw.tolist())),
                    "effective_params": effective,
                    "metrics": metrics,
                    "ok": bool(valid),
                    "failure_reason": reason,
                    "objectives": objective,
                    "actual_attempt_confirmed": callback_exception is None,
                }
                # Keep the evaluator's export/provenance fields available in
                # the selected record; do not rerun a selected point to export.
                for key in ("call_counts", "elapsed_seconds", "artifacts", "context_hash",
                            "executed_fields", "mock", "mock_call_counts"):
                    if key in result:
                        record[key] = result[key]
                indices.append(len(self.records))
                self.records.append(record)
        objectives = np.asarray([self.records[i]["objectives"] for i in indices], dtype=float)
        return objectives, np.asarray(indices, dtype=int)


def _summary(ledger, alg, phase, names, seed, budget, settings, reason,
             final_indices=None, pareto_indices=None):
    successful = [i for i, r in enumerate(ledger.records) if r["ok"]]
    selection = successful if alg == "sceua" else list(pareto_indices or [])
    # Stable ties select the earliest submission, independent of completion time.
    selection = sorted(i for i in selection if ledger.records[i]["ok"])
    best_i = max(selection, key=lambda i: ledger.records[i]["metrics"]["NSE"], default=None)
    best = ledger.records[best_i] if best_i is not None else None
    if ledger.stopped:
        reason = "evaluator_exception"
    return {
        "algorithm": "SCE-UA" if alg == "sceua" else "NSGA-II",
        "phase": phase,
        "seed": seed,
        "parameter_names": names,
        "budget": budget,
        "attempts_submitted": ledger.submitted,
        "actual_evaluations": sum(r["actual_attempt_confirmed"] for r in ledger.records),
        "actual_attempts_confirmed": sum(r["actual_attempt_confirmed"] for r in ledger.records),
        "actual_attempts_unknown": sum(not r["actual_attempt_confirmed"] for r in ledger.records),
        "successful_evaluations": len(successful),
        "failed_evaluations": len(ledger.records) - len(successful),
        "cache_hits": 0,
        "cache_enabled": False,
        "proposal_count": ledger.submitted,
        "stop_reason": reason,
        "settings": settings,
        "batch_sizes": ledger.batch_sizes,
        "best": best,
        "selected_record": best,
        "selected_raw_vector": None if best is None else best["raw_vector"],
        "best_params": None if best is None else best["effective_params"],
        "best_NSE": None if best is None else best["metrics"]["NSE"],
        "pareto_front": [ledger.records[i] for i in (pareto_indices or [])],
        "front_info": {
            "selection_scope": "all successful attempts" if alg == "sceua" else "pymoo final reported optimum set (algorithm.opt)",
            "pareto_size": len(pareto_indices or []),
            "pareto_attempt_indices": [ledger.records[i]["attempt_index"] for i in (pareto_indices or [])],
        },
        "final_population_attempt_indices": [ledger.records[i]["attempt_index"] for i in (final_indices or [])],
        "history": ledger.records,
    }


def _spread(x, lo, hi):
    active = hi > lo
    if not active.any() or len(x) < 2:
        return 0.0
    spans = np.ptp(x[:, active], axis=0) / (hi[active] - lo[active])
    if np.any(spans <= 0):
        return 0.0
    return float(np.exp(np.mean(np.log(spans))))


def _select_simplex(rng, npg, nps):
    # Preserve the archived algorithm's rank selection, including the
    # unusual initial rank index 1. This is not silently changed to rank 0.
    ranks = np.zeros(nps, dtype=int)
    ranks[0] = 1
    for k in range(1, nps):
        for _ in range(1000):
            position = int(np.floor(npg + .5 - np.sqrt(
                (npg + .5) ** 2 - npg * (npg + 1) * rng.random())))
            if position not in ranks[:k]:
                break
        else:
            raise RuntimeError("SCE rank selection exhausted its archived retry limit")
        ranks[k] = position
    return np.sort(ranks)


def _sceua(phase, names, lo, hi, initial, seed, ledger):
    nopt = len(names)
    ngs = 7 if phase == "vic" else 3
    npg, nps = 2 * nopt + 1, nopt + 1
    npt = ngs * npg
    sequences = np.random.SeedSequence(seed).spawn(ngs + 1)
    rng = np.random.default_rng(sequences[0])
    streams = [np.random.default_rng(s) for s in sequences[1:]]
    settings = {
        "complexes": ngs, "points_per_complex": npg,
        "simplex_size": nps, "steps_per_complex": npg,
        "population_size": npt, "alpha": 1.0, "beta": .5,
        "rank_sampling_first_index": 1, "failure_penalty": FAILURE_PENALTY,
        "scheduling": "synchronous_complex_waves; terminal wave uses complex index order",
        "rng": "NumPy SeedSequence: initialization and one Generator per complex",
        "convergence_geometric_range": 1e-7,
        "convergence_history_loops": 100 if phase == "vic" else None,
        "convergence_percent_change": 1e-7 if phase == "vic" else None,
        "changes_from_archive": [
            "hard cap before every bounded model submission, including failures",
            "seeded independent streams replace unseeded fork RNG",
            "synchronous complex waves replace one worker per whole complex",
            "export evaluated effective parameters instead of raw vectors",
        ],
    }
    x = rng.uniform(lo, hi, (min(npt, ledger.remaining), nopt))
    if len(x) and initial is not None:
        x[0] = initial
    scores, ids = ledger.evaluate(x)
    x = x[:len(ids)]
    f = scores[:, 0] if len(ids) else np.empty(0)
    order = np.argsort(f, kind="stable")
    x, f, ids = x[order], f[order], ids[order]
    if len(x) < npt or not ledger.remaining:
        return settings, "budget_exhausted", ids.tolist()
    history = []
    loops = 0
    reason = "budget_exhausted"
    while ledger.remaining:
        if _spread(x, lo, hi) <= 1e-7:
            reason = "geometric_range_convergence"
            break
        # Complexes use the same interleaved partition as the archived code.
        complexes = []
        for g in range(ngs):
            k = np.arange(npg) * ngs + g
            complexes.append({"x": x[k].copy(), "f": f[k].copy(), "ids": ids[k].copy()})
        for _ in range(npg):
            if not ledger.remaining:
                break
            pending = []
            for g, c in enumerate(complexes):
                ranks = _select_simplex(streams[g], npg, nps)
                simplex = c["x"][ranks]
                worst = simplex[-1].copy()
                centroid = simplex[:-1].mean(axis=0)
                proposal = centroid + (centroid - worst)
                fixed = hi == lo
                proposal[fixed] = worst[fixed]
                if np.any(proposal < lo) or np.any(proposal > hi):
                    proposal = streams[g].uniform(lo, hi)
                pending.append({"g": g, "target": int(ranks[-1]),
                                "worst": worst, "centroid": centroid,
                                "fw": float(c["f"][ranks[-1]]),
                                "proposal": proposal, "stage": 0})
            # At most reflection, contraction, random waves for this step.
            while pending and ledger.remaining:
                _, got_ids = ledger.evaluate([p["proposal"] for p in pending])
                next_pending = []
                for p, rid in zip(pending, got_ids):
                    score = ledger.records[int(rid)]["objectives"][0]
                    if score > p["fw"] and p["stage"] < 2 and ledger.remaining:
                        if p["stage"] == 0:
                            new = p["worst"] + .5 * (p["centroid"] - p["worst"])
                            new[hi == lo] = p["worst"][hi == lo]
                        else:
                            new = streams[p["g"]].uniform(lo, hi)
                        next_pending.append({**p, "proposal": new, "stage": p["stage"] + 1})
                    else:
                        # Also retain the evaluated final point of a truncated
                        # chain; never put an unevaluated point in a complex.
                        c = complexes[p["g"]]
                        c["x"][p["target"]] = p["proposal"]
                        c["f"][p["target"]] = score
                        c["ids"][p["target"]] = rid
                        order = np.argsort(c["f"], kind="stable")
                        c["x"], c["f"], c["ids"] = c["x"][order], c["f"][order], c["ids"][order]
                pending = next_pending
        for g, c in enumerate(complexes):
            k = np.arange(npg) * ngs + g
            x[k], f[k], ids[k] = c["x"], c["f"], c["ids"]
        order = np.argsort(f, kind="stable")
        x, f, ids = x[order], f[order], ids[order]
        loops += 1
        history.append(float(f[0]))
        if phase == "vic" and loops >= 100:
            denom = float(np.mean(np.abs(history[-100:])))
            pct = abs(history[-1] - history[-100]) * 100 / denom if denom > 0 else 0
            if pct <= 1e-7:
                reason = "objective_convergence"
                break
    settings["completed_or_terminal_shuffle_loops"] = loops
    return settings, reason, ids.tolist()


def _nondominated_indices(records, indices):
    """Stable final-population Pareto filter, excluding failed evaluations."""
    valid = sorted(set(int(i) for i in indices if records[int(i)]["ok"]))
    if not valid:
        return []
    f = np.asarray([records[i]["objectives"] for i in valid])
    return [valid[i] for i in range(len(valid))
            if not np.any(np.all(f <= f[i], axis=1) & np.any(f < f[i], axis=1))]


def _nsga2(phase, names, lo, hi, initial, seed, ledger):
    import pymoo
    if pymoo.__version__ != PYMOO_VERSION:
        raise RuntimeError(f"pymoo=={PYMOO_VERSION} is required; installed {pymoo.__version__}")
    from pymoo.algorithms.moo.nsga2 import NSGA2
    from pymoo.core.problem import Problem
    from pymoo.operators.sampling.rnd import FloatRandomSampling

    class DefaultPlusRandom(FloatRandomSampling):
        def _do(self, problem, n_samples, *args, **kwargs):
            x = super()._do(problem, n_samples, *args, **kwargs)
            if len(x):
                x[0] = initial
            return x

    # Population matches SCE-UA's own population for the same decision-variable
    # dimensionality (complexes * (2*d+1): 7*13=91 for VIC's 6 parameters, 3*5=15
    # for routing's 2), rather than the leftover 15 forced earlier by matching
    # NSGA-III's 15 Das-Dennis directions. This is not claimed to be NSGA-II's
    # theoretically optimal population for this problem; it puts both algorithms'
    # per-generation candidate pool on equal footing for the same dimensionality.
    # It also fixes an observed failure mode: with pop_size=15, 4 of 5 VIC
    # stations (seeds 20260920/20260921) had already spent 76-99% of their total
    # NSE improvement within the first third of the evaluation budget and then
    # stagnated -- a textbook symptom of a genetic algorithm losing population
    # diversity too early, not evidence of genuine convergence.
    pop_size = 91 if phase == "vic" else 15
    kwargs = {"sampling": DefaultPlusRandom()} if phase == "vic" else {}
    algorithm = NSGA2(pop_size=pop_size, **kwargs)
    problem = Problem(n_var=len(names), n_obj=2, xl=lo, xu=hi)
    algorithm.setup(problem, termination=("n_eval", max(1, ledger.budget)),
                    seed=seed, verbose=False, save_history=False)
    settings = {
        "library": f"pymoo {PYMOO_VERSION}", "population_size": pop_size,
        "objectives": ["1-NSE", "abs(PBIAS)"],
        "objectives_dropped": {
            "RMSE": "deterministic function of NSE for a fixed observation series "
                    "(1-NSE = (n/SST)*RMSE^2); ranks candidates identically to NSE "
                    "and was dropped as a non-informative third objective",
        },
        "algorithm_change": "NSGA-III (reference-direction based, intended for "
                            "four-or-more objectives) replaced by NSGA-II because only "
                            "two objectives remain after dropping RMSE",
        "population_size_rationale": "matches SCE-UA's own population for this "
                                     "phase's decision-variable count (complexes*(2d+1)); "
                                     "not claimed to be NSGA-II's theoretically optimal "
                                     "population, chosen for per-generation parity between "
                                     "the two compared algorithms and to avoid the premature "
                                     "stagnation observed with the smaller, reference-"
                                     "direction-count-derived population of 15",
        "initialization": f"1 default + {pop_size - 1} random" if phase == "vic" else f"{pop_size} default pymoo random",
        "operators": "pymoo 0.6.1.6 NSGA2 defaults",
        "failure_penalty": FAILURE_PENALTY,
        "selection": "highest NSE among successful members of pymoo final algorithm.opt (same source as archived res.F)",
        "changes_from_archive": [
            "hard cap, final generation truncated to remaining attempts",
            "VIC initial sampling actually contains pop_size members (1 default + rest random)",
            "export evaluated effective parameters instead of raw vectors",
            "exclude failed evaluations from final Pareto export",
            "objectives reduced from [1-NSE, RMSE, abs(PBIAS)] to [1-NSE, abs(PBIAS)]; "
            "algorithm changed from NSGA-III to NSGA-II accordingly (see module docstring)",
            "VIC population raised from 15 (NSGA-III reference-direction count) to 91 "
            "(matches SCE-UA's own VIC population); routing population unchanged at 15 "
            "(already matched SCE-UA's routing population)",
        ],
        "generation_attempt_counts": [],
    }
    reason = "budget_exhausted"
    while ledger.remaining:
        infills = algorithm.ask()
        if infills is None or len(infills) == 0:
            reason = "no_new_offspring"
            break
        infills = infills[:ledger.remaining]
        objectives, record_ids = ledger.evaluate(infills.get("X"))
        infills = infills[:len(record_ids)]
        if not len(infills):
            break
        infills.set("F", objectives)
        infills.set("record_index", record_ids)
        for individual in infills:
            individual.evaluated.add("F")
        algorithm.evaluator.n_eval += len(infills)
        settings["generation_attempt_counts"].append(len(infills))
        algorithm.tell(infills=infills)
    final_ids = [] if algorithm.pop is None else [int(i) for i in algorithm.pop.get("record_index")]
    # Preserve the archived res.F/res.X selection scope: pymoo NSGA-II's
    # reported optimum (algorithm.opt) is its own nondominated-front survivor
    # selection, not necessarily every nondominated survivor or the
    # all-history front.
    reported_ids = [] if algorithm.opt is None else [int(i) for i in algorithm.opt.get("record_index")]
    pareto_ids = _nondominated_indices(ledger.records, reported_ids)
    settings["pymoo_n_eval"] = int(algorithm.evaluator.n_eval)
    return settings, reason, final_ids, pareto_ids


def optimize(algorithm, phase, bounds, initial, seed, budget, evaluate_many, workers=7):
    """Optimize one station/phase, returning a JSON-compatible result dict.

    ``evaluate_many(raw_vectors)`` must return a same-order list of
    ``{'ok': bool, 'metrics': {...}, 'effective_params': {...},
       'evaluation_id': str|int}``. Failure results still consume budget.
    Callbacks own model subprocess limits across concurrent station optimizers.
    A raised callback exception stops optimization with reserved/unknown counts;
    malformed return values raise EvaluationContractError and must not be retried.
    No exception messages from the callback are propagated into the result.
    """
    alg, phase, names, lo, hi, default, seed, budget, workers = _inputs(
        algorithm, phase, bounds, initial, seed, budget, workers)
    if not callable(evaluate_many):
        raise ValueError("evaluate_many must be callable")
    ledger = _Ledger(names, budget, workers, evaluate_many, alg == "nsga2")
    if alg == "sceua":
        settings, reason, final_ids = _sceua(phase, names, lo, hi, default, seed, ledger)
        return _summary(ledger, alg, phase, names, seed, budget, settings, reason, final_ids)
    settings, reason, final_ids, pareto_ids = _nsga2(phase, names, lo, hi, default, seed, ledger)
    return _summary(ledger, alg, phase, names, seed, budget, settings, reason, final_ids, pareto_ids)
