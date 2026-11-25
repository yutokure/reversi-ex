"""Run the preregistered EXAI fixture, search and paired game comparisons."""

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from functools import cache
from hashlib import sha256
from importlib import import_module, util
import json
from math import log, sqrt
from os import environ
from pathlib import Path
import platform
from statistics import mean, median
from subprocess import check_output, run
from tempfile import TemporaryDirectory
import sys
from time import perf_counter, process_time, sleep
from unittest.mock import patch

try:
    import resource
except ImportError:
    resource = None

from reversi_ex.ai import native, profiles as candidate_profiles, search
from reversi_ex.ai.bitboard import _GEOMETRIES, _GEOMETRY_LOCK
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Mode, Victory, apply_move, count_discs, initial_position,
    legal_moves, opponent, resolve_turn,
)
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board

BASELINE_COMMIT = "aa21c58a5c8400e0c0bfbc55d1e3dc40d9dc2884"
V3_BASELINE_COMMIT = "357adda9761c682a9c930e4b254d8c5e294a0d00"
PR3_BASELINE_COMMIT = "e46ca5dbd03b69000bd31b55f52166fadb710a46"
V6_BASELINE_COMMIT = "d1f9bbced4d4af8b587a6e43c43c58df0bfb53be"
BASELINE_COMMITS = {"v6": V6_BASELINE_COMMIT, "legacy": BASELINE_COMMIT, "v3": V3_BASELINE_COMMIT, "pr3": PR3_BASELINE_COMMIT}
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "exai"
LEVELS = ("hard", "very_hard", "master")
FIXED_BUDGET_MS = 30_000
GAME_LIMIT_SECONDS = 600
PAIR_COUNT = 2
PAIR_COMPARISONS = (
    ("new:very_hard", "old:very_hard"),
    ("new:master", "old:master"),
    ("new:very_hard", "new:hard"),
    ("new:master", "new:very_hard"),
)
NATIVE_COMPARISONS = (("new:very_hard", "native:normal"), ("new:master", "native:normal"))


@dataclass(frozen=True)
class SearchControls:
    evaluation_version: int | None = None
    experiment: object | None = None
    fixed_depth: int | None = None
    node_limit: int | None = None
    native_v6: bool = False
    baseline_evaluation: int | None = None
    baseline_experiment: bool = False
    node_controller: str | None = None


def _candidate_profile(level, *, native_v6=False):
    profile = resolve_profile("ex", level)
    return candidate_profiles.set_native_ex(profile) if native_v6 else profile


def emit(kind, **data):
    print(json.dumps({"kind": kind, **data}, separators=(",", ":"), sort_keys=True), flush=True)


def coordinates(text):
    x = 0
    for index, char in enumerate(text):
        if char.isdigit():
            return x - 1, int(text[index:]) - 1
        x = x * 26 + ord(char) - ord("A") + 1
    raise ValueError(f"Invalid fixture move: {text}")


def notation(move):
    x, y = move
    prefix = chr(64 + x // 26) if x >= 26 else ""
    return prefix + chr(65 + x % 26) + str(y + 1)


def load_case(data):
    victory = Victory(data["victory"])
    position = parse_legacy_board(
        "\n".join(data["rows"]), side_to_move=Cell[data["turn"].upper()], victory=victory,
    )
    bounds = MODE_DEFINITIONS[Mode(data["mode"])]
    topology = position.topology
    bounds.validate_dimensions(topology.width, topology.height)
    bounds.select_victory(victory)
    terrain_hash = sha256(bytes((topology.width, topology.height)) + topology.wall_mask).hexdigest()
    if position.position_hash != data["position_hash"] or terrain_hash != data["terrain_sha256"]:
        raise ValueError(f"Fixture hash does not match {data['id']}")
    if data["origin"] == "legal_prefix":
        start_rows = data.get("start_rows")
        replayed = (parse_legacy_board("\n".join(start_rows), victory=victory) if start_rows else
                    initial_position(Mode(data["mode"]), topology.width, topology.height, victory=victory))
        for move in data["placements"]:
            replayed = apply_move(resolve_turn(replayed).position, coordinates(move))[0]
        if replayed != position:
            raise ValueError(f"Recorded moves do not reach {data['id']}")
    if "passed" in data or "winner" in data:
        resolution = resolve_turn(position)
        passed = resolution.passed.name.lower() if resolution.passed is not None else None
        if data["passed"] != passed:
            raise ValueError(f"Reference pass changed for {data['id']}")
        if "winner" in data:
            assert resolution.result is not None, data["id"]
            winner = resolution.result.winner
            if data["winner"] != (winner.name.lower() if winner is not None else None):
                raise ValueError(f"Reference winner changed for {data['id']}")
    return position


def load_cases(split, groups, rules):
    path = FIXTURES / ("standard-9-empty.json" if split == "regression" else split + ".json")
    if split == "exrr-final":
        from exrr_cohort import final_openings

        records = final_openings(FIXTURES)
    else:
        records = json.loads(path.read_text(encoding="utf-8"))
    if split == "regression":
        records = [records, *json.loads((FIXTURES / "rule-cases.json").read_text(encoding="utf-8"))]
    return [(record, load_case(record)) for record in records
            if (not groups or record["group"] in groups)
            and (not rules or record["victory"] in rules)]


def validate_splits():
    seen = {}
    for split in ("tuning", "holdout", "reserve"):
        for item, position in load_cases(split, (), ()):
            rows = tuple(item["rows"])
            transposed = tuple("".join(column) for column in zip(*rows))
            orbit = min(
                tuple(row[::-1] for row in orient) if mirror else orient
                for grid in (rows, transposed) for orient in (grid, grid[::-1])
                for mirror in (False, True)
            )
            key = orbit, position.victory, position.side_to_move
            prior = seen.setdefault(key, split)
            if prior != split:
                raise ValueError(f"Symmetry leaks between {prior} and {split}: {item['id']}")


def reference_utilities(position):
    """Full-width rule-oracle minimax, ranked for the normalized mover."""
    @cache
    def value(board):
        moves = legal_moves(board)
        if moves:
            return max(-value(apply_move(board, move.coordinate)[0]) for move in moves)
        passed = board.with_turn(opponent(board.side_to_move))
        if legal_moves(passed):
            return -value(passed)
        counts = count_discs(board)
        sign = 1 if (board.side_to_move is Cell.BLACK) == (board.victory is Victory.MOST) else -1
        return sign * (counts.black - counts.white)

    current = resolve_turn(position).position
    result = {move.coordinate: -value(apply_move(current, move.coordinate)[0])
              for move in legal_moves(current)}
    value.cache_clear()
    return result


class Baseline:
    """Load the pinned search and domain with their own Python module identities."""

    def __init__(self, checkout, commit=BASELINE_COMMIT):
        checkout = checkout.resolve()
        self.commit = commit
        self.modern = commit in (V3_BASELINE_COMMIT, PR3_BASELINE_COMMIT, V6_BASELINE_COMMIT)
        directory = checkout / "src" / "reversi_ex"
        filenames = ["__init__.py", "ai/search.py", "ai/result.py", "ai/profiles.py",
                     "domain/__init__.py", "domain/board.py", "domain/modes.py", "domain/rules.py"]
        if self.modern:
            filenames.extend(("ai/bitboard.py", "ai/evaluation.py", "ai/runtime.py", "ai/worker.py"))
        if commit in (PR3_BASELINE_COMMIT, V6_BASELINE_COMMIT):
            filenames.extend(("ai/_learned_v4.py", "ai/ex_core.py"))
        if commit == V6_BASELINE_COMMIT:
            filenames.extend(("ai/native_search.py", "ai/pattern_v6.py"))
        for filename in filenames:
            contents = check_output(["git", "-C", str(ROOT), "show", f"{commit}:src/reversi_ex/{filename}"])
            if (directory / filename).read_bytes() != contents:
                raise ValueError(f"Baseline {filename} differs from {commit}")
        namespace = "reversi_ex_baseline_" + commit[:12]
        schema = util.spec_from_file_location(namespace, directory / "__init__.py",
                                              submodule_search_locations=[str(directory)])
        package = util.module_from_spec(schema)
        sys.modules[namespace] = package
        schema.loader.exec_module(package)
        self.search = import_module(namespace + ".ai.search")
        self.profile = import_module(namespace + ".ai.profiles")
        self.board = import_module(namespace + ".domain.board")
        self.bitboard = import_module(namespace + ".ai.bitboard") if self.modern else None

        self.core_sha256 = None
        if commit == V6_BASELINE_COMMIT:
            # Build from Git objects so the baseline can never inherit today's
            # working tree or REVERSI_EX_NATIVE_CORE override.
            self._build = TemporaryDirectory(prefix="exrr-baseline-")
            build = Path(self._build.name)
            for name in ("ex_core.cpp", "midgame.inl", "evaluation_v3.inl"):
                (build / name).write_bytes(check_output([
                    "git", "-C", str(ROOT), "show", f"{commit}:native/ex_core/{name}",
                ]))
            library = build / "baseline.so"
            run(["g++", "-std=c++20", "-O3", "-fPIC", "-shared", "-fvisibility=hidden",
                 str(build / "ex_core.cpp"), "-o", str(library)], check=True)
            core = import_module(namespace + ".ai.ex_core").NativeExCore(library)
            import_module(namespace + ".ai.native_search").available_core = lambda: core
            self.core_sha256 = sha256(library.read_bytes()).hexdigest()

    def convert(self, position):
        topology = position.topology
        board_type = self.board
        return board_type.Position(
            board_type.BoardTopology(topology.width, topology.height, topology.wall_mask),
            position.stones, board_type.Cell(position.side_to_move), board_type.Victory(position.victory),
        )

    @contextmanager
    def trace(self):
        """Collect old counters on a separate pass from the timed comparisons."""
        original = self.search._Search
        stats = {}
        traces = []

        class MeasuredTable(dict):
            hits = 0

            def get(self, key):
                entry = super().get(key)
                self.hits += entry is not None
                return entry

        class MeasuredSearch(original):
            nodes = 0

            def __init__(self, *args, **kwargs):
                started = perf_counter()
                super().__init__(*args, **kwargs)
                stats["preprocess_ms"] = round(1000 * (perf_counter() - started), 3)
                self.table = MeasuredTable()
                traces.append(self)

            def negamax(self, *args, **kwargs):
                self.nodes += 1
                return super().negamax(*args, **kwargs)

        self.search._Search = MeasuredSearch
        try:
            yield stats
        finally:
            self.search._Search = original
            if traces:
                trace = traces[0]
                # Approximate uniquely owned objects, excluding interned bounds and Color.
                size = sys.getsizeof(trace.table)
                retained = set()
                for key, entry in trace.table.items():
                    for obj in (key, key[0], entry, entry.line, entry.line.pv, *entry.line.pv):
                        if id(obj) not in retained:
                            size += sys.getsizeof(obj)
                            retained.add(id(obj))
                stats.update(nodes=trace.nodes, tt_entries=len(trace.table), tt_hits=trace.table.hits,
                             tt_bytes=size, tt_replacements=0)


class PreparedNative:
    def __init__(self, path, setup_seconds, *, linux_avx2=False):
        self.bridge = native.NativeBridge(path)
        self.profile = resolve_profile("egaroucid", "normal")
        self.setup_seconds = setup_seconds
        self.avx2_directory = path.resolve().parent if linux_avx2 else None
        self.preparations = 0
        self.prepare_ms = 0.0
        self.error = self.ensure_ready()
        self.asset_id = self.bridge.asset_id(self.profile)

    def cpu_check(self):
        if self.avx2_directory is None:
            return nullcontext()
        configured_probe = native._probe_avx2

        def probe(directory, *args, **kwargs):
            return directory.resolve() == self.avx2_directory or configured_probe(directory, *args, **kwargs)

        return patch.object(native, "_probe_avx2", probe)

    def ensure_ready(self, stop_at=None):
        if self.bridge.ready_for(self.profile):
            return None
        started = perf_counter()
        remaining = stop_at - started if stop_at is not None else self.setup_seconds
        if remaining <= 0:
            return "comparison_timeout"
        with self.cpu_check(), patch.object(native, "_STARTUP_TIMEOUT", min(self.setup_seconds, remaining)):
            error = self.bridge.warm(self.profile, lambda: False)
        self.preparations += 1
        self.prepare_ms += 1000 * (perf_counter() - started)
        return error

    def close(self):
        self.bridge.close()


@contextmanager
def search_limits(module, limit, *, native_v6=False, align_iterations=False, node_controller=None, observed=None):
    reached = False
    if limit is None and not align_iterations:
        yield lambda: reached
        return
    python_limit = nullcontext()
    if limit is not None:
        original = module._Search.check_stop

        def check_stop(instance):
            nonlocal reached
            original(instance)
            if instance.nodes >= limit:
                reached = True
                raise module._SearchStopped("timeout")

        python_limit = patch.object(module._Search, "check_stop", check_stop)

    with python_limit:
        if not native_v6:
            yield lambda: reached
            return

        NativeExCore = import_module(module.__package__ + ".ex_core").NativeExCore
        native_search = NativeExCore.search_midgame

        def capped_native(*args, **kwargs):
            nonlocal reached
            if limit is not None:
                kwargs["node_limit"] = limit
                # A time-based proof forecast estimates an entirely different
                # resource from the remaining visit count. The frozen baseline
                # has no controller argument and only supports full iterations.
                if node_controller == "iterations" and "endgame_mode" in kwargs:
                    kwargs["endgame_mode"] = 0
                if observed is not None:
                    modes = ("iterations", "adaptive", "margin", "wdl")
                    observed["native_node_controller"] = modes[kwargs.get("endgame_mode", 0)]
            if align_iterations:
                # Python's fixed-depth entry searches every depth up to the cap.
                kwargs["fixed"] = False
            reply = native_search(*args, **kwargs)
            reached = reply == "node_limit"
            return reply

        with patch.object(NativeExCore, "search_midgame", capped_native):
            yield lambda: reached


def measure(side, level, position, baseline, egaroucid=None, *, depth=None, purpose=CandidateRange.BEST_MOVE,
            evaluation_version=None, diagnostics=True, stop_at=None, budget_override=None,
            controls=SearchControls(), baseline_evaluator=None):
    checkpoint_ms = []
    depth = depth or controls.fixed_depth
    default_native_nodes = (controls.node_limit is not None and side == "new" and controls.experiment is None
                            and (evaluation_version or controls.evaluation_version) in (None, 3)
                            and resolve_profile("ex", level).engine_version == candidate_profiles.EX_NATIVE_VERSION)
    native_candidate = level in ("very_hard", "master") and (
        side == "new" and (controls.native_v6 or default_native_nodes)
        or side == "old" and baseline.commit == V6_BASELINE_COMMIT
    )
    if controls.node_limit is not None and not native_candidate:
        depth = depth or 128
    metrics = module = None

    def checkpoint(completed_at, _result):
        checkpoint_ms.append(round(1000 * (completed_at - started), 3))

    def stopped():
        return perf_counter() >= stop_at

    cancel = stopped if stop_at is not None else None
    if side == "old":
        board = baseline.convert(position)
        profile = baseline.profile.resolve_profile("ex", level)
        if controls.baseline_experiment:
            profile = baseline.profile.set_ex_experiment(profile, True)
        module = baseline.search
        searcher = module.search_ex
        kwargs = {"cancelled": cancel, "on_checkpoint": checkpoint}
        if baseline.modern:
            with baseline.bitboard._GEOMETRY_LOCK:
                baseline.bitboard._GEOMETRIES.clear()
            metrics = module.SearchMetrics() if diagnostics or controls.node_limit is not None else None
            kwargs.update(candidate_range=purpose.value, metrics=metrics, fixed_depth=depth,
                          evaluation_version=controls.baseline_evaluation or baseline_evaluator)
            if depth is not None or controls.node_limit is not None:
                profile = replace(profile, budget_ms=FIXED_BUDGET_MS)
        elif depth is not None:
            profile = replace(profile, level=depth, budget_ms=FIXED_BUDGET_MS)
    elif side == "new":
        board = position
        profile = _candidate_profile(level, native_v6=controls.native_v6)
        searcher = search.search_ex
        module = search
        metrics = search.SearchMetrics() if diagnostics or controls.node_limit is not None else None
        # Compare cold direct search separately from resident product latency.
        with _GEOMETRY_LOCK:
            _GEOMETRIES.clear()
        kwargs = {"cancelled": cancel, "on_checkpoint": checkpoint, "candidate_range": purpose,
                  "metrics": metrics, "evaluation_version": evaluation_version or controls.evaluation_version}
        if controls.experiment is not None:
            kwargs["experiment"] = controls.experiment
        if depth is not None:
            profile = replace(profile, budget_ms=FIXED_BUDGET_MS)
            kwargs["fixed_depth"] = depth
        elif controls.node_limit is not None:
            profile = replace(profile, budget_ms=FIXED_BUDGET_MS)
    elif side == "native" and egaroucid is not None:
        board = position
        profile = egaroucid.profile
        searcher = native.search_native
        kwargs = {"cancelled": cancel, "bridge": egaroucid.bridge}
    else:
        raise ValueError(f"Unknown or unavailable comparator: {side}")

    if budget_override is not None:
        profile = replace(profile, budget_ms=budget_override)
    observed = {}
    with (egaroucid.cpu_check() if side == "native" else nullcontext(),
          search_limits(module, controls.node_limit, native_v6=native_candidate,
                        node_controller=controls.node_controller, observed=observed,
                        align_iterations=native_candidate and depth is not None) as limit_reached):
        cpu_started = process_time()
        started = perf_counter()
        result = searcher(board, profile, **kwargs)
        elapsed_ms = round(1000 * (perf_counter() - started), 3)
        process_cpu_ms = round(1000 * (process_time() - cpu_started), 3)
    applied = result.candidates[0] if result.candidates else None
    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss if resource is not None else None
    if peak_rss is not None and sys.platform != "darwin":
        peak_rss *= 1024
    measurement = {
        **observed,
        "ms": elapsed_ms, "budget_ms": profile.budget_ms, "depth": result.depth, "status": result.status,
        "engine_version": profile.engine_version,
        "move": notation(applied.move) if applied is not None else None, "score": result.score,
        "value_kind": result.value_kind, "scoring_id": result.scoring_id, "proven": result.completeness,
        "bound": result.bound, "legal_moves": len(legal_moves(resolve_turn(position).position)),
        "candidate_range": str(getattr(result, "candidate_range", None) or
                               (CandidateRange.ALL_CANDIDATES if side == "old" else "native")),
        "fallback": result.source == "fallback",
        "backend_fallback": getattr(result, "backend", None) == "ex-python-fallback",
        "asset_id": getattr(result, "asset_id", None),
        "backend": getattr(result, "backend", None),
        "process_cpu_ms": process_cpu_ms if side != "native" else None,
        "runner_peak_rss_bytes": peak_rss,
        "node_limit": controls.node_limit, "node_limit_reached": limit_reached(),
        "termination_reason": getattr(result, "termination_reason", None),
        "budget_overrun_ms": max(0, round(elapsed_ms - profile.budget_ms, 3)),
        "first_checkpoint_ms": checkpoint_ms[0] if checkpoint_ms else None,
        "last_checkpoint_ms": checkpoint_ms[-1] if checkpoint_ms else None,
    }
    if metrics is not None:
        measurement.update(asdict(metrics))
        if native_candidate and not measurement["backend_fallback"]:
            measurement["node_count_scope"] = "completed_checkpoint"
        measurement["nps"] = round(1000 * metrics.nodes / elapsed_ms) if elapsed_ms > 0 else None
    return result, measurement


def reference(cases):
    for item, position in cases:
        if item["stage"] != "late":
            continue
        scores = {notation(move): value for move, value in reference_utilities(position).items()}
        if "exact_utility" in item and item["exact_utility"] != scores:
            raise ValueError(f"Reference utility changed for {item['id']}")
        emit("reference", case=item["id"], scores=scores)


def quality(cases, baseline, *, tune=False, levels=LEVELS, controls=SearchControls()):
    totals = {}
    for item, position in cases:
        if item["stage"] != "late":
            continue
        utilities = reference_utilities(position)
        if not utilities:
            continue
        attainable = max(utilities.values())
        exact_scores = {notation(move): utility for move, utility in utilities.items()}
        for level in ("very_hard",) if tune else levels:
            evaluations = (
                (("new", 2), ("new", controls.evaluation_version or 3)) if tune
                else (("old", None), ("new", controls.evaluation_version))
            )
            for side, evaluator in evaluations:
                result, data = measure(side, level, position, baseline,
                                       depth=(controls.fixed_depth or 3) if tune else None,
                                       evaluation_version=evaluator, controls=controls)
                actual = utilities[result.candidates[0].move] if result.candidates else None
                # Negate on a root pass and convert least-rule utility back to actual margin.
                turn_sign = -1 if result.passed is not None else 1
                disc_sign = turn_sign * (-1 if position.victory is Victory.LEAST else 1)
                if result.value_kind == "exact_disc_difference":
                    if actual != attainable or result.score != disc_sign * attainable:
                        raise ValueError(f"Invalid exact certification at {item['id']}: {data}")
                if result.value_kind in ("wdl", "exact_wdl", "win_draw_loss"):
                    expected_wdl = (attainable > 0) - (attainable < 0)
                    if (actual is None or (actual > 0) - (actual < 0) != expected_wdl
                            or result.score != turn_sign * expected_wdl):
                        raise ValueError(f"Invalid WDL certification at {item['id']}: {data}")
                if baseline.modern or side == "new":
                    for candidate in result.candidates:
                        pv = candidate.pv
                        if pv and pv[0] != candidate.move:
                            raise ValueError(f"PV does not start at the candidate in {item['id']}: {data}")
                        cursor = position
                        for move in pv:
                            resolution = resolve_turn(cursor)
                            if resolution.result is not None:
                                raise ValueError(f"PV continues after terminal position in {item['id']}: {data}")
                            cursor = apply_move(resolution.position, move)[0]
                        if getattr(candidate, "value_kind", None) == "exact_disc_difference":
                            if candidate.score != disc_sign * utilities[candidate.move]:
                                raise ValueError(f"Invalid candidate margin certification in {item['id']}: {data}")
                regret = None if actual is None else attainable - actual
                best_move = actual == attainable
                missed_win = attainable > 0 and (actual is None or actual <= 0)
                emit("quality", case=item["id"], group=item["group"], rule=item["victory"],
                     mode=item["mode"], side=side, level=level, exact_scores=exact_scores, regret=regret,
                     best_move=best_move, missed_win=missed_win, evaluator=evaluator, **data)
                key = (item["group"], item["victory"], side, level, evaluator)
                totals.setdefault(key, []).append((regret, best_move, missed_win, data["fallback"], data["status"]))
    for (group, rule, side, level, evaluator), rows in totals.items():
        regret, best_moves, missed_wins, fallback, statuses = zip(*rows)
        emit("quality_total", group=group, rule=rule, side=side, level=level, evaluator=evaluator,
             cases=len(rows), regret=sum(regret) if all(value is not None for value in regret) else None,
             best_moves=sum(best_moves), missed_wins=sum(missed_wins), fallback=sum(fallback),
             unscored=sum(value is None for value in regret),
             statuses={status: statuses.count(status) for status in sorted(set(statuses))})


def fixed_performance(item, position, baseline, label, controls):
    depth = controls.fixed_depth or item["fixed_depth"]
    baseline_version = 3 if baseline.modern else 2
    runs = ((side, purpose) for side, purposes in (
        ("old", tuple(CandidateRange) if baseline.modern else (CandidateRange.ALL_CANDIDATES,)),
        ("new", tuple(CandidateRange)),
    ) for purpose in purposes)

    def normalized_scale(result, scale):
        if controls.native_v6 and getattr(result, "asset_id", None) == "ex-v6-native-v3-1":
            # The v3 native port has the same arithmetic under a new scoring ID.
            return scale.replace("ex_pt_v6_", "ex_pt_v3_", 1)
        return scale

    expected = {}
    for side, purpose in runs:
        samples = []
        for _ in range(3):
            result, data = measure(side, "very_hard", position, baseline, depth=depth, purpose=purpose,
                                   evaluation_version=controls.evaluation_version or baseline_version,
                                   diagnostics=False, controls=controls, baseline_evaluator=baseline_version)
            samples.append(data["ms"])
        if side == "old" and not baseline.modern:
            with baseline.trace() as trace:
                measure(side, "very_hard", position, baseline, depth=depth, diagnostics=False)
            data.update(trace)
        else:
            _, counters = measure(side, "very_hard", position, baseline, depth=depth, purpose=purpose,
                                  evaluation_version=controls.evaluation_version or baseline_version,
                                  controls=controls, baseline_evaluator=baseline_version)
            data.update((key, counters.get(key)) for key in asdict(search.SearchMetrics()))
        time_median = median(samples)
        data["nps"] = round(1000 * data["nodes"] / time_median) if data.get("nodes") and time_median > 0 else None
        same_value = None
        if result.depth == depth:
            observed = result.score, normalized_scale(result, result.scoring_id)
            values = {
                candidate.move: (
                    candidate.score, normalized_scale(result, getattr(candidate, "scoring_id", None) or result.scoring_id),
                )
                for candidate in result.candidates
            }
            if side == "old":
                expected[purpose] = observed, values
            earlier = expected.get(purpose, expected.get(CandidateRange.ALL_CANDIDATES))
            if earlier is not None and earlier[0][1] == observed[1]:
                same_value = observed == earlier[0]
                if purpose is CandidateRange.ALL_CANDIDATES:
                    data["same_candidates"] = values == earlier[1]
        emit("fixed", **label, side=side, level="very_hard", requested_depth=depth,
             samples_ms=samples, median_ms=time_median, same_value=same_value, **data)


def performance(cases, baseline, *, timed, fixed, levels, controls):
    for item, position in cases:
        if item["stage"] != "mid":
            continue
        label = {"case": item["id"], "group": item["group"], "rule": item["victory"], "mode": item["mode"]}
        if fixed:
            fixed_performance(item, position, baseline, label, controls)
        if timed:
            for level in levels:
                for side in ("old", "new"):
                    _, data = measure(side, level, position, baseline, controls=controls)
                    mode = "nodes" if controls.node_limit is not None else "timed"
                    emit(mode, **label, side=side, level=level, **data)


def game(position, players, baseline, egaroucid, stop_at, *, budget_ms=None, controls=SearchControls()):
    counters = {
        player: {"fallback": 0, "backend_fallback": 0, "timeout": 0, "overrun": 0, "peak_overrun_ms": 0.0,
                 "backends": {}}
        for player in players.values()
    }
    placements = 0
    for _ in range(position.stones.count(Cell.EMPTY) + 1):
        if perf_counter() >= stop_at:
            return None, counters, placements, "comparison_timeout"
        turn = resolve_turn(position)
        if turn.result is not None:
            return turn.result, counters, placements, None
        current = turn.position
        player = players[current.side_to_move]
        side, level = player.split(":")
        player_controls = controls
        if side == "new" and level not in ("very_hard", "master"):
            # Product experiments only apply to these upper EX profiles.
            player_controls = replace(controls, evaluation_version=None, experiment=None, native_v6=False)
        if side == "native":
            # A previous timed job can close its process while retaining a good reply.
            # As in the supervisor, rewarm before beginning the next thought budget.
            error = egaroucid.ensure_ready(stop_at)
            if error is not None:
                return None, counters, placements, error
        try:
            result, data = measure(side, level, current, baseline, egaroucid, diagnostics=False,
                                   stop_at=stop_at, budget_override=budget_ms, controls=player_controls)
        except (OSError, RuntimeError, ValueError) as exc:
            return None, counters, placements, f"search_exception:{type(exc).__name__}:{exc}"
        stats = counters[player]
        stats["fallback"] += data["fallback"]
        stats["backend_fallback"] += data["backend_fallback"]
        backend = data["backend"] or ("egaroucid-bridge" if side == "native" else "ex-python")
        stats["backends"][backend] = stats["backends"].get(backend, 0) + 1
        stats["timeout"] += data["status"] == "timeout"
        stats["overrun"] += data["budget_overrun_ms"] > 0
        stats["peak_overrun_ms"] = max(stats["peak_overrun_ms"], data["budget_overrun_ms"])
        if not result.candidates:
            reason = "comparison_timeout" if perf_counter() >= stop_at else result.status
            return None, counters, placements, reason
        if perf_counter() >= stop_at:
            return None, counters, placements, "comparison_timeout"
        try:
            position = apply_move(current, result.candidates[0].move)[0]
        except ValueError as exc:
            return None, counters, placements, f"illegal_move:{exc}"
        placements += 1
    raise AssertionError("A placement must reduce the number of empty cells.")


def _game_key(run_id, metadata, case, color):
    fields = {"run": run_id, **metadata, "case": case, "color": color}
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def paired_games(cases, baseline, egaroucid, options, controls, run_id):
    starts = {}
    for item, position in cases:
        if item["stage"] == options.game_stage:
            starts.setdefault((item["group"], item["victory"]), []).append((item, position))
    if not starts:
        raise ValueError(f"The requested selection has no {options.game_stage} game starts.")
    checkpoint = options.checkpoint
    completed_games = read_json(checkpoint) if checkpoint is not None and checkpoint.exists() else {}
    for (group, victory), pair_starts in starts.items():
        matches = [(a, b, None) for a, b in PAIR_COMPARISONS]
        if group in ("standard", "standard-mid") and victory == "most":
            matches += [(a, b, budget) for a, b in NATIVE_COMPARISONS for budget in (None, 400)]
        if options.equal_ms is not None:
            matches.extend((a, b, options.equal_ms) for a, b, budget in tuple(matches) if budget is None)
        available = min(len(pair_starts), options.pair_count)
        for challenger, opponent_player, equal_ms in dict.fromkeys(matches):
            comparison = f"{challenger}/{opponent_player}"
            if options.comparison and comparison not in options.comparison:
                continue
            if ((options.settings == "product" and equal_ms is not None)
                    or (options.settings == "equal" and equal_ms is None)):
                continue
            setting = "product" if equal_ms is None else f"equal_{equal_ms}ms"
            metadata = {"group": group, "rule": victory, "comparison": comparison, "setting": setting}
            if opponent_player.startswith("native:") and (egaroucid is None or egaroucid.error):
                emit("match_unmeasured", **metadata,
                     reason=egaroucid.error if egaroucid is not None else "bridge_not_supplied",
                     requested_pairs=options.pair_count, available_pairs=available,
                     incomplete_pairs=options.pair_count)
                continue
            started = perf_counter()
            stop_at = started + options.game_seconds
            pairs = []
            failure = None
            scores_with_unpaired = []
            attempted = 0
            for item, position in pair_starts[:available]:
                pair = []
                for color in (Cell.BLACK, Cell.WHITE):
                    fields = {**metadata, "case": item["id"], "color": color.name.lower()}
                    key = _game_key(run_id, metadata, item["id"], color.name.lower())
                    saved = completed_games.get(key)
                    if saved is not None:
                        emit("game", **fields, **saved, resumed=True)
                        pair.append(saved["score"])
                        attempted += 1
                        continue
                    if perf_counter() >= stop_at:
                        failure = "comparison_timeout"
                        continue
                    attempted += 1
                    players = {color: challenger, opponent(color): opponent_player}
                    prepared = egaroucid if opponent_player.startswith("native:") else None
                    before = (prepared.preparations, prepared.prepare_ms) if prepared is not None else (0, 0)
                    result, counters, count, error = game(
                        position, players, baseline, egaroucid, stop_at, budget_ms=equal_ms, controls=controls,
                    )
                    details = {"moves": count, "fallback": {p: c["fallback"] for p, c in counters.items()},
                               "search": counters}
                    if prepared is not None:
                        details.update(native_rewarms=prepared.preparations - before[0],
                                       native_rewarm_ms=round(prepared.prepare_ms - before[1], 3))
                    if result is None:
                        failure = error
                        emit("game_incomplete", **fields, reason=failure, **details)
                        continue
                    score = 0.5 if result.winner is None else float(result.winner is color)
                    details.update(score=score, black=result.counts.black, white=result.counts.white)
                    emit("game", **fields, **details, resumed=False)
                    if checkpoint is not None:
                        completed_games[key] = details
                        write_json(checkpoint, completed_games)
                    pair.append(score)
                scores_with_unpaired.extend(pair)
                if len(pair) == 2:
                    pairs.append(pair)
            score_rate = mean(mean(pair) for pair in pairs) if pairs else None
            radius = sqrt(log(40) / (2 * len(pairs))) if pairs else None
            interval = None if radius is None else [max(0, score_rate - radius), min(1, score_rate + radius)]
            scores = [score for pair in pairs for score in pair]
            emit("match", **metadata, won=scores.count(1), drawn=scores.count(0.5), lost=scores.count(0),
                 pairs=len(pairs), incomplete_pairs=options.pair_count - len(pairs), rate=score_rate,
                 requested_pairs=options.pair_count, available_pairs=available,
                 completed_games=len(scores_with_unpaired), incomplete_games=attempted - len(scores_with_unpaired),
                 unstarted_games=2 * options.pair_count - attempted,
                 ci95=interval, reason=failure, elapsed_seconds=round(perf_counter() - started, 2),
                 superior=bool(interval and interval[0] > 0.5))


def runtime_latency(cases, levels, samples, *, experimental=False, native_v6=False):
    """Measure the actual product supervisor, including cold and repeat requests."""
    from reversi_ex.ai.runtime import SearchKind, SearchRequest, SearchRuntime

    for item, position in cases:
        if item["stage"] not in ("initial", "game", "mid", "late"):
            continue
        for level in levels:
            profile = _candidate_profile(level, native_v6=native_v6)
            if experimental:
                from reversi_ex.ai.profiles import set_ex_experiment

                profile = set_ex_experiment(profile, True)
            runtime = SearchRuntime()
            try:
                for sample in range(samples):
                    request = SearchRequest(
                        SearchKind.GAME, "benchmark", item["id"], sample, position, profile, 0,
                        position.side_to_move,
                    )
                    started = perf_counter()
                    timeout = started + profile.budget_ms / 1000 + 4
                    runtime.submit(request)
                    while (reply := runtime.poll(request)) is None and perf_counter() < timeout:
                        sleep(.001)
                    elapsed = round(1000 * (perf_counter() - started), 3)
                    if reply is None:
                        runtime.cancel(request)
                    result = reply.result if reply is not None else None
                    emit("latency", case=item["id"], group=item["group"], rule=item["victory"],
                         level=level, sample=sample + 1, fresh_runtime=sample == 0,
                         ms=elapsed, budget_ms=profile.budget_ms,
                         budget_overrun_ms=max(0, round(elapsed - profile.budget_ms, 3)),
                         status=reply.status if reply is not None else "no_reply",
                         depth=result.depth if result is not None else None,
                         engine_version=profile.engine_version,
                         backend=getattr(result, "backend", None),
                         asset_id=getattr(result, "asset_id", None),
                         backend_fallback=getattr(result, "backend", None) == "ex-python-fallback",
                         fallback=result is not None and result.source == "fallback")
            finally:
                runtime.close()
                if not runtime.wait_closed(5):
                    raise RuntimeError("Search supervisor did not close.")


def source_identity():
    package = Path(search.__file__).resolve().parents[1]
    sources = [path for directory in ("ai", "domain") for path in (package / directory).glob("*.py")]
    digest = sha256(Path(__file__).read_bytes())
    for path in sorted(sources):
        digest.update(path.relative_to(package).as_posix().encode())
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("verify", "reference", "quality", "performance", "tuning", "games",
                                               "latency"))
    parser.add_argument("--baseline", type=Path, default=Path("/tmp/reversi-ex-baseline"))
    parser.add_argument("--baseline-commit", choices=(*BASELINE_COMMITS, *BASELINE_COMMITS.values()), default="legacy",
                        help="Choose the historical, main EX v3, or pinned PR #3 comparator.")
    parser.add_argument("--baseline-evaluation-version", choices=(2, 3, 4, 5), type=int)
    parser.add_argument("--baseline-experiment", action="store_true", help="Use the pinned PR #3 v5 profile.")
    parser.add_argument("--native-v6", action="store_true", help="Select the native v6 Very Hard and Master profile.")
    parser.add_argument("--split", choices=("tuning", "holdout", "reserve", "regression", "exrr-final"), default="holdout")
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--rule", action="append", choices=tuple(Victory), default=[])
    parser.add_argument("--case", action="append", default=[], help="Include only these fixture IDs.")
    parser.add_argument("--comparison", action="append", default=[])
    parser.add_argument("--level", action="append", choices=LEVELS)
    parser.add_argument("--evaluation-version", choices=(2, 3, 4, 5), type=int)
    parser.add_argument("--fixed-depth", type=int)
    parser.add_argument("--node-controller", choices=("iterations", "product"),
                        help="Native node-limited study: use full iterations (default) or each build's product controller.")
    parser.add_argument("--node-limit", type=int, help="Stop after this many visited EX nodes (modern baselines only).")
    parser.add_argument("--adaptive-ordering", action="store_true")
    parser.add_argument("--depth-preferred-tt", action="store_true")
    parser.add_argument("--table-mib", type=int, choices=range(129), metavar="0–128")
    parser.add_argument("--aspiration-window", action="store_true")
    parser.add_argument("--budget-depth", action="store_true")
    parser.add_argument("--endgame-solver", action="store_true")
    parser.add_argument("--wide-root-ordering", action="store_true")
    parser.add_argument("--late-move-reductions", action="store_true")
    parser.add_argument("--native-exact", action="store_true")
    parser.add_argument("--pair-count", type=int, default=PAIR_COUNT)
    parser.add_argument("--game-seconds", type=float, default=GAME_LIMIT_SECONDS,
                        help="Wall limit per game comparison, including interrupted pairs.")
    parser.add_argument("--game-stage", choices=("initial", "game", "mid", "late"), default="game")
    parser.add_argument("--settings", choices=("both", "product", "equal"), default="both",
                        help="Choose which budget settings the paired-game run should execute.")
    parser.add_argument("--equal-ms", type=int, help="Also play each selected comparison at this per-move budget.")
    parser.add_argument("--checkpoint", type=Path, help="Persist completed game outcomes and resume matching runs.")
    parser.add_argument("--latency-samples", type=int, default=2)
    parser.add_argument("--experimental-profile", action="store_true",
                        help="Measure the saved EX v5 profile in the runtime latency operation.")
    purpose = parser.add_mutually_exclusive_group()
    purpose.add_argument("--fixed-only", action="store_true")
    purpose.add_argument("--timed-only", action="store_true")
    parser.add_argument("--bridge", type=Path)
    parser.add_argument("--native-setup-seconds", type=float, default=native._STARTUP_TIMEOUT,
                        help="Separate startup watchdog for warming the bridge before play.")
    parser.add_argument("--linux-native-avx2", action="store_true",
                        help="Use an explicit Linux AVX2 bridge after checking the host CPU flags.")
    options = parser.parse_args()
    baseline_commit = BASELINE_COMMITS.get(options.baseline_commit, options.baseline_commit)
    if options.split == "exrr-final" and options.operation not in ("games", "verify"):
        parser.error("The final openings are reserved for frozen paired-game acceptance.")
    if options.baseline_experiment and baseline_commit != PR3_BASELINE_COMMIT:
        parser.error("The v5 baseline experiment requires --baseline-commit pr3.")
    if options.baseline_evaluation_version is not None and baseline_commit == BASELINE_COMMIT:
        parser.error("An explicit baseline evaluator requires the main or PR #3 baseline.")
    if options.baseline_evaluation_version in (4, 5) and baseline_commit != PR3_BASELINE_COMMIT:
        parser.error("The v4 and v5 baseline evaluators require --baseline-commit pr3.")
    if options.native_v6 and not hasattr(candidate_profiles, "set_native_ex"):
        parser.error("The candidate sources do not provide a native v6 profile.")
    if options.native_v6 and options.experimental_profile:
        parser.error("Select one runtime profile.")
    if options.native_v6 and options.fixed_depth is not None and options.node_limit is not None:
        parser.error("The v6 node comparison uses completed iterative checkpoints; omit --fixed-depth.")
    if options.fixed_depth is not None and not 1 <= options.fixed_depth <= 128:
        parser.error("Fixed depth must be between 1 and 128.")
    if options.node_controller and options.node_limit is None:
        parser.error("--node-controller requires --node-limit.")
    if options.node_limit is not None and (
        options.node_limit <= 0 or baseline_commit not in (V3_BASELINE_COMMIT, PR3_BASELINE_COMMIT, V6_BASELINE_COMMIT)
        or options.operation not in ("quality", "performance") or options.fixed_only or options.native_exact
    ):
        parser.error("A positive node limit requires a modern performance or quality comparison.")
    if not 1 <= options.pair_count <= 1000 or not 0 < options.game_seconds < float("inf"):
        parser.error("Specify 1–1000 game pairs and a finite positive comparison time.")
    if (options.equal_ms is not None and options.equal_ms <= 0) or not 1 <= options.latency_samples <= 100:
        parser.error("Specify a positive equal-time budget and 1–100 latency samples.")
    search_flags = {
        "adaptive_ordering": options.adaptive_ordering, "depth_preferred_tt": options.depth_preferred_tt,
        "table_bytes": None if options.table_mib is None else options.table_mib * 1024 * 1024,
        "aspiration_window": options.aspiration_window, "budget_depth": options.budget_depth,
        "endgame_solver": options.endgame_solver,
        "wide_root_ordering": options.wide_root_ordering, "late_move_reductions": options.late_move_reductions,
        "native_exact": options.native_exact,
    }
    experimental = any(value for key, value in search_flags.items() if key != "table_bytes") or options.table_mib is not None
    if options.native_v6 and (experimental or options.evaluation_version not in (None, 3)):
        parser.error("Native v6 uses its own search and v3 arithmetic.")
    if options.native_v6 and options.operation == "tuning":
        parser.error("Use performance or quality for the native v6 candidate.")
    if options.operation == "latency" and (experimental or options.evaluation_version or options.fixed_depth):
        parser.error("Product runtime latency uses the application configuration and no experimental overrides.")
    if options.experimental_profile and options.operation != "latency":
        parser.error("Use --experimental-profile only with runtime latency.")
    experiment = search.SearchExperiment(**search_flags) if experimental else None
    controls = SearchControls(
        options.evaluation_version, experiment, options.fixed_depth, options.node_limit, options.native_v6,
        options.baseline_evaluation_version, options.baseline_experiment,
        options.node_controller or ("iterations" if options.node_limit is not None else None),
    )
    if not 0 < options.native_setup_seconds < float("inf"):
        parser.error("Native startup watchdog must be a positive finite duration.")
    if options.linux_native_avx2:
        if (options.operation != "games" or options.bridge is None or options.bridge.name != native._AVX2_EXE
                or not sys.platform.startswith("linux") or platform.machine() != "x86_64"):
            parser.error("Linux AVX2 requires games and the explicit x86-64 AVX2 bridge path.")
        required = {"avx2", "bmi1", "bmi2", "popcnt", "ssse3", "sse4_1", "sse4_2"}
        cpu_info = Path("/proc/cpuinfo")
        flags = [set(line.partition(":")[2].split()) for line in cpu_info.read_text().splitlines()
                 if line.partition(":")[0].strip() == "flags"] if cpu_info.is_file() else []
        if not flags or not all(required <= cpu_flags for cpu_flags in flags):
            parser.error("Linux CPU flags do not verify the required AVX2 features.")
    if options.game_stage == "initial" and options.operation in ("games", "latency"):
        item = {"id": "initial-standard-most", "stage": "initial", "group": "standard",
                "mode": "normal", "victory": "most"}
        cases = ([(item, initial_position())]
                 if (not options.group or "standard" in options.group) and (not options.rule or Victory.MOST in options.rule)
                 else [])
    else:
        cases = load_cases(options.split, options.group, options.rule)
    if options.case:
        cases = [(data, position) for data, position in cases if data["id"] in options.case]
    if not cases:
        parser.error("The requested selection has no fixtures.")
    if options.operation == "verify":
        validate_splits()
        emit("fixtures", split=options.split, count=len(cases))
        return
    if options.operation == "reference":
        reference(cases)
        return
    baseline = None if options.operation == "latency" else Baseline(options.baseline, baseline_commit)
    egaroucid = (PreparedNative(options.bridge, options.native_setup_seconds, linux_avx2=options.linux_native_avx2)
                 if options.bridge and options.operation == "games" else None)
    cpu_model = platform.processor()
    cpu_info = Path("/proc/cpuinfo")
    if cpu_info.is_file():
        for line in cpu_info.read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.partition(":")[2].strip()
                break
    source_id = source_identity()
    native_binary_id = (
        sha256(options.bridge.read_bytes()).hexdigest()
        if options.bridge is not None and options.bridge.is_file() else None
    )
    core_override = environ.get("REVERSI_EX_NATIVE_CORE")
    core_directory = ROOT / "native" / "ex_core"
    core_name = "reversi_ex_core.dll" if sys.platform == "win32" else "libreversi_ex_core.so"
    core_file = Path(core_override) if core_override else core_directory / core_name
    ex_core_sha = sha256(core_file.read_bytes()).hexdigest() if core_file.is_file() else None
    emit("environment", platform=platform.platform(), cpu=cpu_model, python=platform.python_version(),
         baseline=baseline.commit if baseline is not None else None, sources_sha256=source_id,
         baseline_core_sha256=baseline.core_sha256 if baseline else None,
         candidate=check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
         search_module=str(Path(search.__file__).resolve()), search_controls=asdict(controls),
         ex_core_sha256=ex_core_sha,
         split=options.split, native_asset_id=egaroucid.asset_id if egaroucid else None,
         native_prepare_ms=round(egaroucid.prepare_ms, 3) if egaroucid else None,
         native_setup_seconds=options.native_setup_seconds if egaroucid else None,
         native_version=egaroucid.profile.engine_version if egaroucid else None,
         native_level=6 if egaroucid else None, native_budget_ms=400 if egaroucid else None,
         native_book=False if egaroucid else None, native_binary=options.bridge.name if egaroucid else None,
         native_binary_sha256=native_binary_id,
         native_cpu_target=("AVX2" if options.bridge.name == native._AVX2_EXE else "Generic") if egaroucid else None)
    try:
        if options.operation == "performance":
            performance(cases, baseline, timed=not options.fixed_only,
                        fixed=not options.timed_only and options.node_limit is None,
                        levels=options.level or LEVELS, controls=controls)
        elif options.operation in ("quality", "tuning"):
            if options.operation == "tuning" and options.split != "tuning":
                parser.error("Evaluation diagnostics must use the tuning split.")
            quality(cases, baseline, tune=options.operation == "tuning", levels=options.level or LEVELS,
                    controls=controls)
        elif options.operation == "latency":
            runtime_latency(cases, options.level or LEVELS, options.latency_samples,
                            experimental=options.experimental_profile, native_v6=options.native_v6)
        else:
            run_id = {
                "baseline": baseline.commit, "baseline_core_sha256": baseline.core_sha256, "head_sources": source_id, "split": options.split,
                "controls": asdict(controls), "stage": options.game_stage,
                "fixtures": [(item["id"], position.position_hash) for item, position in cases],
                "native_asset_id": egaroucid.asset_id if egaroucid is not None else None,
                "ex_core_sha256": ex_core_sha,
                "native_binary_sha256": native_binary_id, "cpu": cpu_model, "platform": platform.platform(),
            }
            paired_games(cases, baseline, egaroucid, options, controls, run_id)
    finally:
        if egaroucid:
            egaroucid.close()


if __name__ == "__main__":
    main()
