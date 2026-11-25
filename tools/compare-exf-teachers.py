"""Compare independent, completed teacher rankings on the first 12 D1 training roots per phase."""

import argparse
from collections import Counter
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import platform
from random import Random
from runpy import run_path
import sys
from time import monotonic

from reversi_ex.ai import native
from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.domain import Victory

TOOLS = Path(__file__).resolve().parent
D1 = run_path(str(TOOLS / "generate-exf-teacher.py"))
PREPARED = run_path(str(TOOLS / "benchmark-exai.py"))["PreparedNative"]
MANIFEST = TOOLS.parent / "assets/experiments/exf-d1-cohort.json"
PHASES = ("early", "mid")
EGA_ASSET = "sha256:c8d59a6a145e96b39dc9da14a72fabbe5e7e4d4a88d3156718689a3fc03e8a89"


def emit(kind, **record):
    print(json.dumps({"kind": kind, **record}, separators=(",", ":")), flush=True)


def training_roots(manifest):
    mask = bytes.fromhex(manifest["accepted_index_mask_lsb"])
    counts = Counter()
    roots = []
    for index in range(len(mask) * 8):
        if not mask[index // 8] & (1 << (index % 8)):
            continue
        family, split, seed, rule, target = D1["schedule"](index)
        if (family, split, rule) != ("standard", "train", Victory.MOST):
            continue
        # D1 assigns B to accepted standard roots and records actual occupancy.
        rng = Random(seed)
        deadline = monotonic() + 30
        start = D1["create"](family, split, seed, rng, rule, deadline)
        root, _, _, _, empty = D1["trajectory"](start, family, target, rng, deadline)
        occupancy = root.stones.count(1) + root.stones.count(2)
        phase = occupancy / (empty + occupancy)
        stage = "early" if phase < 0.35 else "mid" if phase < 0.72 else "late"
        if stage in PHASES and counts[stage] < 12:
            counts[stage] += 1
            roots.append((index, stage, root))
        if all(counts[s] == 12 for s in PHASES):
            break
    return roots


def ranks(scores):
    return {move: 1 + sum(other > score for other in scores.values()) for move, score in scores.items()}


def agreement(ex, ega):
    if ex.keys() != ega.keys():
        raise ValueError("The two sources returned different candidate sets")
    flags = Counter()
    for a, b in combinations(ex, 2):
        first, second = ex[a] - ex[b], ega[a] - ega[b]
        if first == second == 0:
            flags["tie_both"] += 1
        elif first == 0:
            flags["tie_ex"] += 1
        elif second == 0:
            flags["tie_ega"] += 1
        else:
            flags["agree" if first * second > 0 else "disagree"] += 1
    ex_top = {m for m in ex if ex[m] == 1}
    ega_top = {m for m in ega if ega[m] == 1}
    flags.update(top_overlap=bool(ex_top & ega_top), top_equal=ex_top == ega_top, completed=1)
    return flags


def verify_linux_avx2(path):
    if path.name != native._AVX2_EXE or sys.platform != "linux" or platform.machine() != "x86_64":
        raise ValueError("Linux AVX2 requires the named x86-64 AVX2 bridge")
    wanted = {"avx2", "bmi1", "bmi2", "popcnt", "ssse3", "sse4_1", "sse4_2"}
    hosts = [set(line.partition(":")[2].split()) for line in Path("/proc/cpuinfo").read_text().splitlines()
             if line.partition(":")[0].strip() == "flags"]
    if not hosts or not all(wanted <= cpu for cpu in hosts):
        raise ValueError("Required Linux AVX2 CPU/OS capabilities are unavailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path)
    parser.add_argument("--bridge", type=Path)
    parser.add_argument("--linux-avx2", action="store_true")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_bytes())
    roots = training_roots(manifest)
    emit("plan", roots=[[index, stage] for index, stage, _ in roots], profiles=["normal", "hard"])
    if args.plan_only:
        return
    if not args.core or not args.bridge:
        parser.error("--core and --bridge are required for search")
    core_digest = sha256(args.core.read_bytes()).hexdigest()
    if core_digest != manifest["native_sha256"]:
        parser.error("EX core differs from the D1 generator")
    if args.linux_avx2:
        verify_linux_avx2(args.bridge)

    core = NativeExCore(args.core)
    ex_ranks = {}
    for index, stage, root in roots:
        status, result = D1["labels"](core, root, False, 6, monotonic() + 60)
        if status != "complete" or result[0]["quality"] != "B":
            raise RuntimeError((index, status))
        scores = {c["move"]: c["teacher_score"] for c in result[0]["candidates"]}
        ex_ranks[index] = ranks(scores)
        emit("ex", index=index, phase=stage, scores=list(scores.items()))

    for difficulty in ("normal", "hard"):
        profile = resolve_profile("egaroucid", difficulty)
        if profile.book_enabled:
            raise ValueError("A teacher profile enabled book")
        prepared = PREPARED(args.bridge, 30, linux_avx2=args.linux_avx2)
        try:
            prepared.profile = profile
            emit("bridge", difficulty=difficulty, level=profile.level, budget_ms=profile.budget_ms,
                 sha256=sha256(args.bridge.read_bytes()).hexdigest(), ex_sha256=core_digest,
                 asset=prepared.asset_id, warm_status=prepared.error)
            totals = {stage: Counter() for stage in PHASES}
            for index, stage, root in roots:
                totals[stage]["attempts"] += 1
                error = prepared.ensure_ready()
                if error:
                    emit("missing", index=index, phase=stage, difficulty=difficulty, status=error)
                    continue
                with prepared.cpu_check():
                    result = native.search_native(root, profile, bridge=prepared.bridge)
                if not (isinstance(result, native.NativeResult) and result.completes_profile(profile)
                        and result.comparison_depth == profile.level
                        and result.status in ("complete", "timeout")
                        and all(c.source == "search" for c in result.candidates)):
                    emit("missing", index=index, phase=stage, difficulty=difficulty, status=result.status,
                         completeness=result.completeness, all_candidates=getattr(result, "all_candidates", False))
                    continue
                if (result.search_revision != "egaroucid-bridge-r2" or result.asset_id != EGA_ASSET
                        or result.perspective != root.side_to_move or result.passed is not None):
                    raise ValueError("Unexpected teacher identity or score perspective")
                scores = {c.move: c.score for c in result.candidates}
                if len(scores) != len(result.candidates):
                    raise ValueError("Duplicate Egaroucid candidate")
                summary = agreement(ex_ranks[index], ranks(scores))
                totals[stage].update(summary)
                emit("comparison", index=index, phase=stage, difficulty=difficulty, depth=result.comparison_depth,
                     mpc=result.comparison_mpc_percent, backend=result.backend, revision=result.search_revision,
                     asset=result.asset_id, status=result.status, scores=list(scores.items()), agreement=summary)
            emit("totals", difficulty=difficulty, phases=totals)
        finally:
            prepared.close()


if __name__ == "__main__":
    main()
