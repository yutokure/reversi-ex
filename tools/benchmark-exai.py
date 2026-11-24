"""Run the preregistered EXAI fixture, search and paired game comparisons."""

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from functools import cache
from hashlib import sha256
from importlib import import_module, util
import json
from math import log, sqrt
from pathlib import Path
import platform
from statistics import mean, median
from subprocess import check_output
import sys
from time import perf_counter
from unittest.mock import patch

from reversi_ex.ai import native, search
from reversi_ex.ai.bitboard import _GEOMETRIES, _GEOMETRY_LOCK
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.ai.result import CandidateRange
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Mode, Victory, apply_move, count_discs, initial_position,
    legal_moves, opponent, resolve_turn,
)
from reversi_ex.storage.legacy_board import parse_legacy_board

BASELINE_COMMIT = "aa21c58a5c8400e0c0bfbc55d1e3dc40d9dc2884"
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

    def __init__(self, checkout):
        checkout = checkout.resolve()
        directory = checkout / "src" / "reversi_ex"
        for filename in ("__init__.py", "ai/search.py", "ai/result.py", "ai/profiles.py",
                         "domain/__init__.py", "domain/board.py", "domain/modes.py", "domain/rules.py"):
            contents = check_output(["git", "-C", str(ROOT), "show", f"{BASELINE_COMMIT}:src/reversi_ex/{filename}"])
            if (directory / filename).read_bytes() != contents:
                raise ValueError(f"Baseline {filename} differs from {BASELINE_COMMIT}")
        namespace = "reversi_ex_baseline"
        schema = util.spec_from_file_location(namespace, directory / "__init__.py",
                                              submodule_search_locations=[str(directory)])
        package = util.module_from_spec(schema)
        sys.modules[namespace] = package
        schema.loader.exec_module(package)
        self.search = import_module(namespace + ".ai.search")
        self.profile = import_module(namespace + ".ai.profiles")
        self.board = import_module(namespace + ".domain.board")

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


def measure(side, level, position, baseline, egaroucid=None, *, depth=None, purpose=CandidateRange.BEST_MOVE,
            evaluation_version=None, diagnostics=True, stop_at=None, budget_override=None):
    checkpoint_ms = []
    metrics = search.SearchMetrics() if diagnostics and side == "new" else None

    def checkpoint(completed_at, _result):
        checkpoint_ms.append(round(1000 * (completed_at - started), 3))

    def stopped():
        return perf_counter() >= stop_at

    cancel = stopped if stop_at is not None else None
    if side == "old":
        board = baseline.convert(position)
        profile = baseline.profile.resolve_profile("ex", level)
        searcher = baseline.search.search_ex
        kwargs = {"cancelled": cancel, "on_checkpoint": checkpoint}
        if depth is not None:
            profile = replace(profile, level=depth, budget_ms=FIXED_BUDGET_MS)
    elif side == "new":
        board = position
        profile = resolve_profile("ex", level)
        searcher = search.search_ex
        # The normal game runtime starts a fresh EX worker per turn.
        with _GEOMETRY_LOCK:
            _GEOMETRIES.clear()
        kwargs = {"cancelled": cancel, "on_checkpoint": checkpoint, "candidate_range": purpose,
                  "metrics": metrics}
        if depth is not None:
            profile = replace(profile, budget_ms=FIXED_BUDGET_MS)
            kwargs.update(fixed_depth=depth, evaluation_version=evaluation_version)
    elif side == "native" and egaroucid is not None:
        board = position
        profile = egaroucid.profile
        searcher = native.search_native
        kwargs = {"cancelled": cancel, "bridge": egaroucid.bridge}
    else:
        raise ValueError(f"Unknown or unavailable comparator: {side}")

    if budget_override is not None:
        profile = replace(profile, budget_ms=budget_override)
    with egaroucid.cpu_check() if side == "native" else nullcontext():
        started = perf_counter()
        result = searcher(board, profile, **kwargs)
        elapsed_ms = round(1000 * (perf_counter() - started), 3)
    applied = result.candidates[0] if result.candidates else None
    measurement = {
        "ms": elapsed_ms, "budget_ms": profile.budget_ms, "depth": result.depth, "status": result.status,
        "engine_version": profile.engine_version,
        "move": notation(applied.move) if applied is not None else None, "score": result.score,
        "value_kind": result.value_kind, "scoring_id": result.scoring_id, "proven": result.completeness,
        "bound": result.bound, "legal_moves": len(legal_moves(resolve_turn(position).position)),
        "candidate_range": str(getattr(result, "candidate_range", None) or
                               (CandidateRange.ALL_CANDIDATES if side == "old" else "native")),
        "fallback": result.source == "fallback",
        "first_checkpoint_ms": checkpoint_ms[0] if checkpoint_ms else None,
        "last_checkpoint_ms": checkpoint_ms[-1] if checkpoint_ms else None,
    }
    if metrics is not None:
        measurement.update(asdict(metrics))
    return result, measurement


def reference(cases):
    for item, position in cases:
        if item["stage"] != "late":
            continue
        scores = {notation(move): value for move, value in reference_utilities(position).items()}
        if "exact_utility" in item and item["exact_utility"] != scores:
            raise ValueError(f"Reference utility changed for {item['id']}")
        emit("reference", case=item["id"], scores=scores)


def quality(cases, baseline, *, tune=False, levels=LEVELS):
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
            evaluations = (("new", 2), ("new", 3)) if tune else (("old", None), ("new", None))
            for side, evaluator in evaluations:
                result, data = measure(side, level, position, baseline,
                                       depth=3 if evaluator is not None else None, evaluation_version=evaluator)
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
                regret = None if actual is None else attainable - actual
                best_move = actual == attainable
                missed_win = attainable > 0 and (actual is None or actual <= 0)
                emit("quality", case=item["id"], group=item["group"], rule=item["victory"],
                     mode=item["mode"], side=side, level=level, exact_scores=exact_scores, regret=regret,
                     best_move=best_move, missed_win=missed_win, evaluator=evaluator, **data)
                key = (item["group"], item["victory"], side, level, evaluator)
                totals.setdefault(key, []).append((regret, best_move, missed_win, data["fallback"]))
    for (group, rule, side, level, evaluator), rows in totals.items():
        regret, best_moves, missed_wins, fallback = zip(*rows)
        emit("quality_total", group=group, rule=rule, side=side, level=level, evaluator=evaluator,
             cases=len(rows), regret=sum(regret) if all(value is not None for value in regret) else None,
             best_moves=sum(best_moves), missed_wins=sum(missed_wins), fallback=sum(fallback))


def fixed_performance(item, position, baseline, label):
    depth = item["fixed_depth"]
    runs = ((side, purpose) for side, purposes in (
        ("old", (CandidateRange.ALL_CANDIDATES,)), ("new", tuple(CandidateRange)),
    ) for purpose in purposes)
    expected = None
    for side, purpose in runs:
        samples = []
        for _ in range(3):
            result, data = measure(side, "very_hard", position, baseline, depth=depth, purpose=purpose,
                                   evaluation_version=2, diagnostics=False)
            samples.append(data["ms"])
        if side == "old":
            with baseline.trace() as trace:
                measure(side, "very_hard", position, baseline, depth=depth, diagnostics=False)
            data.update(trace)
        else:
            _, counters = measure(side, "very_hard", position, baseline, depth=depth, purpose=purpose,
                                  evaluation_version=2)
            data.update((key, counters.get(key)) for key in asdict(search.SearchMetrics()))
        same_value = False
        if result.depth == depth:
            observed = result.score, result.scoring_id
            if side == "old":
                expected = observed
            same_value = observed == expected
        emit("fixed", **label, side=side, level="very_hard", requested_depth=depth,
             samples_ms=samples, median_ms=median(samples), same_value=same_value, **data)


def performance(cases, baseline, *, timed, fixed, levels):
    for item, position in cases:
        if item["stage"] != "mid":
            continue
        label = {"case": item["id"], "group": item["group"], "rule": item["victory"], "mode": item["mode"]}
        if fixed:
            fixed_performance(item, position, baseline, label)
        if timed:
            for level in levels:
                for side in ("old", "new"):
                    _, data = measure(side, level, position, baseline)
                    emit("timed", **label, side=side, level=level, **data)


def game(position, players, baseline, egaroucid, stop_at, *, equal_native_time=False):
    fallbacks = {player: 0 for player in players.values()}
    placements = 0
    for _ in range(position.stones.count(Cell.EMPTY) + 1):
        if perf_counter() >= stop_at:
            return None, fallbacks, placements, "comparison_timeout"
        turn = resolve_turn(position)
        if turn.result is not None:
            return turn.result, fallbacks, placements, None
        current = turn.position
        player = players[current.side_to_move]
        side, level = player.split(":")
        if side == "native":
            # A previous timed job can close its process while retaining a good reply.
            # As in the supervisor, rewarm before beginning the next thought budget.
            error = egaroucid.ensure_ready(stop_at)
            if error is not None:
                return None, fallbacks, placements, error
        override = 400 if equal_native_time and side == "new" else None
        result, data = measure(side, level, current, baseline, egaroucid, diagnostics=False,
                               stop_at=stop_at, budget_override=override)
        if not result.candidates:
            reason = "comparison_timeout" if perf_counter() >= stop_at else result.status
            return None, fallbacks, placements, reason
        if data["fallback"]:
            fallbacks[player] += 1
        position = apply_move(current, result.candidates[0].move)[0]
        placements += 1
    raise AssertionError("A placement must reduce the number of empty cells.")


def paired_games(cases, baseline, egaroucid, comparisons):
    starts = {}
    for item, position in cases:
        if item["stage"] == "game":
            starts.setdefault((item["group"], item["victory"]), []).append((item, position))
    for (group, victory), pair_starts in starts.items():
        if len(pair_starts) != PAIR_COUNT:
            raise ValueError(f"Expected {PAIR_COUNT} starts for {group} {victory}")
        matches = [(a, b, False) for a, b in PAIR_COMPARISONS]
        if group == "standard":
            matches += [(a, b, equal_time) for a, b in NATIVE_COMPARISONS for equal_time in (False, True)]
        for challenger, opponent_player, equal_time in matches:
            comparison = f"{challenger}/{opponent_player}"
            if comparisons and comparison not in comparisons:
                continue
            setting = "equal_400ms" if equal_time else "product"
            metadata = {"group": group, "rule": victory, "comparison": comparison, "setting": setting}
            if opponent_player.startswith("native:") and (egaroucid is None or egaroucid.error):
                emit("match_unmeasured", **metadata,
                     reason=egaroucid.error if egaroucid is not None else "bridge_not_supplied")
                continue
            started = perf_counter()
            stop_at = started + GAME_LIMIT_SECONDS
            pairs = []
            failure = None
            for item, position in pair_starts:
                if perf_counter() >= stop_at:
                    break
                pair = []
                for color in (Cell.BLACK, Cell.WHITE):
                    players = {color: challenger, opponent(color): opponent_player}
                    prepared = egaroucid if opponent_player.startswith("native:") else None
                    before = (prepared.preparations, prepared.prepare_ms) if prepared is not None else (0, 0)
                    result, fallbacks, count, error = game(position, players, baseline, egaroucid, stop_at,
                                                            equal_native_time=equal_time)
                    details = {}
                    if prepared is not None:
                        details = dict(native_rewarms=prepared.preparations - before[0],
                                       native_rewarm_ms=round(prepared.prepare_ms - before[1], 3))
                    if result is None:
                        failure = error
                        emit("game_incomplete", **metadata, case=item["id"], color=color.name.lower(),
                             reason=failure, moves=count, fallback=fallbacks, **details)
                        if perf_counter() >= stop_at:
                            break
                        continue
                    score = 0.5 if result.winner is None else float(result.winner is color)
                    emit("game", **metadata, case=item["id"], color=color.name.lower(), score=score,
                         black=result.counts.black, white=result.counts.white, moves=count, fallback=fallbacks,
                         **details)
                    pair.append(score)
                if len(pair) == 2:
                    pairs.append(pair)
            score_rate = mean(mean(pair) for pair in pairs) if pairs else None
            radius = sqrt(log(40) / (2 * len(pairs))) if pairs else None
            interval = None if radius is None else [max(0, score_rate - radius), min(1, score_rate + radius)]
            scores = [score for pair in pairs for score in pair]
            emit("match", **metadata, won=scores.count(1), drawn=scores.count(0.5), lost=scores.count(0),
                 pairs=len(pairs), incomplete_pairs=PAIR_COUNT - len(pairs), rate=score_rate,
                 ci95=interval, reason=failure, elapsed_seconds=round(perf_counter() - started, 2),
                 superior=bool(interval and interval[0] > 0.5))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("verify", "reference", "quality", "performance", "tuning", "games"))
    parser.add_argument("--baseline", type=Path, default=Path("/tmp/reversi-ex-baseline"))
    parser.add_argument("--split", choices=("tuning", "holdout", "reserve", "regression"), default="holdout")
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--rule", action="append", choices=tuple(Victory), default=[])
    parser.add_argument("--comparison", action="append", default=[])
    parser.add_argument("--level", action="append", choices=LEVELS)
    purpose = parser.add_mutually_exclusive_group()
    purpose.add_argument("--fixed-only", action="store_true")
    purpose.add_argument("--timed-only", action="store_true")
    parser.add_argument("--bridge", type=Path)
    parser.add_argument("--native-setup-seconds", type=float, default=native._STARTUP_TIMEOUT,
                        help="Separate startup watchdog for warming the bridge before play.")
    parser.add_argument("--linux-native-avx2", action="store_true",
                        help="Use an explicit Linux AVX2 bridge after checking the host CPU flags.")
    options = parser.parse_args()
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
    cases = load_cases(options.split, options.group, options.rule)
    if not cases:
        parser.error("The requested selection has no fixtures.")
    if options.operation == "verify":
        validate_splits()
        emit("fixtures", split=options.split, count=len(cases))
        return
    if options.operation == "reference":
        reference(cases)
        return
    baseline = Baseline(options.baseline)
    egaroucid = (PreparedNative(options.bridge, options.native_setup_seconds, linux_avx2=options.linux_native_avx2)
                 if options.bridge and options.operation == "games" else None)
    cpu_model = platform.processor()
    cpu_info = Path("/proc/cpuinfo")
    if cpu_info.is_file():
        for line in cpu_info.read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.partition(":")[2].strip()
                break
    emit("environment", platform=platform.platform(), cpu=cpu_model, python=platform.python_version(),
         baseline=BASELINE_COMMIT,
         candidate=check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
         split=options.split, native_asset_id=egaroucid.asset_id if egaroucid else None,
         native_prepare_ms=round(egaroucid.prepare_ms, 3) if egaroucid else None,
         native_setup_seconds=options.native_setup_seconds if egaroucid else None,
         native_version=egaroucid.profile.engine_version if egaroucid else None,
         native_level=6 if egaroucid else None, native_budget_ms=400 if egaroucid else None,
         native_book=False if egaroucid else None, native_binary=options.bridge.name if egaroucid else None,
         native_cpu_target=("AVX2" if options.bridge.name == native._AVX2_EXE else "Generic") if egaroucid else None)
    try:
        if options.operation == "performance":
            performance(cases, baseline, timed=not options.fixed_only, fixed=not options.timed_only,
                        levels=options.level or LEVELS)
        elif options.operation in ("quality", "tuning"):
            if options.operation == "tuning" and options.split != "tuning":
                parser.error("Evaluation diagnostics must use the tuning split.")
            quality(cases, baseline, tune=options.operation == "tuning", levels=options.level or LEVELS)
        else:
            paired_games(cases, baseline, egaroucid, options.comparison)
    finally:
        if egaroucid:
            egaroucid.close()


if __name__ == "__main__":
    main()
