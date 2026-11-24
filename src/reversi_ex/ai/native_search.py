"""Product result mapping for the C++ full-width EX search."""

from collections.abc import Callable
from dataclasses import replace
from time import monotonic
from typing import TYPE_CHECKING

from ..domain import Coordinate, Position, Victory
from ..domain.board import opponent
from .bitboard import BitBoard
from .ex_core import MidgameSnapshot, available_core
from .profiles import EX_NATIVE_ASSET
from .result import EX_POINT_LIMIT, CandidateRange, EngineResult, ExCandidate

if TYPE_CHECKING:
    from .search import SearchMetrics

_WIN_VALUE = EX_POINT_LIMIT + 1
_ACTUAL_DISCS = "actual_discs"


def _discs(utility: int, position: Position) -> int:
    if utility:
        utility -= _WIN_VALUE if utility > 0 else -_WIN_VALUE
    return -utility if position.victory is Victory.LEAST else utility


class _CheckpointVerifier:
    def __init__(self, position: Position, check_stop: Callable[[], None]) -> None:
        self.position = position
        self.check_stop = check_stop
        self.board = BitBoard(position, check_stop=check_stop)
        self.mover = position.side_to_move
        self.moves = self.board.legal(self.mover)
        self.passed = None
        if not self.moves:
            other = opponent(self.mover)
            self.moves = self.board.legal(other)
            if self.moves:
                self.passed, self.mover = self.mover, other

    def verify(self, snapshot: MidgameSnapshot) -> None:
        board = self.board
        if snapshot.passed is not self.passed or snapshot.legal_count != self.moves.bit_count():
            raise OSError("Native EX checkpoint has the wrong root moves or pass.")
        if not snapshot.candidates:
            if _discs(snapshot.utility, self.position) != self._margin(self.mover):
                raise OSError("Native EX returned the wrong terminal margin.")
            return
        previous = None
        for line in snapshot.candidates:
            self.check_stop()
            bit = 1 << self.position.topology.index_at(line.move)
            if (not bit & self.moves or previous is not None and line.utility > previous
                    or (line.solved and not line.terminal)
                    or (line.terminal != (abs(line.utility) > EX_POINT_LIMIT) and line.utility != 0)
                    or snapshot.solved and not line.solved):
                raise OSError("Native EX returned an invalid ranked candidate.")
            previous = line.utility
            if len(line.pv) == 1 and not (line.terminal and line.pv_complete):
                continue
            side = self.mover
            undos = []
            try:
                for move in line.pv:
                    self.check_stop()
                    bit = 1 << self.position.topology.index_at(move)
                    flips = board.flips(side, bit)
                    if not flips and not board.legal(side):
                        side = opponent(side)
                        flips = board.flips(side, bit)
                    if not flips:
                        raise OSError("Native EX returned an illegal principal variation.")
                    undos.append(board.make(side, bit, flips))
                    side = opponent(side)
                if line.terminal and line.pv_complete and (
                    board.legal(side) or board.legal(opponent(side))
                    or _discs(line.utility, self.position) != self._margin(self.mover)
                ):
                    raise OSError("Native EX's complete variation does not prove its terminal margin.")
            finally:
                for undo in reversed(undos):
                    board.unmake(undo)

    def _margin(self, side) -> int:
        own, other = self.board.discs(side)
        return own.bit_count() - other.bit_count()


def _result(
    snapshot: MidgameSnapshot, position: Position, scope: CandidateRange, requested: str | None, backend: str,
) -> EngineResult:
    sign = -1 if snapshot.passed is not None else 1
    selective = snapshot.selective
    estimated_scoring = f"ex_pt_v6_{position.victory.value}"
    candidates = []
    for line in snapshot.candidates:
        kind, scoring, score = "ex_points", estimated_scoring, line.utility
        if line.terminal:
            kind = "exact_disc_difference" if line.solved and not selective else "terminal_line_disc_difference"
            scoring, score = _ACTUAL_DISCS, _discs(line.utility, position)
        candidates.append(ExCandidate(
            line.move, sign * score, line.pv, value_kind=kind, scoring_id=scoring, depth=snapshot.depth,
            bound="exact" if not selective and (line.solved or not line.terminal) else None,
            completeness="exact" if line.solved and not selective else "estimated", pv_complete=line.pv_complete,
        ))
    if not candidates:
        return EngineResult(
            (), "terminal_disc_difference", position.side_to_move, _ACTUAL_DISCS, "rules", "complete", 0,
            score=_discs(snapshot.utility, position), bound="exact", completeness="exact", asset_id=EX_NATIVE_ASSET,
            candidate_range=scope, legal_count=0, pv_complete=True, backend=backend,
        )
    best = candidates[0]
    kind, scoring, score, bound = best.value_kind, best.scoring_id, best.score, best.bound
    status, completeness = "complete", "exact" if snapshot.solved and not selective else "estimated"
    if kind == "exact_disc_difference" and not snapshot.solved:
        kind, bound = "terminal_line_disc_difference", None
    if requested == _ACTUAL_DISCS and scoring != requested:
        status, completeness = "incomplete", "uncomputed"
        kind, scoring, score, bound = "uncomputed", requested, None, None
    elif requested == _ACTUAL_DISCS and (not snapshot.solved or selective):
        status = "incomplete"
    return EngineResult(
        tuple(candidates), kind, position.side_to_move, scoring, "search", status, snapshot.depth,
        score=score, passed=snapshot.passed, bound=bound, completeness=completeness,
        asset_id=EX_NATIVE_ASSET, candidate_range=scope, legal_count=snapshot.legal_count,
        pv_complete=best.pv_complete, selective=selective, backend=backend,
    )


def search_native_ex(
    position: Position, *, deadline: float, depth_limit: int, scope: CandidateRange, requested_scoring: str | None = None,
    fixed: bool = False, cancelled: Callable[[], bool] | None = None, retain_completed_on_cancel: bool = False,
    on_checkpoint: Callable[[float, EngineResult], None] | None = None, metrics: "SearchMetrics | None" = None,
    preferred: Coordinate | None = None, node_limit: int = 0, policy: int = 0,
) -> EngineResult | None:
    """Return a legal completed checkpoint, or allow the caller to use Python."""
    if requested_scoring not in (None, _ACTUAL_DISCS):
        return None
    started = monotonic()
    core = available_core()
    if core is None or not core.has_midgame:
        return None
    backend = f"ex-native-{core.variant}-v2"
    last: EngineResult | None = None
    verifier: _CheckpointVerifier | None = None

    def check_stop() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError
        if monotonic() >= deadline:
            raise TimeoutError

    def receive(completed: float, snapshot: MidgameSnapshot) -> None:
        nonlocal last, verifier
        if last is not None and snapshot.depth <= last.depth:
            raise OSError("Native EX repeated or reversed a checkpoint depth.")
        check_stop()
        if verifier is None:
            verifier = _CheckpointVerifier(position, check_stop)
        verifier.verify(snapshot)
        result = _result(snapshot, position, scope, requested_scoring, backend)
        check_stop()
        last = result
        if metrics is not None:
            metrics.nodes = snapshot.nodes
            metrics.tt_hits = snapshot.tt_hits
            metrics.tt_cutoffs = snapshot.tt_cutoffs
            metrics.completed_ms = (completed - started) * 1000
        if on_checkpoint is not None:
            on_checkpoint(monotonic(), result)

    try:
        status = core.search_midgame(
            position, deadline=deadline, depth_limit=depth_limit, all_candidates=scope is CandidateRange.ALL_CANDIDATES,
            on_snapshot=receive, fixed=fixed, cancelled=cancelled, node_limit=node_limit, preferred=preferred, policy=policy,
        )
    except InterruptedError:
        return replace(last, status="partial") if last is not None and retain_completed_on_cancel else None
    except TimeoutError:
        return replace(last, status="timeout") if last is not None and last.status != "incomplete" else last
    except (OSError, ValueError):
        return replace(last, status="partial") if last is not None else None
    if last is None:
        return None
    if status == "cancelled":
        return replace(last, status="partial") if retain_completed_on_cancel else None
    if status == "timeout" and last.status != "incomplete":
        return replace(last, status="timeout")
    if status not in ("complete", "timeout"):
        return replace(last, status="partial")
    return last
