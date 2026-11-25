"""Fit rule-specific EX residuals and compare candidate decisions on a tuning split.

The experimental fit uses NumPy. OPENBLAS_NUM_THREADS=1 keeps the fit single-core.
"""

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from runpy import run_path
from time import monotonic

import numpy as np

from reversi_ex.ai.evaluation import V4_FEATURE_NAMES
from reversi_ex.ai.pattern_v6 import PatternModel, WEIGHT_SCALE
from reversi_ex.ai.result import EX_POINT_LIMIT
from reversi_ex.domain import Victory
from reversi_ex.storage.json_files import read_json, write_json

train = run_path(str(Path(__file__).with_name("train-ex-pattern.py")))
LAMBDA = (0, 0.05, 0.10, 0.25, 0.50, 0.75, 1.0)


def root_partitions(groups, forbidden):
    seen = {"train": set(), "tune": set()}
    seeds = set()
    for root in groups:
        if root["seed"] in seeds:
            raise ValueError("A game was scheduled more than once.")
        seeds.add(root["seed"])
        if root["status"] != "complete":
            continue
        rows = root["candidates"]
        scores = [row["teacher_score"] for row in rows]
        if not scores or len(set(tuple(r["move"]) for r in rows)) != len(rows):
            raise ValueError("Empty or duplicate candidate list.")
        if (root["quality"], root["scale"], root["depth"], root["bound"]) not in {
            ("A", "rule-disc-margin", None, "exact"), ("C", "v3-fixed-depth-points", 5, "full-width-at-depth"),
        } or any(r["rank"] != 1 + sum(x > r["teacher_score"] for x in scores) or
                 r["loss"] != max(scores) - r["teacher_score"] for r in rows):
            raise ValueError("Inconsistent ranking teacher.")
        seen[root["split"]].update([root["orbit"], *(r["child_orbit"] for r in rows)])
    if seen["train"] & seen["tune"] or (seen["train"] | seen["tune"]) & forbidden:
        raise ValueError("Overlapping root or child across partitions.")
    return seen


def residual_fit(rows, form, scale):
    # Keep physical regression labels on one scale. Quality is lower when
    # finishing a trajectory than when independently solving every continuation.
    examples = []
    for row in rows:
        weight = 1.0 if row.source == "exact" else 0.5
        examples.append(replace(row, target=weight * (row.target - row.references[0] * scale),
                                features={k: weight * v for k, v in row.features.items()}))
    return train["ridge"](examples, form, 0.06, monotonic() + 120)


def ranked_models(groups, keys, *, column="features", objectives_to_fit=("pair", "list", "wdl", "loss", "joint")):
    """Stage labels enter as orders, never as interchangeable margin and EX units."""
    key_index = {k: i for i, k in enumerate(keys)}
    records = []
    for group in groups:
        candidates = group["candidates"]
        # Known terminal children are handled directly by search; never fit a
        # static evaluator to manufacture a terminal score.
        if any(c["terminal"] for c in candidates):
            continue
        x = np.zeros((len(candidates), len(keys)))
        for i, c in enumerate(candidates):
            for k, v in c[column].items():
                if int(k) in key_index:
                    x[i, key_index[int(k)]] = v
        base = np.array([c["v3"] / 512 for c in candidates])
        q = np.array([c["teacher_score"] for c in candidates])
        importance = 1 if group["quality"] == "A" else 0.35
        records.append((x, base, q, importance, group["quality"] == "A"))
    pair_x, pair_bias, pair_weight = [], [], []
    for x, base, q, weight, _ in records:
        pairs = [(i, j) for i in range(len(q)) for j in range(len(q)) if q[i] > q[j]]
        for i, j in pairs:
            pair_x.append(x[i] - x[j])
            pair_bias.append(base[i] - base[j])
            pair_weight.append(weight / len(pairs))
    px, pb, pw = np.array(pair_x), np.array(pair_bias), np.array(pair_weight)
    if not pair_x:
        raise ValueError("No non-tied training pairs.")
    def gradient(w, objective):
        if objective == "pair":
            return -(px.T @ (pw / (1 + np.exp(np.clip(pb + px @ w, -40, 40))))) / pw.sum()
        grad, total = np.zeros(len(keys)), 0.0
        for x, base, q, weight, exact in records:
            z = base + x @ w
            if objective == "list":
                p = np.exp(z - z.max())
                best = q == q.max()
                # Uniform mass over all tied best candidates.
                error = p / p.sum() - best / best.sum()
            elif objective == "wdl" and exact:
                # Three-class symmetric softmax over (loss, draw, win).
                logits = np.stack((-z, np.zeros_like(z), z), axis=1)
                p = np.exp(logits - logits.max(axis=1, keepdims=True))
                p /= p.sum(axis=1, keepdims=True)
                error = (p[:, 2] - p[:, 0] - np.sign(q)) / len(q)
            elif objective == "loss" and exact:
                # Physical utility gaps are centered within each root and divided
                # by its spread. This loss learns relative advantages only.
                target = (q - q.max()) / max(1, np.ptp(q))
                error = ((z - z.mean()) - (target - target.mean())) / len(q)
            else:
                continue
            grad += weight * (x.T @ error)
            total += weight
        return grad / max(1, total)
    models = {}
    for name in objectives_to_fit:
        w = np.zeros(len(keys))
        objectives = ("pair", "list", "wdl", "loss") if name == "joint" else (name,)
        for _ in range(100):
            g = sum(gradient(w, obj) for obj in objectives) / len(objectives)
            w -= 0.8 * (g + 0.025 * w)
        models[name] = dict(zip(keys, (512 * w).tolist()))
    return models


def measure(groups, predict):
    summaries = {}
    for group in groups:
        values = [predict(c) if c["terminal"] else max(-EX_POINT_LIMIT, min(EX_POINT_LIMIT, round(predict(c))))
                  for c in group["candidates"]]
        q = [c["teacher_score"] for c in group["candidates"]]
        i = max(range(len(q)), key=lambda i: values[i])
        stage = group["stage"]
        total = summaries.setdefault(stage, dict(n=0, optimal=0, loss=0, missed_wins=0,
                                                 concordant=0, informative=0, tied_predictions=0))
        total["n"] += 1
        total["optimal"] += q[i] == max(q)
        total["loss"] += max(q) - q[i]
        if group["quality"] == "A":
            total["missed_wins"] += max(q) > 0 >= q[i]
        for a, b in combinations(range(len(q)), 2):
            if q[a] != q[b]:
                total["informative"] += 1
                total["concordant"] += (q[a] - q[b]) * (values[a] - values[b]) > 0
                total["tied_predictions"] += values[a] == values[b]
    return summaries


def shortlist(metrics, weights):
    baseline = metrics["v3"]

    def rank(name):
        ratios = [metrics[name][s]["loss"] / max(1, baseline[s]["loss"]) for s in ("end", "mid")]
        cost = len(weights[name.split("@")[0]]) if "@" in name else 0
        return max(ratios), sum(ratios), cost, name

    eligible = [k for k, v in metrics.items() if k != "d0" and
                v["end"]["missed_wins"] <= baseline["end"]["missed_wins"]]
    return min(eligible, key=rank)


def fit(rule, deep, groups, d0):
    value_rows = [row for row in deep if row.rule == rule and row.split == "train"]
    scale = train["calibrate"](value_rows, 0)
    if scale <= 0:
        raise ValueError("No positive v3-to-margin calibration on training games.")
    train_groups = [r for r in groups if r["rule"] == rule and r["split"] == "train"]
    tuning = [r for r in groups if r["rule"] == rule and r["split"] == "tune"]
    # Require support across distinct games before sharing motif parameters.
    frequency = Counter()
    for group in train_groups:
        frequency.update({int(k) for c in group["candidates"] for k in c["features"]})
    global_keys = sorted(k for k in frequency if k < 0)
    local_keys = sorted((k for k in frequency if k >= 0 and frequency[k] >= 8),
                        key=lambda k: (-frequency[k], k))[:48]
    weights = {f"residual-{form}": {k: w / (WEIGHT_SCALE * scale) for k, w in
                                   residual_fit(value_rows, form, scale).items()} for form in ("global", "local")}
    weights.update(ranked_models(train_groups, global_keys))
    weights["mixed"] = ranked_models(train_groups, global_keys + local_keys, objectives_to_fit=("joint",))["joint"]
    metrics = {}

    def score(c, correction, mix=1):
        if c["terminal"]:
            return 8192 * int(np.sign(c["teacher_score"])) + c["teacher_score"]
        return c["v3"] + mix * sum(v * c["features"].get(str(k), 0) for k, v in correction.items())

    metrics["v3"] = measure(tuning, lambda c: score(c, {}))
    # D0 is evaluated in its own units and never merged with v3 bounds.
    metrics["d0"] = measure(tuning, lambda c: (score(c, {}) if c["terminal"] else
        4096 * max(-1, min(1, sum(w * c["features"].get(str(k), 0)
                                   for k, w in d0.weights[rule].items()) / WEIGHT_SCALE))))
    for name, correction in weights.items():
        for mix in LAMBDA[1:]:
            metrics[f"{name}@{mix:g}"] = measure(tuning, lambda c: score(c, correction, mix))
    selection = shortlist(metrics, weights)
    global_ablation = {}
    if selection != "v3":
        objective, strength = selection.split("@")
        names = V4_FEATURE_NAMES[rule]
        for label, omitted in (("without_stable", {"stable"}),
                               ("without_regional_margins", {"live_margin", "fixed_margin"}),
                               ("terrain_only", set(names) - {"stable", "anchor_access", "edge_access",
                                                              "anchor_side_risk", "anchor_diagonal_risk"})):
            kept = {k: v for k, v in weights[objective].items() if k < 0 and names[-k - 1] not in omitted}
            global_ablation[label] = measure(tuning, lambda c: score(c, kept, float(strength)))
    # A local code determines its cell occupancy and therefore its phase.
    # Fit one column per code and shrink corrections with limited game support.
    backing = {}
    for row in value_rows:
        for key in row.features:
            if key >= 0 and (key >> 18) & 3 == 3:
                backing.setdefault(key, set()).add(row.game_seed)
    dedup = [replace(row, features={k: v for k, v in row.features.items() if k in backing})
             for row in value_rows]
    one_copy = {k: w / (WEIGHT_SCALE * scale) * len(backing[k]) / (4 + len(backing[k]))
                for k, w in residual_fit(dedup, "local", scale).items()}
    motif_ablation = {str(mix): measure(tuning, lambda c: score(c, one_copy, mix)) for mix in LAMBDA}
    cheap = ranked_models(train_groups, list(range(7)), column="cheap", objectives_to_fit=("joint",))["joint"]
    cheap_metrics = {"v3": metrics["v3"]}
    for mix in LAMBDA[1:]:
        cheap_metrics[f"cheap@{mix:g}"] = measure(tuning, lambda c:
            score(c, {}) if c["terminal"] else c["v3"] + mix * sum(v * c["cheap"][str(k)] for k, v in cheap.items()))
    learning_curve = {}
    by_family = {}
    for group in train_groups:
        by_family.setdefault((group["family"], group["stage"]), []).append(group)
    for fraction in (0.25, 0.5, 1.0):
        subset = [g for family in by_family.values() for g in
                  sorted(family, key=lambda r: r["seed"])[:max(1, round(len(family) * fraction))]]
        correction = ranked_models(subset, global_keys, objectives_to_fit=("joint",))["joint"]
        learning_curve[str(fraction)] = {"games": len(subset),
                                         "score": measure(tuning, lambda c: score(c, correction, 0.5))}
    weights["cheap"] = cheap
    weights["motif"] = one_copy
    motif_screen = {"v3": metrics["v3"], **{f"motif@{m}": v for m, v in motif_ablation.items() if m != "0"}}
    return {"motif_shortlist": shortlist(motif_screen, {"motif": one_copy}),
            "cheap_shortlist": shortlist(cheap_metrics, {"cheap": cheap}), "cheap_metrics": cheap_metrics,
            "global_ablation": global_ablation, "learning_curve": learning_curve, "motif_ablation": motif_ablation, "deduplicated_coefficients": len(one_copy),
            "calibration": scale, "train_value_games": len({r.game_seed for r in value_rows}),
            "train_values": len(value_rows), "train_candidate_roots": len(train_groups),
            "local_keys": len(local_keys), "metrics": metrics, "corrections": weights,
            "shortlist": selection}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--values", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    values, ranks = read_json(args.values), read_json(args.candidates)
    excluded, seeds = train["held_out_fixtures"]()
    config = values["config"]
    plan = {seed: (split, rule, family) for split, rule, family, seed in
            train["schedule"](config["seed"], config["games"], seeds)}
    train["validate_dataset"](values, excluded, plan)
    partitions = root_partitions(ranks["games"], excluded)
    rank_training = partitions["train"]
    cross = {r["id"] for r in values["rows"] if
             r["id"] in (rank_training if r["split"] != "train" else partitions["tune"])}
    ineligible = {r["game_seed"] for r in values["rows"] if r["id"] in cross}
    if set(plan) & {r["seed"] for r in ranks["games"]}:
        raise ValueError("Candidate and value games share seeds.")
    data = train["examples"]([r for r in values["rows"] if r["game_seed"] not in ineligible])
    groups = [r for r in ranks["games"] if r["status"] == "complete"]
    asset = Path(__file__).resolve().parents[1] / "assets/experiments/exr-pattern-d0.json"
    d0 = PatternModel.load(asset)
    result = {"recipe": 1, "value_dataset": sha256(train["canonical_bytes"](values["rows"])).hexdigest(),
              "candidate_plan": ranks["plan"], "excluded_cross_games": len(ineligible), "rules": {}}
    for rule in Victory:
        result["rules"][rule] = fit(rule, data, groups, d0)
        write_json(args.output, result)
        print(rule, result["rules"][rule]["metrics"]["v3"], flush=True)


if __name__ == "__main__":
    main()
