"""Profile endgame probe opportunity costs using the frozen controller and isolated alternatives."""

import argparse
from ctypes import CDLL, POINTER, c_double, c_int, c_int64
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from math import exp, log
from statistics import mean, quantiles
from pathlib import Path
from random import Random
from runpy import run_path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, process_time
from unittest.mock import patch

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.native_search import search_native_ex
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.search import search_ex
from reversi_ex.domain import Cell, Mode, Victory, apply_move, initial_position, legal_moves, opponent, resolve_turn

BASE = "4fa622f766c8e8a77585b919b7f6b0b61cdea87e"
ROOT = Path(__file__).resolve().parents[1]
BENCH = run_path(str(ROOT / "tools/benchmark-exai.py"))
MODES = ("time", "iterations", "nodes", "combined", "staged", "guard", "opportunity", "budgeted", "protected", "calibrated")
# Probe traces belong to the diagnostic library. Production binaries have no
# research selector, global recorder or extra C ABI.
TRACE = """
struct ProbeRecord {
    double depth, wdl, start_nodes, used_nodes, allotment, budget_ms, elapsed_ms, status;
};
thread_local int exf_policy = 0;
thread_local int exf_count = 0;
thread_local int exf_depth = 0;
thread_local ProbeRecord exf_records[8];
thread_local std::uint64_t exf_total_nodes = 0;
struct EndTrace {
    MidgameControl& control;
    ~EndTrace() { exf_total_nodes = control.nodes; }
};
"""
EXPORT = """
REX_EXPORT void exf_probe_mode(int mode) noexcept { exf_policy = mode; }
REX_EXPORT int exf_probe_trace(double* out, std::int64_t* total) noexcept {
    *total = static_cast<std::int64_t>(exf_total_nodes);
    for (int i = 0; i < exf_count; ++i) {
        const auto& row = exf_records[i];
        const double fields[] = {row.depth,row.wdl,row.start_nodes,row.used_nodes,row.allotment,
                                 row.budget_ms,row.elapsed_ms,row.status};
        std::copy_n(fields, 8, out + 8*i);
    }
    return exf_count;
}
"""


SCOPED_FORECAST = """
    // This cost estimate was calibrated on completed standard-board margin
    // probes. Outside the measured request and position range use the normal
    // time controller, including requests that explicitly ask for a proof.
    const bool calibrated_probe = control.limit >= 1000 && control.limit <= 4000 && proof_eligible &&
        !fixed && !least && !all_candidates && mode == EndgameMode::adaptive && width == 8 && height == 8 &&
        empties >= 7 && empties <= 10 && std::none_of(walls, walls + board.squares, [](Byte wall) { return wall; });
    std::uint64_t predicted_proof_nodes = 0;
    if (calibrated_probe) {
        constexpr double log_base[] = {4.089, 4.950, 5.835, 6.822};
        const int opponent_moves = passed ? 0 : replies.count();
        const double upper = log_base[empties - 7] + 0.223 * legal_count + 0.136 * opponent_moves + 0.335;
        predicted_proof_nodes = static_cast<std::uint64_t>(std::ceil(std::exp(upper)));
    }
"""
SCOPED_TRANSITION = """            const bool fits_nodes = !calibrated_probe || predicted_proof_nodes <= control.limit - control.nodes;
            if (fits_nodes && (direct || (depth >= 2 && empties <= 16 && forecast < remaining))) {"""
TIME_TRANSITION = """            if (direct || (depth >= 2 && empties <= 16 && forecast < remaining)) {"""


def build(path, standard=False):
    with TemporaryDirectory() as tmp:
        tree = Path(tmp)
        for name in ("ex_core.cpp", "evaluation_v3.inl", "midgame.inl", "pattern_search.inl"):
            content = subprocess.check_output(["git", "-C", ROOT, "show", f"{BASE}:native/ex_core/{name}"], text=True)
            if name == "ex_core.cpp":
                content += ('\nREX_EXPORT int exf_standard_policy() noexcept { return 1; }\n' if standard else EXPORT)
            if name == "midgame.inl":
                if standard:
                    content = content.replace("    bool attempted = false;", SCOPED_FORECAST + "    bool attempted = false;", 1)
                    content = content.replace(TIME_TRANSITION, SCOPED_TRANSITION, 1)
                else:
                    content = instrument(content)
            (tree / name).write_text(content)
        subprocess.run(["g++", "-std=c++20", "-O3", "-Wall", "-Wextra", "-Wpedantic", "-Werror",
                        "-shared", "-fPIC", "-fvisibility=hidden", tree / "ex_core.cpp", "-o", path], check=True)


def instrument(s):
    s = s.replace("enum class EndgameMode", TRACE + "\nenum class EndgameMode", 1)
    s = s.replace("std::uint64_t& tt_hits, std::uint64_t& tt_cutoffs, MidgameCheckpoint callback",
                  "std::uint64_t probe_limit, std::uint64_t& tt_hits, std::uint64_t& tt_cutoffs, MidgameCheckpoint callback", 1)
    s = s.replace("ExactSearch search(board, probe_deadline, control.limit,", "ExactSearch search(board, probe_deadline, probe_limit,", 1)
    s = s.replace("    const int original = side;", """    exf_count = exf_depth = 0;
    exf_total_nodes = 0;
    EndTrace end_trace{control};
    const int original = side;""", 1)
    s = s.replace("const bool proof_eligible = mode != ", "const bool proof_eligible = exf_policy != 1 && mode != ", 1)
    s = s.replace("        return run_endgame(board, evaluation.active(),", """        const auto probe_start = Clock::now();
        const auto before_nodes = control.nodes;
        const auto status = run_endgame(board, evaluation.active(),""", 1)
    s = s.replace("    const auto prove = ", "    std::uint64_t probe_limit = control.limit;\n    const auto prove = ", 1)
    s = s.replace("                           search.tt_hits, search.tt_cutoffs, callback, user);", """                           probe_limit, search.tt_hits, search.tt_cutoffs, callback, user);
        if (exf_count < 8) {
            exf_records[exf_count++] = {double(exf_depth),double(wdl),double(before_nodes),
                double(control.nodes-before_nodes),probe_limit ? double(probe_limit-before_nodes) : -1,
                std::chrono::duration<double,std::milli>(deadline-probe_start).count(),
                std::chrono::duration<double,std::milli>(Clock::now()-probe_start).count(),double(status)};
        }
        return status;""", 1)
    s = s.replace("    bool attempted = false;", "    unsigned attempts = 0; int last_attempt_depth = 0;", 1)
    s = s.replace("if (proof_eligible && !fixed && !attempted) {", """if (proof_eligible && !fixed &&
            (attempts == 0 || (exf_policy == 4 && attempts == 1 && depth >= last_attempt_depth + 2))) {
            exf_depth = depth;""", 1)
    start = s.index("            if (direct || (depth >= 2 && empties <= 16 && forecast < remaining)) {")
    end = s.index("            }\n        }\n    }\n    return complete;", start) + len("            }")
    s = s[:start]+"""            // Estimate nodes independently of the wall clock: use the last
            // full iteration and its branching growth in a node-limited job.
            double predicted_nodes = double(nodes);
            for (int i = depth; i < empties; ++i) predicted_nodes *= growth;
            const double rate = double(nodes) / std::max(1e-9,std::chrono::duration<double>(now-before).count());
            const auto room = control.limit ? control.limit-control.nodes :
                std::uint64_t(std::max(1.0, rate*std::chrono::duration<double>(remaining).count()));
            const bool time_ready = direct || (depth>=2 && empties<=16 && forecast<remaining);
            const bool node_ready = (direct && empties<=5) ||
                (depth>=2 && empties<=16 && predicted_nodes<double(room));
            bool ready = time_ready;
            if (exf_policy == 2) ready = node_ready;
            if (exf_policy == 3) ready = time_ready && node_ready;
            if (exf_policy == 4) ready = time_ready && (node_ready || (depth>=3 && predicted_nodes<2.*room));
            if (exf_policy == 5 && control.limit) ready = time_ready && node_ready;
            const bool opportunity = exf_policy == 6 || (exf_policy == 7 && control.limit);
            const bool inexpensive = empties <= 5 || (depth >= 3 && predicted_nodes < double(room)/8.);
            if (opportunity) {
                // Work on the next full iteration first while it is likely to
                // fit. Try a small early proof, or use otherwise stranded visits.
                const double next_nodes = double(nodes)*growth;
                ready = empties <= 5 || (depth >= 2 && empties <= 18 &&
                                          (inexpensive || next_nodes >= 1.5*double(room)));
            }
            const bool protect_iteration = exf_policy == 8 && control.limit && !all_candidates &&
                                           mode == EndgameMode::adaptive;
            if (protect_iteration) {
                ready = empties <= 5 || (depth >= 3 && empties <= 16 && predicted_nodes < double(room)/8.
                                          && forecast < remaining);
            }
            if (exf_policy == 9 && control.limit && mode == EndgameMode::adaptive && !all_candidates &&
                empties >= 7 && empties <= 10) {
                // Frozen upper quartile of measured dedicated proof visits.
                constexpr double intercept[2][4] = {{4.089, 4.950, 5.835, 6.822},
                                                     {4.407, 5.289, 6.272, 7.284}};
                const double log_nodes = intercept[least][empties - 7] + 0.223 * legal_count
                                         + 0.136 * (passed ? 0 : replies.count()) + 0.335;
                ready = time_ready && std::exp(log_nodes) <= double(room);
            }
            if (ready) {
                ++attempts;
                last_attempt_depth = depth;
                const bool wdl_first = !direct && mode == EndgameMode::adaptive && !all_candidates
                                       && forecast > remaining / 3;
                const auto until = direct ? control.deadline : now + remaining / 4;
                probe_limit = control.limit;
                if (exf_policy >= 2 && exf_policy < 8 && (control.limit || exf_policy == 2 || exf_policy == 4)) {
                    // One quarter of the remaining visits on an uncertain probe;
                    // reattempting uses the updated PV only after deeper work.
                    const bool cheap = empties<=5 || predicted_nodes < double(room)/8.;
                    const auto slice = cheap ? room : std::max<std::uint64_t>(1,room/(attempts==1 ? 4 : 2));
                    if (!room) return node_limit;
                    probe_limit = control.nodes + slice;
                }
                if (protect_iteration && empties > 5) {
                    probe_limit = control.nodes + std::max<std::uint64_t>(1, room/8);
                }
                if (opportunity) {
                    // The last-chance proof takes the remaining request; an
                    // early cheap attempt retains seven eighths for estimates.
                    const auto slice = inexpensive && empties>5 ? std::max<std::uint64_t>(1,room/8) : room;
                    if (!slice) return node_limit;
                    probe_limit = control.nodes + slice;
                }
                const auto status = prove(wdl_first, opportunity && !inexpensive ? control.deadline : until);
                const bool local_limit = status == node_limit && probe_limit &&
                                         (!control.limit || probe_limit < control.limit);
                probe_limit = control.limit;
                if (status == complete) return wdl_first ? prove(false, control.deadline) : complete;
                if (!local_limit && (status != timeout || direct)) return status;
                if (control.stop()) return control.status;
            }"""+s[end:]
    return s


def generated(kind):
    """Yield cases in recipe order. Snapshots from one trajectory are paired."""
    if kind in ("tuning", "holdout", "reserve"):
        for entry, pos in BENCH["load_cases"](kind, (), ()):
            if entry["stage"] == "late":
                yield entry["id"], pos
        return

    if kind == "standard-acceptance":
        seeds = range(2027082500, 2027082564)
    elif kind == "plain-confirm":
        seeds = range(2027071800, 2027071840)
    elif kind == "calibration":
        seeds = range(2027042000, 2027042064)
    elif kind == "validation-small":
        seeds = range(2027052300, 2027052312)
    elif kind == "fresh-small":
        seeds = range(2027020801, 2027020807)
    elif kind.startswith("confirm"):
        seeds = (2027010601, 2027010602)
    else:
        seeds = (2026120601, 2026120602)
    empty_counts = (14, 16, 18) if kind.endswith("boundary") else (7, 9)
    if kind in ("calibration", "validation-small", "plain-confirm", "standard-acceptance"):
        empty_counts = (7, 8, 9, 10)
    boards = ((Mode.NORMAL, (8, 8)), (Mode.NORMAL, (7, 9)), (Mode.CORNER_WALLS, (8, 8)))
    if kind == "plain-confirm":
        boards = boards[:2]
    elif kind == "standard-acceptance":
        boards = boards[:1]
    for group, (mode, size) in enumerate(boards):
        for victory in ((Victory.MOST,) if kind in ("plain-confirm", "standard-acceptance") else Victory):
            for seed in seeds:
                rule_offset = 2000 if kind in ("calibration", "validation-small") else 11
                trajectory = seed + 100 * group + (rule_offset if victory is Victory.LEAST else 0)
                rng = Random(trajectory)
                pos = initial_position(mode, *size, victory=victory)
                while (turn := resolve_turn(pos)).result is None:
                    empty = pos.stones.count(Cell.EMPTY) - pos.topology.wall_mask.count(1)
                    if empty in empty_counts:
                        yield f"{kind}-{group}-{victory}-{trajectory}-{empty}", pos
                    if empty <= min(empty_counts):
                        break
                    pos = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)[0]


def records(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def calibrate(args):
    """Fit log proof cost after the same root ordering used by the controller."""
    core = NativeExCore(args.library)
    dll = CDLL(str(args.library.resolve()))
    dll.exf_probe_mode(0)
    read = dll.exf_probe_trace
    read.argtypes = (POINTER(c_double), POINTER(c_int64))
    read.restype = c_int
    rows = records(args.output)
    seen = {r["case"] for r in rows}
    with args.output.open("a", buffering=1) as out:
        for case, pos in generated(args.cohort or "calibration"):
            if case in seen:
                continue
            turn = resolve_turn(pos).position
            empty = pos.stones.count(Cell.EMPTY) - pos.topology.wall_mask.count(1)
            status = core.search_midgame(pos, deadline=monotonic()+3, depth_limit=128, all_candidates=False,
                                         endgame_mode=1, on_snapshot=lambda *args: None)
            trace, total = (c_double * 64)(), c_int64()
            count = read(trace, total)
            nodes = int(trace[3]) if count and trace[7] == 0 and trace[1] == 0 else None
            row = {"case": case, "empty": empty, "rule": pos.victory.value, "status": status,
                   "legal": len(legal_moves(turn)), "replies": len(legal_moves(turn, opponent(turn.side_to_move))),
                   "proof_nodes": nodes}
            print(json.dumps(row), file=out)
            rows.append(row)
    groups = {}
    for row in rows:
        if row["proof_nodes"]:
            groups.setdefault((row["rule"], row["empty"]), []).append(row)
    if args.cohort:
        # Diagnose the frozen forecaster on a different trajectory cohort.
        intercept = {"most": (4.089, 4.950, 5.835, 6.822), "least": (4.407, 5.289, 6.272, 7.284)}
        samples = [row for items in groups.values() for row in items if 7 <= row["empty"] <= 10]
        costs = [exp(intercept[row["rule"]][row["empty"]-7] + .223*row["legal"] + .136*row["replies"] + .335)
                 for row in samples]
        stats = {"complete": len(samples), "within_upper": sum(r["proof_nodes"] <= c for r,c in zip(samples,costs))}
        for limit in (1000, 2000, 4000):
            stats[limit] = {"predicted_fit": sum(c <= limit for c in costs),
                            "false_fit": sum(c <= limit < r["proof_nodes"] for r,c in zip(samples,costs)),
                            "false_skip": sum(r["proof_nodes"] <= limit < c for r,c in zip(samples,costs))}
        print(json.dumps(stats))
        return
    centered = []
    means = {}
    for key, items in groups.items():
        inputs = [(r["legal"], r["replies"], log(r["proof_nodes"])) for r in items]
        means[key] = [mean(xs) for xs in zip(*inputs)]
        centered.extend([x-m for x, m in zip(row, means[key])] for row in inputs)
    xx = sum(x*x for x,y,z in centered)
    xy = sum(x*y for x,y,z in centered)
    yy = sum(y*y for x,y,z in centered)
    xz = sum(x*z for x,y,z in centered)
    yz = sum(y*z for x,y,z in centered)
    determinant = xx*yy-xy*xy
    a, b = (xz*yy-yz*xy)/determinant, (yz*xx-xz*xy)/determinant
    residuals = [z-a*x-b*y for x,y,z in centered]
    upper = quantiles(residuals, n=4)[2]
    print(json.dumps({"cases":len(rows),"complete":len(centered),"slope":[a,b],"upper":upper,
                      "intercepts":{f"{rule}-{e}": z-a*x-b*y for (rule,e),(x,y,z) in means.items()}}))


def truth(args):
    previous = records(args.output)
    expected_source = ("full-width-fixed-depth-pvs" if args.oracle_iterations else "baseline-dedicated-full-window"
                       if args.oracle_core else "domain-minimax")
    if any(row["source"] != expected_source or not row["case"].startswith(args.cohort + "-") for row in previous):
        raise ValueError("Oracle source or cohort differs from checkpoint")
    known = {row["case"] for row in previous}
    verifier = NativeExCore(args.oracle_core) if args.oracle_core else None
    deadline = monotonic() + args.limit_seconds
    for key, pos in generated(args.cohort):
        if key in known or (args.case and key not in args.case):
            continue
        if monotonic() >= deadline:
            break
        status = "complete"
        turn = resolve_turn(pos).position
        if verifier is None:
            scores = BENCH["reference_utilities"](pos)
            source = "domain-minimax"
        elif args.oracle_iterations:
            source = "full-width-fixed-depth-pvs"
            empties = pos.stones.count(Cell.EMPTY) - pos.topology.wall_mask.count(1)
            with patch("reversi_ex.ai.native_search.available_core", return_value=verifier):
                result = search_native_ex(pos, deadline=min(deadline, monotonic() + args.oracle_seconds),
                                          depth_limit=empties, fixed=True, scope=CandidateRange.ALL_CANDIDATES)
            if result and result.value_kind == "exact_disc_difference" and result.completeness == "exact":
                perspective = -1 if (pos.victory is Victory.LEAST) != bool(result.passed) else 1
                scores = {c.move: perspective * c.score for c in result.candidates}
            else:
                status, scores = "unresolved", {}
        else:
            scores = {}
            source = "baseline-dedicated-full-window"
            for move in legal_moves(turn):
                child = apply_move(turn, move.coordinate)[0]
                remaining = min(60, args.oracle_seconds, deadline - monotonic())
                if remaining <= 0:
                    status = "timeout"
                    break
                result = verifier.solve_exact(child, scoring="actual_discs", budget_ms=remaining * 1000)
                if result.status != "complete":
                    status = result.status
                    break
                scores[move.coordinate] = result.score * (1 if turn.victory is Victory.LEAST else -1)
        record = {"case": key, "hash": pos.position_hash, "source": source, "status": status,
                  "candidates": list(scores.items())}
        with args.output.open("a") as out:
            print(json.dumps(record), file=out)


class MeasuredCore(NativeExCore):
    """Time the actual ABI call, subtracting its synchronous Python callbacks."""

    def __init__(self, path):
        super().__init__(path)
        self.search_ms = 0.0
        self._call_controller = self._endgame
        self._endgame = self._timed_controller

    def _timed_controller(self, *args):
        # The C ABI takes a callback pointer followed by opaque user data.
        callback = args[-2]
        callback_seconds = 0.0

        @type(callback)
        def timed_callback(*items):
            nonlocal callback_seconds
            begin = monotonic()
            try:
                return callback(*items)
            finally:
                callback_seconds += monotonic() - begin

        begin = monotonic()
        try:
            return self._call_controller(*args[:-2], timed_callback, args[-1])
        finally:
            self.search_ms = 1000 * (monotonic() - begin - callback_seconds)


def sign(value):
    return (value > 0) - (value < 0)


def verify_proof(case, result, values, victory):
    if not values or not result or result.completeness != "exact":
        return
    perspective = -1 if result.passed else 1
    for candidate in result.candidates:
        utility = values[candidate.move]
        score = sign(utility) if candidate.scoring_id == "wdl" else (-utility if victory is Victory.LEAST else utility)
        if candidate.score != perspective * score:
            raise ValueError((case, "incorrect proof score", candidate, score))
    utility = values[result.candidates[0].move]
    best = max(values.values())
    if result.value_kind == "win_draw_loss":
        utility, best = sign(utility), sign(best)
    if utility != best:
        raise ValueError((case, "nonoptimal proof", utility, best))


def evaluate(core, pos, ms, limit, scope):
    history = []

    def receive(_completed, result):
        move = result.candidates[0].move if result.candidates else None
        history.append([result.depth, result.score, result.value_kind, move])

    with patch("reversi_ex.ai.native_search.available_core", return_value=core):
        cpu, start = process_time(), monotonic()
        deadline = start + ms / 1000
        core.search_ms = 0
        if limit:
            result = search_native_ex(pos, deadline=deadline, depth_limit=128, scope=CandidateRange(scope),
                                      node_limit=limit, on_checkpoint=receive)
        else:
            difficulty = "master" if ms in (3000, 6000, 10000) else "very_hard"
            profile = replace(resolve_profile("ex", difficulty), budget_ms=ms)
            result = search_ex(pos, profile, candidate_range=CandidateRange(scope), deadline=deadline,
                               on_checkpoint=receive)
        elapsed = 1000 * (monotonic() - start)
        cpu_ms = 1000 * (process_time() - cpu)
    return result, {"total_ms": elapsed, "cpu_ms": cpu_ms, "native_ms": core.search_ms, "history": history}


def run(args):
    core = MeasuredCore(args.library)
    dll = CDLL(str(args.library.resolve()))
    get_trace = getattr(dll, "exf_probe_trace", None)
    standard = getattr(dll, "exf_standard_policy", None) is not None
    if get_trace:
        get_trace.argtypes = (POINTER(c_double), POINTER(c_int64))
        get_trace.restype = c_int
        dll.exf_probe_mode.argtypes = (c_int,)
        dll.exf_probe_mode.restype = None
    oracles = {row["case"]: row for row in records(args.truth) if row["status"] == "complete"} if args.truth else {}
    receipt = {"binary": sha256(args.library.read_bytes()).hexdigest(), "cohort": args.cohort,
               "cases": sorted(args.case or ()), "limits": args.nodes, "modes": args.modes, "budgets": args.ms,
               "scopes": args.scope, "truth": sha256(args.truth.read_bytes()).hexdigest() if args.truth else None}
    previous = records(args.output)
    if previous and previous[0] != receipt:
        raise ValueError("Experiment differs from checkpoint")
    done = {row["id"] for row in previous[1:]}
    with args.output.open("a", buffering=1) as out:
        if not previous:
            print(json.dumps(receipt), file=out)
        for index, (case, pos) in enumerate(generated(args.cohort)):
            if args.case and case not in args.case:
                continue
            oracle = oracles.get(case)
            if oracle and oracle["hash"] != pos.position_hash:
                raise ValueError("Wrong oracle position")
            values = {tuple(move): utility for move, utility in oracle["candidates"]} if oracle else {}
            for ms, limit, scope in product(args.ms, args.nodes, args.scope):
                for mode in args.modes if index % 2 == 0 else reversed(args.modes):
                    key = f"{case}/{ms}/{limit}/{scope}/{mode}"
                    if key in done:
                        continue
                    if get_trace and mode in MODES:
                        dll.exf_probe_mode(MODES.index(mode))
                    elif mode != ("standard" if standard else "time") or get_trace:
                        raise ValueError("Policy does not match this library build")
                    result, timing = evaluate(core, pos, ms, limit, scope)
                    trace, total = (c_double * 64)(), c_int64()
                    count = get_trace(trace, total) if get_trace else 0
                    move = result.candidates[0].move if result and result.candidates else None
                    verify_proof(case, result, values, pos.victory)
                    record = {"id": key, "case": case, "rule": pos.victory.value, "move": move, "scope": scope,
                              "budget_ms": ms, "limit": limit, "policy": mode, "status": result.status if result else "absent",
                              "backend": result.backend if result else None, "kind": result.value_kind if result else None,
                              "depth": result.depth if result else None, "nodes": total.value if get_trace else None,
                              "loss": max(values.values()) - values[move] if move in values else None,
                              "missed_win": max(values.values()) > 0 >= values[move] if move in values else None,
                              "probes": [list(trace[8*i:8*i+8]) for i in range(count)], **timing}
                    print(json.dumps(record), file=out)


def verify_scope(args):
    """Replay matched native requests across the boundaries of the opt-in study."""
    implementations = (NativeExCore(args.oracle_core), NativeExCore(args.library))
    if getattr(CDLL(str(args.library.resolve())), "exf_standard_policy", None) is None:
        raise ValueError("Expected a build-standard library")
    boards = dict(generated("tuning"))
    standard = boards["tuning-standard-most-late-2"]
    base = dict(scope=CandidateRange.BEST_MOVE, depth_limit=128, node_limit=2000)
    controls = [(standard, {"node_limit": 0}), (standard, {"node_limit": 999}),
                (standard, {"node_limit": 4001}), (standard, {"scope": CandidateRange.ALL_CANDIDATES}),
                (standard, {"requested_scoring": "wdl"}), (standard, {"requested_scoring": "actual_discs"}),
                (standard, {"fixed": True, "depth_limit": 3}), (replace(standard, victory=Victory.LEAST), {}),
                (boards["tuning-rect-most-late-1"], {}), (initial_position(), {"depth_limit": 2})]
    def compare(pos, config):
        results = []
        for core in implementations:
            with patch("reversi_ex.ai.native_search.available_core", return_value=core):
                result = search_native_ex(pos, deadline=monotonic()+30, **(base | config))
            if not result or not result.candidates:
                raise AssertionError((pos.position_hash, config, result))
            results.append(result)
        return results

    for pos, config in controls:
        current, study = compare(pos, config)
        if current != study:
            raise AssertionError((pos.position_hash, config, current, study))
    same_time, study = compare(standard, {})
    if (same_time.candidates[0].move, study.candidates[0].move) != ((0, 1), (1, 7)):
        raise AssertionError((same_time, study))
    print(json.dumps({"excluded_scope_matches": len(controls), "known_regression_recovered": 1}))


def compare_studies(args):
    """Pair by root and bootstrap the trajectory sums of stone loss."""
    def load_rows(path):
        receipt, *rows = records(path)
        if receipt["cohort"] != "standard-acceptance" or len(receipt["modes"]) != 1:
            raise ValueError("Expected a single-policy standard-acceptance checkpoint")
        return {(r["case"], r["limit"]): r for r in rows}

    baseline = load_rows(args.baseline_results)
    study = load_rows(args.study_results)
    if baseline.keys() != study.keys() or len(study) != 256 * 3:
        raise ValueError("Incomplete paired acceptance checkpoints")
    for limit in (1000, 2000, 4000):
        totals = []
        for source in (baseline, study):
            rows = [r for (case, n), r in source.items() if n == limit]
            totals.append({"loss": sum(r["loss"] for r in rows), "missed_win": sum(r["missed_win"] for r in rows),
                           "proofs": sum(r["kind"] in ("win_draw_loss", "exact_disc_difference") for r in rows)})
        delta = {}
        for key, r in study.items():
            if key[1] == limit:
                game = r["case"].rsplit("-", 1)[0]
                delta[game] = delta.get(game, 0) + (r["loss"] - baseline[key]["loss"])
        rng = Random(20270719)
        values = list(delta.values())
        samples = sorted(mean(rng.choices(values, k=len(values))) for _ in range(10000))
        print(json.dumps({"node_limit": limit, "current": totals[0], "study": totals[1],
                          "games": len(values), "mean_delta": mean(values), "ci95": [samples[249], samples[9749]]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("build", "build-standard", "truth", "run", "calibrate", "verify-scope", "compare"))
    parser.add_argument("--library", type=Path)
    parser.add_argument("--cohort", choices=("tuning", "holdout", "reserve", "screen-small", "confirm-small",
                                             "fresh-small", "validation-small", "plain-confirm", "standard-acceptance", "screen-boundary", "confirm-boundary"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline-results", type=Path)
    parser.add_argument("--study-results", type=Path)
    parser.add_argument("--truth", type=Path)
    parser.add_argument("--oracle-core", type=Path)
    parser.add_argument("--oracle-iterations", action="store_true")
    parser.add_argument("--oracle-seconds", type=float, default=5)
    parser.add_argument("--limit-seconds", type=float, default=300)
    parser.add_argument("--case", action="append")
    parser.add_argument("--ms", type=int, nargs="+", default=[2400])
    parser.add_argument("--nodes", type=int, nargs="+", default=[2000])
    parser.add_argument("--scope", nargs="+", choices=tuple(CandidateRange), default=list(CandidateRange))
    parser.add_argument("--modes", nargs="+", choices=(*MODES, "standard"), default=list(MODES))
    args = parser.parse_args()
    if args.operation == "compare":
        if not args.baseline_results or not args.study_results:
            parser.error("--baseline-results and --study-results are required")
        compare_studies(args)
        return
    if args.operation != "verify-scope" and not args.output:
        parser.error("--output is required")
    if args.operation in ("build", "build-standard"):
        build(args.output, standard=args.operation == "build-standard")
    elif args.operation == "calibrate":
        if not args.library:
            parser.error("--library is required for calibration")
        calibrate(args)
    elif args.operation == "verify-scope":
        if not args.library or not args.oracle_core:
            parser.error("--library and --oracle-core are required for verify-scope")
        verify_scope(args)
    elif args.oracle_iterations and not args.oracle_core:
        parser.error("--oracle-iterations requires --oracle-core")
    elif not args.cohort:
        parser.error("--cohort is required for truth/run")
    elif args.operation == "truth":
        truth(args)
    elif not args.library:
        parser.error("--library is required for run")
    else:
        run(args)


if __name__ == "__main__":
    main()
