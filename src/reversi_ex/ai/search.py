"""Budgeted EX search over the shared arbitrary-size board."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from sys import getsizeof
from time import monotonic
from typing import NamedTuple

from ..domain.board import Cell, Color, Coordinate, Position, Victory, opponent
from ..domain.rules import iter_legal_moves
from .bitboard import BitBoard, Geometry
from .evaluation import Evaluation
from .profiles import (
    EX_ENGINE_VERSION, EX_ENGINE_VERSIONS, EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION,
    EX_PYTHON_POLICY, EX_PYTHON_SEARCH_REVISION, EX_TRIAL_POLICY, DifficultyId, EngineId, EngineProfile,
    ex_evaluation_version, python_ex_profile,
)
from .result import EX_POINT_LIMIT, Candidate, CandidateRange, EngineResult, ExCandidate

_WIN_VALUE = EX_POINT_LIMIT + 1
_INFINITY = 16384
_TABLE_LIMIT = 8192
_TABLE_BOARD_BYTES = 2 * 1024 * 1024
_MAX_DEPTH = 128
_DISC_SCORING = "actual_discs"
_WDL_SCORING = "wdl"
_UPPER = (DifficultyId.VERY_HARD, DifficultyId.MASTER)
_PYTHON_BACKEND = "ex-python"
_NATIVE_PROBE_MS = 40.0


@dataclass(slots=True)
class SearchMetrics:
    nodes: int = 0
    tt_hits: int = 0
    tt_replacements: int = 0
    tt_entries: int = 0
    tt_bytes: int = 0
    preprocess_ms: float = 0
    completed_ms: float | None = None
    tt_cutoffs: int = 0
    aspiration_attempts: int = 0
    aspiration_fail_low: int = 0
    aspiration_fail_high: int = 0
    endgame_nodes: int = 0
    endgame_stable_cutoffs: int = 0
    wide_root_orderings: int = 0
    lmr_trials: int = 0
    lmr_cuts: int = 0
    native_attempts: int = 0
    native_solved: int = 0
    native_nodes: int = 0


@dataclass(frozen=True, slots=True)
class SearchExperiment:
    """Independently compare search policies against the saved EX profiles."""

    adaptive_ordering: bool = False
    table_bytes: int | None = None
    depth_preferred_tt: bool = False
    aspiration_window: bool = False
    budget_depth: bool = False
    endgame_solver: bool = False
    wide_root_ordering: bool = False
    late_move_reductions: bool = False
    native_exact: bool = False

    def __post_init__(self) -> None:
        if self.table_bytes is not None and not 0 <= self.table_bytes <= 128 * 1024 * 1024:
            raise ValueError("Experimental EX table capacity must be between 0 and 128 MiB.")


_EXPERIMENTAL_PRESET = SearchExperiment(
    adaptive_ordering=True, aspiration_window=True, budget_depth=True, endgame_solver=True,
    wide_root_ordering=True, native_exact=True,
)


class _Variation(NamedTuple):
    square: int
    tail: "_Variation | None"


class _Line(NamedTuple):
    utility: int
    pv: _Variation | None
    terminal: bool
    solved: bool
    pv_complete: bool


class _Entry(NamedTuple):
    key: tuple[int, int, Color]
    depth: int
    utility: int
    square: int
    bound: str
    terminal: bool
    solved: bool
    generation: int
    selective: bool = False


class _Table:
    """Two slots per bucket, compared by the full state after hashing.

    A table belongs to a single scoring phase of a single search. Position,
    topology, victory, root evaluation context, profile and root purpose
    cannot be mixed across jobs or between WDL and disc-margin searches.
    """

    def __init__(self, limit: int, depth_preferred: bool = False) -> None:
        self.slots: list[_Entry | None] = [None] * limit
        self.buckets = (limit + 1) // 2
        self.hits = self.replacements = self.used = 0
        self.generation = 0
        self.depth_preferred = depth_preferred

    def _indices(self, key: tuple[int, int, Color]) -> range:
        start = 2 * (hash(key) % self.buckets)
        return range(start, min(start + 2, len(self.slots)))

    def get(self, key: tuple[int, int, Color]) -> _Entry | None:
        for index in self._indices(key):
            entry = self.slots[index]
            if entry is not None and entry.key == key:
                self.hits += 1
                return entry
        return None

    def put(self, entry: _Entry) -> None:
        if self.depth_preferred:
            self._put_depth_preferred(entry)
            return
        chosen = None
        victim_rank = None
        for index in self._indices(entry.key):
            current = self.slots[index]
            if current is None or current.key == entry.key:
                chosen = index
                break
            rank = (current.generation == self.generation, current.depth, current.bound == "exact")
            if victim_rank is None or rank < victim_rank:
                chosen, victim_rank = index, rank
        assert chosen is not None
        current = self.slots[chosen]
        if (current is not None and current.key == entry.key and current.generation == self.generation
                and (current.depth, current.bound == "exact") > (entry.depth, entry.bound == "exact")):
            return
        if current is None:
            self.used += 1
        elif current.key != entry.key:
            self.replacements += 1
        self.slots[chosen] = entry

    def _strength(self, entry: _Entry) -> int:
        age = self.generation - entry.generation
        return entry.depth + 2 * (entry.bound == "exact") - 2 * age

    def _put_depth_preferred(self, entry: _Entry) -> None:
        victim, strength = None, float("inf")
        for index in self._indices(entry.key):
            current = self.slots[index]
            if current is None:
                self.slots[index] = entry
                self.used += 1
                return
            if current.key == entry.key:
                if (current.depth == entry.depth and current.bound == "exact"
                        and entry.bound != "exact"):
                    return
                if self._strength(entry) >= self._strength(current):
                    self.slots[index] = entry
                return
            rank = self._strength(current)
            if rank < strength:
                victim, strength = index, rank
        if victim is not None and self._strength(entry) >= strength:
            self.slots[victim] = entry
            self.replacements += 1

    def memory_bytes(self) -> int:
        return getsizeof(self.slots) + sum(
            getsizeof(entry) + getsizeof(entry.key) + getsizeof(entry.key[0]) + getsizeof(entry.key[1])
            for entry in self.slots if entry is not None
        )


class _SearchStopped(Exception):
    pass


def _bits(bits: int) -> Iterator[int]:
    while bits:
        bit = bits & -bits
        yield bit
        bits ^= bit


def _odd_empty_regions(geometry: Geometry, empty: int, check_stop: Callable[[], None]) -> int:
    """Use odd orthogonally connected regions as ordering hints only."""
    odd = 0
    horizontal, reverse_horizontal, vertical, reverse_vertical = geometry.directions[:4]
    while empty:
        check_stop()
        region = frontier = empty & -empty
        empty ^= frontier
        while frontier:
            neighbors = (horizontal.advance(frontier) | reverse_horizontal.advance(frontier)
                         | vertical.advance(frontier) | reverse_vertical.advance(frontier))
            frontier = neighbors & empty
            region |= frontier
            empty ^= frontier
        if region.bit_count() % 2:
            odd |= region
    return odd


class _Search:
    def __init__(
        self, position: Position, deadline: float, cancelled: Callable[[], bool] | None,
        version: int, table_limit: int | None, experiment: SearchExperiment | None = None,
    ) -> None:
        self.deadline = deadline
        self.probe_deadline: float | None = None
        self.cancelled = cancelled
        self.victory = position.victory
        self.version = version
        self.wdl = False
        self.nodes = 0
        self.tt_cutoffs = 0
        self.endgame_nodes = self.endgame_stable_cutoffs = 0
        self.wide_root_orderings = self.lmr_trials = self.lmr_cuts = 0
        self.native_attempts = self.native_solved = self.native_nodes = 0
        self.endgame_odd: int | None = None
        self.endgame_capacity = 0
        self.descend = self.negamax
        self.board = BitBoard(position, check_stop=self.check_stop)
        self.lmr_enabled = self.wide_root_enabled = self.lmr_trial = False
        capacity = _TABLE_BOARD_BYTES
        default_limit = _TABLE_LIMIT
        if experiment is not None and experiment.table_bytes is not None:
            capacity = experiment.table_bytes
            default_limit = capacity
        self.limit = max(0, min(
            default_limit if table_limit is None else table_limit,
            capacity // (224 + 2 * getsizeof(self.board.geometry.playable)),
        ))
        self.depth_preferred = experiment is not None and experiment.depth_preferred_tt
        self.history: dict[tuple[Color, int], int] | None = (
            {} if experiment is not None and experiment.adaptive_ordering else None
        )
        self.table = _Table(self.limit, self.depth_preferred)
        self.previous_tables: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.eval: Evaluation

    def check_cancelled(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise _SearchStopped("cancelled")

    def check_stop(self) -> None:
        self.check_cancelled()
        now = monotonic()
        if now >= self.deadline:
            raise _SearchStopped("timeout")
        if self.probe_deadline is not None and now >= self.probe_deadline:
            raise _SearchStopped("probe_timeout")

    def disc_difference(self, side: Color) -> int:
        difference = self.board.black_count - self.board.white_count
        return difference if side is Cell.BLACK else -difference

    def _table_stats(self) -> tuple[int, int, int, int]:
        return (self.table.hits, self.table.replacements, self.table.used, self.table.memory_bytes())

    def set_scale(self, wdl: bool, collect_metrics: bool, *, endgame: bool = False) -> None:
        if self.wdl == wdl and (self.endgame_odd is not None) == endgame:
            return
        empty = self.board.empty & self.eval.active
        odd = _odd_empty_regions(self.board.geometry, empty, self.check_stop) if endgame else None
        if collect_metrics:
            a, b, c, d = self.previous_tables
            hits, replacements, used, memory = self._table_stats()
            self.previous_tables = a + hits, b + replacements, max(c, used), max(d, memory)
        self.wdl = wdl
        self.endgame_odd = odd
        self.endgame_capacity = self.board.black_count + self.board.white_count + empty.bit_count()
        self.descend = self.solve_endgame if endgame else self.negamax
        self.table = _Table(self.limit, self.depth_preferred)
        if self.history is not None:
            self.history.clear()

    def export_metrics(self, metrics: SearchMetrics) -> None:
        a, b, c, d = self.previous_tables
        hits, replacements, used, memory = self._table_stats()
        metrics.nodes = self.nodes
        metrics.tt_hits, metrics.tt_replacements = a + hits, b + replacements
        metrics.tt_entries, metrics.tt_bytes = max(c, used), max(d, memory)
        metrics.tt_cutoffs = self.tt_cutoffs
        metrics.endgame_nodes = self.endgame_nodes
        metrics.endgame_stable_cutoffs = self.endgame_stable_cutoffs
        metrics.wide_root_orderings = self.wide_root_orderings
        metrics.lmr_trials, metrics.lmr_cuts = self.lmr_trials, self.lmr_cuts
        metrics.native_attempts, metrics.native_solved = self.native_attempts, self.native_solved
        metrics.native_nodes = self.native_nodes

    def ordered(self, moves: int, first: int = 0) -> Iterator[int]:
        first &= moves
        if first:
            yield first
        moves ^= first
        geometry = self.board.geometry
        favored = moves & geometry.anchors
        if self.victory is Victory.LEAST:
            yield from _bits(moves ^ favored)
            yield from _bits(favored)
        else:
            yield from _bits(favored)
            quiet = moves ^ favored
            if self.version >= 3:
                edge = quiet & geometry.edges
                yield from _bits(edge)
                quiet ^= edge
            yield from _bits(quiet)

    def ordered_adaptively(
        self, moves: int, first: int, side: Color, other: Color, depth: int,
    ) -> Iterator[int]:
        history = self.history
        board = self.board
        geometry = board.geometry
        count = moves.bit_count()
        # Leave shallow and wide nodes lazy. The best previous root move and
        # TT move still lead them, even when the board occupies many words.
        if history is None or depth < 2 or not 2 <= count <= 24:
            yield from self.ordered(moves, first)
            return
        first &= moves
        if first:
            yield first
            moves ^= first
        least = self.victory is Victory.LEAST
        use_replies = depth >= (5 if least else 4) and count <= 12 and geometry.playable.bit_length() <= 128
        empty_anchors = board.empty & geometry.anchors
        ranked = []
        for move in _bits(moves):
            square = move.bit_length() - 1
            priority = history.get((side, square), 0)
            if least:
                priority -= 24 * bool(move & geometry.anchors)
            else:
                priority += 40 * bool(move & geometry.anchors) + 8 * bool(move & geometry.edges)
                if not (move & geometry.anchors) and geometry.adjacent[square] & empty_anchors:
                    priority -= 18
            if use_replies:
                self.check_stop()
                flips = board.flips(side, move)
                undo = board.make(side, move, flips)
                try:
                    replies = board.legal(other)
                finally:
                    board.unmake(undo)
                if least:
                    priority += min(12, replies.bit_count()) - 4 * flips.bit_count()
                else:
                    priority -= 5 * replies.bit_count() + 14 * (replies & geometry.anchors).bit_count()
            ranked.append((priority, move))
        ranked.sort(key=lambda item: -item[0])
        for _, move in ranked:
            yield move

    def ordered_wide_root(self, moves: int, side: Color) -> tuple[int, ...]:
        """Rank broad first iterations by local geometry in one bounded pass."""
        self.wide_root_orderings += 1
        board = self.board
        geometry = board.geometry
        _, theirs = board.discs(side)
        empty_anchors = board.empty & geometry.anchors
        least = self.victory is Victory.LEAST
        ranked = []
        for index, move in enumerate(self.ordered(moves)):
            if index % 32 == 0:
                self.check_stop()
            adjacent = geometry.adjacent[move.bit_length() - 1]
            potential_replies = (adjacent & board.empty).bit_count()
            near_theirs = (adjacent & theirs).bit_count()
            if least:
                # More opposing neighbors can mean a larger forced capture.
                priority = potential_replies - 2 * near_theirs - 12 * bool(move & geometry.anchors)
            else:
                priority = (16 * bool(move & geometry.anchors) + 5 * bool(move & geometry.edges)
                            - 6 * bool(adjacent & empty_anchors) - potential_replies)
            ranked.append((priority, move))
        ranked.sort(key=lambda item: -item[0])
        return tuple(move for _, move in ranked)

    def reduced_scout(self, move: int, side: Color, other: Color, depth: int, alpha: int, beta: int) -> _Line | None:
        board = self.board
        undo = board.make(side, move, board.flips(side, move))
        try:
            replies = board.legal(other)
            if not replies:
                return None
            self.lmr_trial = True
            self.lmr_trials += 1
            trial = self.negamax(other, depth - 2, -beta, -alpha, replies)
        finally:
            self.lmr_trial = False
            board.unmake(undo)
        if not trial.terminal and -trial.utility <= alpha:
            self.lmr_cuts += 1
            return _Line(-trial.utility, _Variation(move.bit_length() - 1, trial.pv), False, False, False)
        return None

    def play(self, move: int, side: Color, other: Color, depth: int, alpha: int, beta: int) -> _Line:
        board = self.board
        undo = board.make(side, move, board.flips(side, move))
        try:
            line = self.descend(other, depth - 1, -beta, -alpha)
        finally:
            board.unmake(undo)
        return _Line(-line.utility, _Variation(move.bit_length() - 1, line.pv),
                     line.terminal, line.solved, line.pv_complete)

    def negamax(
        self, side: Color, depth: int, alpha: int, beta: int, moves: int | None = None,
    ) -> _Line:
        self.check_stop()
        self.nodes += 1
        board = self.board
        other = opponent(side)
        key = board.key(side) if self.table.buckets and depth >= 2 else None
        entry = self.table.get(key) if key is not None else None
        # Read stored values on scouts; on the PV, search a full window to
        # retain a legal continuation. Ordering can use a different depth.
        if (entry is not None and not entry.selective and entry.depth == depth and beta - alpha == 1
                and (entry.bound == "exact"
                     or entry.bound == "lower" and entry.utility >= beta
                     or entry.bound == "upper" and entry.utility <= alpha)):
            self.tt_cutoffs += 1
            return _Line(entry.utility, _Variation(entry.square, None), entry.terminal, entry.solved, False)

        after_pass = moves is not None
        if moves is None:
            moves = board.legal(side)
        if not moves:
            other_moves = board.legal(other)
            if other_moves:
                line = self.negamax(other, depth, -beta, -alpha, other_moves)
                return line._replace(utility=-line.utility)
            return self.terminal_line(self.disc_difference(side))
        if not depth:
            return _Line(self.eval.score(side, moves, board.legal(other)), None, False, False, True)

        original_alpha = alpha
        original_lmr_cuts = self.lmr_cuts
        best = _Line(-_INFINITY, None, False, True, True)
        solved = True
        first = 1 << entry.square if entry is not None else 0
        ordered = (self.ordered(moves, first) if self.history is None
                   else self.ordered_adaptively(moves, first, side, other, depth))
        can_reduce = (self.lmr_enabled and not self.lmr_trial and not after_pass and depth >= 4 and beta - alpha == 1
                      and moves.bit_count() >= 6 and board.empty.bit_count() >= max(16, depth + 6)
                      and -2048 < alpha < 2048)
        if can_reduce:
            # Protect anchors and the squares next to an empty anchor.
            anchors = board.geometry.anchors
            must_search = anchors | board.geometry.neighbors(anchors & board.empty)
        move_number = 0
        for move in ordered:
            line = None
            if can_reduce:
                move_number += 1
                if move_number > 3 and not move & must_search:
                    line = self.reduced_scout(move, side, other, depth, alpha, beta)
            if line is None:
                line = self.pvs(move, side, other, depth, alpha, beta, best.pv is None)
            if line.utility > best.utility:
                best = line
            solved &= line.solved
            alpha = max(alpha, best.utility)
            if alpha >= beta:
                if self.history is not None and depth >= 2:
                    history_key = side, move.bit_length() - 1
                    prior = self.history.get(history_key, 0)
                    bonus = min(16, depth * depth)
                    self.history[history_key] = prior + bonus - prior * bonus // 32
                break

        if key is not None:
            assert best.pv is not None
            self.table.put(_Entry(
                key, depth, best.utility, best.pv.square, _bound(best.utility, original_alpha, beta),
                best.terminal, solved, self.table.generation, self.lmr_cuts != original_lmr_cuts,
            ))
        return best._replace(solved=solved) if solved != best.solved else best

    def terminal_utility(self, difference: int) -> int:
        utility = -difference if self.victory is Victory.LEAST else difference
        if self.wdl:
            return (utility > 0) - (utility < 0)
        return utility if not utility else utility + (_WIN_VALUE if utility > 0 else -_WIN_VALUE)

    def terminal_line(self, difference: int, pv: _Variation | None = None) -> _Line:
        return _Line(self.terminal_utility(difference), pv, True, True, True)

    def native_exact_line(
        self, position: Position, depth: int, passed: Color | None,
    ) -> tuple[_Line, str, str | None] | None:
        from .ex_core import MAX_EXACT_EMPTIES, available_core

        board = self.board
        if board.empty.bit_count() > MAX_EXACT_EMPTIES:
            return None
        self.check_stop()
        core = available_core()
        if core is None:
            return None
        self.check_stop()
        stop_at = min(self.deadline, self.probe_deadline or self.deadline)
        # The generic ABI cannot be interrupted inside the FFI call. Bound
        # the probe well below the worker's stop grace and leave time for Python.
        remaining_ms = (stop_at - monotonic()) * 1000
        budget_ms = min(_NATIVE_PROBE_MS, remaining_ms / 4)
        if budget_ms < 1:
            return None
        self.native_attempts += 1
        try:
            reply = core.solve_exact(position, budget_ms=budget_ms)
        except (OSError, ValueError):
            return None
        self.check_stop()
        self.native_nodes += reply.nodes
        if reply.status != "complete" or reply.scoring != _DISC_SCORING or reply.score is None or not reply.pv:
            return None
        if (reply.pv[0] is None) != (passed is not None):
            return None

        squares = []
        undos = []
        turn = position.side_to_move
        try:
            for move in reply.pv:
                self.check_stop()
                other = opponent(turn)
                if move is None:
                    if board.legal(turn) or not board.legal(other):
                        return None
                else:
                    square = position.topology.index_at(move)
                    bit = 1 << square
                    flips = board.flips(turn, bit)
                    if not flips or len(squares) >= depth:
                        return None
                    squares.append(square)
                    undos.append(board.make(turn, bit, flips))
                turn = other
            difference = self.disc_difference(position.side_to_move)
            if not squares or difference != reply.score or board.legal(turn) or board.legal(opponent(turn)):
                return None
        except ValueError:
            return None
        finally:
            for undo in reversed(undos):
                board.unmake(undo)

        self.check_stop()
        pv = None
        for square in reversed(squares):
            pv = _Variation(square, pv)
        self.native_solved += 1
        return self.terminal_line(-difference if passed is not None else difference, pv), reply.backend, core.search_revision

    def ordered_endgame(self, moves: int, first: int) -> Iterator[int]:
        first &= moves
        if first:
            yield first
        moves ^= first
        anchors = moves & self.board.geometry.anchors
        if self.victory is Victory.MOST:
            yield from _bits(anchors)
        moves ^= anchors
        odd = moves & (self.endgame_odd or 0)
        yield from _bits(odd)
        yield from _bits(moves ^ odd)
        if self.victory is Victory.LEAST:
            yield from _bits(anchors)

    def last_square(self, side: Color, other: Color) -> _Line:
        board = self.board
        empty = board.empty & self.eval.active
        difference = self.disc_difference(side)
        own_take = board.flips(side, empty).bit_count()
        if own_take:
            return self.terminal_line(difference + 2 * own_take + 1, _Variation(empty.bit_length() - 1, None))
        other_take = board.flips(other, empty).bit_count()
        if other_take:
            return self.terminal_line(difference - 2 * other_take - 1, _Variation(empty.bit_length() - 1, None))
        return self.terminal_line(difference)

    def stable_cutoff(self, side: Color, alpha: int, beta: int) -> int | None:
        own, theirs = self.board.discs(side)
        anchors = self.board.geometry.anchors
        minimum = 2 * (own & anchors).bit_count() - self.endgame_capacity
        maximum = self.endgame_capacity - 2 * (theirs & anchors).bit_count()
        if self.victory is Victory.LEAST:
            minimum, maximum = maximum, minimum
        lower, upper = self.terminal_utility(minimum), self.terminal_utility(maximum)
        if lower >= beta:
            return lower
        return upper if upper <= alpha else None

    def solve_endgame(
        self, side: Color, depth: int, alpha: int, beta: int, moves: int | None = None,
    ) -> _Line:
        self.check_stop()
        self.nodes += 1
        self.endgame_nodes += 1
        if depth == 0:
            return self.terminal_line(self.disc_difference(side))
        other = opponent(side)
        if depth == 1:
            return self.last_square(side, other)

        board = self.board
        key = board.key(side) if self.table.buckets else None
        entry = self.table.get(key) if key is not None else None
        scout = beta - alpha == 1
        if (entry is not None and entry.depth == depth and scout
                and (entry.bound == "exact" or entry.bound == "lower" and entry.utility >= beta
                     or entry.bound == "upper" and entry.utility <= alpha)):
            self.tt_cutoffs += 1
            return _Line(entry.utility, _Variation(entry.square, None), True, True, False)

        if moves is None:
            moves = board.legal(side)
        if not moves:
            replies = board.legal(other)
            if replies:
                line = self.solve_endgame(other, depth, -beta, -alpha, replies)
                return line._replace(utility=-line.utility)
            return self.terminal_line(self.disc_difference(side))

        if scout and depth >= 4 and self.board.geometry.anchors.bit_count() >= 8:
            limit = self.stable_cutoff(side, alpha, beta)
            if limit is not None:
                self.endgame_stable_cutoffs += 1
                return _Line(limit, _Variation((moves & -moves).bit_length() - 1, None), True, True, False)

        original_alpha = alpha
        best = _Line(-_INFINITY, None, True, True, True)
        first = 1 << entry.square if entry is not None else 0
        for move in self.ordered_endgame(moves, first):
            if depth <= 4:
                line = self.play(move, side, other, depth, alpha, beta)
            else:
                line = self.pvs(move, side, other, depth, alpha, beta, best.pv is None)
            if line.utility > best.utility:
                best = line
            alpha = max(alpha, best.utility)
            if alpha >= beta:
                break
        if key is not None:
            assert best.pv is not None
            self.table.put(_Entry(key, depth, best.utility, best.pv.square, _bound(best.utility, original_alpha, beta),
                                  True, True, self.table.generation))
        return best

    def pvs(
        self, move: int, side: Color, other: Color, depth: int, alpha: int, beta: int, first: bool,
    ) -> _Line:
        if first or beta - alpha == 1:
            return self.play(move, side, other, depth, alpha, beta)
        trial = self.play(move, side, other, depth, alpha, alpha + 1)
        if alpha < trial.utility < beta:
            return self.play(move, side, other, depth, alpha, beta)
        return trial

    def root(
        self, moves: int, side: Color, other: Color, depth: int,
        candidate_range: CandidateRange, previous: tuple[int, ...], *,
        window: tuple[int, int] | None = None,
    ) -> tuple[list[_Line], tuple[int, ...], bool]:
        self.table.generation += 1
        if self.endgame_odd is not None:
            order = tuple(self.ordered_endgame(moves, previous[0] if previous else 0))
        elif self.wide_root_enabled and not previous and moves.bit_count() >= 80:
            order = self.ordered_wide_root(moves, side)
        else:
            order = previous or tuple(self.ordered(moves))
        lines = []
        alpha, beta = (-_INFINITY, _INFINITY) if window is None else window
        best_move = candidate_range is CandidateRange.BEST_MOVE
        for move in order:
            self.check_stop()
            if best_move:
                line = self.pvs(move, side, other, depth, alpha, beta, not lines)
                alpha = max(alpha, line.utility)
            else:
                line = self.play(move, side, other, depth, -_INFINITY, _INFINITY)
            lines.append(line)
            if alpha >= beta:
                break
        solved = len(lines) == len(order) and all(line.solved for line in lines)
        # In best-move mode a tied fail-low may only have an upper bound.
        ranked = sorted(zip(order, lines), key=lambda item: -item[1].utility)
        subsequent = tuple(move for move, _ in ranked)
        if best_move:
            return [ranked[0][1]], subsequent, solved
        lines = [line for _, line in sorted(ranked, key=lambda item: (-item[1].utility, item[0]))]
        return lines, subsequent, solved

    def root_iteration(
        self, moves: int, side: Color, other: Color, depth: int, candidate_range: CandidateRange,
        previous: tuple[int, ...], window: tuple[int, int] | None, metrics: SearchMetrics | None,
    ) -> tuple[list[_Line], tuple[int, ...], bool]:
        if window is not None:
            if metrics is not None:
                metrics.aspiration_attempts += 1
            lines, rank, solved = self.root(moves, side, other, depth, candidate_range, previous, window=window)
            low, high = window
            utility = lines[0].utility
            if low < utility < high:
                return lines, rank, solved
            if metrics is not None:
                if utility <= low:
                    metrics.aspiration_fail_low += 1
                else:
                    metrics.aspiration_fail_high += 1
        # A failed window only established a bound. Repeat the entire root at
        # the same depth before exposing candidates or a new checkpoint.
        return self.root(moves, side, other, depth, candidate_range, previous)


def _bound(value: int, alpha: int, beta: int) -> str:
    if value <= alpha:
        return "upper"
    return "lower" if value >= beta else "exact"


def _root_candidate(
    line: _Line, search: _Search, depth: int, sign: int, selective: bool = False,
) -> ExCandidate:
    geometry = search.board.geometry
    tail = line.pv
    pv: list[Coordinate] = []
    while tail is not None:
        pv.append(geometry.coordinates(tail.square))
        tail = tail.tail
    if search.wdl:
        kind, scoring_id, score = "win_draw_loss", _WDL_SCORING, line.utility
    elif line.terminal:
        kind = "exact_disc_difference" if line.solved and not selective else "terminal_line_disc_difference"
        scoring_id = _DISC_SCORING
        score = line.utility
        if score:
            score -= _WIN_VALUE if score > 0 else -_WIN_VALUE
        if search.victory is Victory.LEAST:
            score = -score
    else:
        kind, scoring_id, score = "ex_points", search.eval.scoring_id, line.utility
    return ExCandidate(
        pv[0], sign * score, tuple(pv), value_kind=kind, scoring_id=scoring_id, depth=depth,
        bound="exact" if not selective and (line.solved or not line.terminal) else None,
        completeness="exact" if line.solved and not selective else "estimated", pv_complete=line.pv_complete,
    )


def _iteration_result(
    lines: list[_Line], depth: int, solved: bool, position: Position, passed: Color | None,
    search: _Search, requested_scoring: str | None, candidate_range: CandidateRange, legal_count: int,
    *, selective: bool, backend: str, search_policy: str, search_revision: str | None,
) -> EngineResult:
    sign = -1 if passed is not None else 1
    candidates = tuple(_root_candidate(line, search, depth, sign, selective) for line in lines)
    best = candidates[0]
    kind, scoring, score, bound = best.value_kind, best.scoring_id, best.score, best.bound
    if kind == "exact_disc_difference" and not solved:
        kind, bound = "terminal_line_disc_difference", None
    status = "complete"
    completeness = "exact" if solved and not selective else "estimated"
    if requested_scoring in (_DISC_SCORING, _WDL_SCORING) and scoring != requested_scoring:
        status = "incomplete"
        kind, scoring, score, bound, completeness = "uncomputed", requested_scoring, None, None, "uncomputed"
    elif requested_scoring == _DISC_SCORING and not solved:
        status = "incomplete"
    return EngineResult(
        candidates, kind, position.side_to_move, scoring, "search", status, depth,
        score=score, passed=passed, bound=bound, completeness=completeness,
        asset_id=search.eval.asset_id,
        candidate_range=candidate_range, legal_count=legal_count, pv_complete=best.pv_complete,
        selective=selective, backend=backend, search_policy=search_policy, search_revision=search_revision,
    )


def _endgame_scale(
    *, empties: int, depth: int, last_ms: float, nodes: int, previous_nodes: int,
    time_left_ms: float, legal_count: int, master: bool, allow_wdl: bool,
) -> str | None:
    if empties <= depth:
        return None
    # Start the small solves directly. Beyond that, project the observed
    # last-iteration cost and growth. Predictions never certify a result.
    if empties <= (10 if master else 9):
        return _DISC_SCORING
    if depth < max(3, empties - 10) or empties > (22 if master else 17) or previous_nodes == 0:
        return None
    growth = max(1.45, min(9.0, nodes / previous_nodes))
    forecast = max(0.05, last_ms) * growth ** (empties - depth)
    if forecast <= 0.65 * time_left_ms:
        return _DISC_SCORING
    if allow_wdl and legal_count > 1 and forecast <= 3.0 * time_left_ms:
        return _WDL_SCORING
    return None


def _aspiration_window(previous_estimate: int, estimate_delta: int) -> tuple[int, int]:
    width = min(384, max(96, 32 + 2 * abs(estimate_delta)))
    return previous_estimate - width, previous_estimate + width


def _terminal(
    position: Position, candidate_range: CandidateRange, difference: int, requested: str | None = None,
) -> EngineResult:
    wdl = requested == _WDL_SCORING
    utility = -difference if position.victory is Victory.LEAST else difference
    return EngineResult(
        (), "win_draw_loss" if wdl else "terminal_disc_difference", position.side_to_move,
        _WDL_SCORING if wdl else _DISC_SCORING, "rules", "complete", 0,
        score=((utility > 0) - (utility < 0)) if wdl else difference, bound="exact", completeness="exact",
        candidate_range=candidate_range, legal_count=0, pv_complete=True,
    )


def _fallback(
    position: Position, candidate_range: CandidateRange, scoring: str, status: str,
    coordinate: Coordinate | None, passed: Color | None, legal_count: int | None,
    backend: str | None = None,
) -> EngineResult:
    # Geometry construction may exhaust the budget. The rules-only fallback
    # discovers one placement and does no scored search or PV work.
    if status != "cancelled" and coordinate is None:
        side = position.side_to_move
        move = next(iter_legal_moves(position.topology, position.stones, side), None)
        if move is None:
            move = next(iter_legal_moves(position.topology, position.stones, opponent(side)), None)
            if move is None:
                diff = position.stones.count(side) - position.stones.count(opponent(side))
                return _terminal(position, candidate_range, diff, scoring)
            passed = side
        coordinate = move.coordinate
    candidates = (Candidate(coordinate, 0),) if coordinate is not None and status != "cancelled" else ()
    return EngineResult(
        candidates, "uncomputed", position.side_to_move, scoring, "fallback" if candidates else "search",
        status, None, passed=passed, completeness="uncomputed",
        candidate_range=candidate_range, legal_count=legal_count, pv_complete=False, backend=backend,
        search_policy="first-legal" if candidates else None, search_revision="ex-first-legal-r1" if candidates else None,
    )


def search_ex(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
    retain_completed_on_cancel: bool = False,
    scoring_id: str | None = None,
    on_checkpoint: Callable[[float, EngineResult], None] | None = None,
    candidate_range: CandidateRange = CandidateRange.ALL_CANDIDATES,
    fixed_depth: int | None = None,
    evaluation_version: int | None = None,
    table_limit: int | None = None,
    metrics: SearchMetrics | None = None,
    deadline: float | None = None,
    experiment: SearchExperiment | None = None,
    native_preferred: Coordinate | None = None,
) -> EngineResult:
    """Search one position with a shared deadline and complete root checkpoints."""
    if profile.engine_id is not EngineId.EX:
        raise ValueError("EX search requires an EX profile.")
    if profile.engine_version not in EX_ENGINE_VERSIONS:
        raise ValueError("Unknown EX engine version.")
    if fixed_depth is not None and not 1 <= fixed_depth <= _MAX_DEPTH:
        raise ValueError(f"Fixed depth must be between 1 and {_MAX_DEPTH} placements.")
    candidate_range = CandidateRange(candidate_range)
    started = monotonic()
    own_deadline = started + profile.budget_ms / 1000
    deadline = own_deadline if deadline is None else min(deadline, own_deadline)
    native_profile = profile.engine_version == EX_NATIVE_VERSION
    if native_profile and evaluation_version in (None, 3) and experiment is None and table_limit is None:
        from .native_search import search_native_ex

        result = search_native_ex(
            position, deadline=deadline, depth_limit=fixed_depth or profile.level or _MAX_DEPTH,
            scope=candidate_range, requested_scoring=scoring_id, fixed=fixed_depth is not None, cancelled=cancelled,
            retain_completed_on_cancel=retain_completed_on_cancel, on_checkpoint=on_checkpoint,
            metrics=metrics, preferred=native_preferred,
        )
        if result is not None:
            return result
    if native_profile:
        profile = python_ex_profile(profile)
    experimental_profile = profile.engine_version == EX_EXPERIMENTAL_VERSION
    if experimental_profile and experiment is None:
        experiment = _EXPERIMENTAL_PRESET
    use_native = (experiment is not None and experiment.native_exact and fixed_depth is None
                  and candidate_range is CandidateRange.BEST_MOVE and scoring_id in (None, _DISC_SCORING))
    python_backend = "ex-python-fallback" if native_profile else _PYTHON_BACKEND
    python_policy = EX_TRIAL_POLICY if experimental_profile else EX_PYTHON_POLICY
    python_revision = EX_PYTHON_SEARCH_REVISION
    if (experiment != (_EXPERIMENTAL_PRESET if experimental_profile else None) or table_limit is not None
            or evaluation_version not in (None, ex_evaluation_version(profile))):
        # An ad hoc benchmark has no registered production policy.
        python_policy, python_revision = "ex-python-research", None
    version = ex_evaluation_version(profile) if evaluation_version is None else evaluation_version
    requested = scoring_id or f"ex_pt_v{version}_{position.victory.value}"
    passed = first = last = search = legal_count = None
    status = "complete"
    try:
        search = _Search(position, deadline, cancelled, version, table_limit, experiment)
        board = search.board
        side = position.side_to_move
        other = opponent(side)
        moves, opposing = board.legal(side), board.legal(other)
        if not moves:
            if not opposing:
                return _terminal(position, candidate_range, search.disc_difference(side), scoring_id)
            passed, side, other, moves, opposing = side, other, side, opposing, moves
        legal_count = moves.bit_count()
        first = board.geometry.coordinates(next(search.ordered(moves)).bit_length() - 1)
        search.eval = Evaluation(board, position.victory, version, moves, opposing, check_stop=search.check_stop)
        empties = (board.empty & search.eval.active).bit_count()
        preset = python_ex_profile(profile)
        adaptive = (
            fixed_depth is None and profile.engine_version in (EX_ENGINE_VERSION, EX_EXPERIMENTAL_VERSION)
            and profile.difficulty_id in _UPPER and profile.level == preset.level
            and profile.search_mode == preset.search_mode and scoring_id != _WDL_SCORING
        )
        depth_limit = fixed_depth or profile.level or 80
        if adaptive and experiment is not None and experiment.budget_depth:
            depth_limit = _MAX_DEPTH
        cap = min(empties, depth_limit, _MAX_DEPTH)
        use_aspiration = (
            experiment is not None and experiment.aspiration_window and scoring_id is None
            and candidate_range is CandidateRange.BEST_MOVE and 2 <= legal_count <= 64
        )
        use_endgame = experiment is not None and experiment.endgame_solver
        game_estimate = scoring_id is None and candidate_range is CandidateRange.BEST_MOVE
        search.wide_root_enabled = game_estimate and experiment is not None and experiment.wide_root_ordering
        use_lmr = (game_estimate and adaptive and experiment is not None and experiment.late_move_reductions
                   and position.victory is Victory.MOST and board.geometry.width == board.geometry.height == 8
                   and board.geometry.playable.bit_count() == 64)
        master = profile.difficulty_id is DifficultyId.MASTER
        depth, previous, previous_nodes = 1, (), 0
        previous_estimate, estimate_delta = None, 0
        adaptive_attempted = False
        next_scale = _WDL_SCORING if scoring_id == _WDL_SCORING and empties <= cap else None
        if metrics is not None:
            metrics.preprocess_ms = (monotonic() - started) * 1000
        while depth <= cap or next_scale is not None:
            exact_attempt = next_scale is not None
            current_depth = empties if exact_attempt else depth
            iteration_start, before_nodes = monotonic(), search.nodes
            before_lmr_cuts = search.lmr_cuts
            search.lmr_enabled = use_lmr and not exact_attempt and current_depth < empties
            # A forecast can underestimate the cost on a wider endgame.
            # Preserve most of the budget for iterative deepening unless a
            # WDL certificate already guarantees the applied move.
            direct = empties <= (10 if master else 9)
            has_wdl = last is not None and last.value_kind == "win_draw_loss"
            if exact_attempt and not direct and not has_wdl and scoring_id != _WDL_SCORING:
                available = deadline - iteration_start
                search.probe_deadline = iteration_start + min(0.3, 0.15 * available)
            window = None
            if (use_aspiration and not exact_attempt and previous_estimate is not None
                    and 4 <= current_depth < empties):
                window = _aspiration_window(previous_estimate, estimate_delta)
            try:
                search.set_scale(next_scale == _WDL_SCORING, metrics is not None,
                                 endgame=use_endgame and current_depth == empties)
                backend, policy, revision = python_backend, python_policy, python_revision
                native = None
                if use_native and last is not None and current_depth == empties and not search.wdl:
                    native = search.native_exact_line(position, current_depth, passed)
                if native is None:
                    lines, previous, solved = search.root_iteration(
                        moves, side, other, current_depth, candidate_range, previous, window, metrics,
                    )
                else:
                    line, backend, revision = native
                    policy = "ex-native-exact"
                    lines, solved = [line], True
            except _SearchStopped as stop:
                if stop.args[0] != "probe_timeout":
                    raise
                next_scale = None
                continue
            finally:
                search.probe_deadline = None
            output = _iteration_result(lines, current_depth, solved, position, passed, search, scoring_id,
                                       candidate_range, legal_count, selective=search.lmr_cuts != before_lmr_cuts,
                                       backend=backend, search_policy=policy, search_revision=revision)
            completed_at = monotonic()
            if completed_at >= deadline:
                raise _SearchStopped("timeout")
            if use_aspiration:
                estimate = lines[0].utility if output.value_kind == "ex_points" else None
                estimate_delta = (
                    estimate - previous_estimate if estimate is not None and previous_estimate is not None else 0
                )
                previous_estimate = estimate
            if not (search.wdl and not solved):
                last = output
                if metrics is not None:
                    metrics.completed_ms = (completed_at - started) * 1000
                if on_checkpoint is not None:
                    on_checkpoint(completed_at, last)
            search.check_cancelled()
            if exact_attempt:
                if search.wdl and scoring_id != _WDL_SCORING:
                    next_scale = _DISC_SCORING
                    continue
                break
            if solved:
                break
            nodes = search.nodes - before_nodes
            if adaptive and not adaptive_attempted:
                next_scale = _endgame_scale(
                    empties=empties, depth=depth, last_ms=(completed_at - iteration_start) * 1000,
                    nodes=nodes, previous_nodes=previous_nodes, time_left_ms=(deadline - completed_at) * 1000,
                    legal_count=legal_count, master=master,
                    allow_wdl=candidate_range is CandidateRange.BEST_MOVE and scoring_id is None,
                )
                adaptive_attempted = next_scale is not None
            previous_nodes = nodes
            depth += 1
    except _SearchStopped as stop:
        status = stop.args[0]
    finally:
        if metrics is not None and search is not None:
            search.export_metrics(metrics)

    if status == "cancelled" and not retain_completed_on_cancel:
        last = None
    if last is None:
        return _fallback(position, candidate_range, requested, status, first, passed, legal_count, python_backend)
    if status == "cancelled":
        return replace(last, status="partial")
    if status == "timeout" and last.status != "incomplete":
        return replace(last, status="timeout")
    return last
