"""Shared engine results expressed from the original position's turn."""

from dataclasses import dataclass, field
from enum import StrEnum

from ..domain.board import Color, Coordinate

EX_POINT_LIMIT = 8191


class CandidateRange(StrEnum):
    BEST_MOVE = "best_move"
    ALL_CANDIDATES = "all_candidates"


@dataclass(frozen=True, slots=True)
class Candidate:
    move: Coordinate
    score: int
    pv: tuple[Coordinate, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ExCandidate(Candidate):
    """A complete root iteration's candidate, with its own scoring and proof."""

    value_kind: str
    scoring_id: str
    depth: int
    bound: str | None
    completeness: str
    pv_complete: bool | None = None


@dataclass(frozen=True, slots=True)
class EngineResult:
    """Scores use perspective; candidates are ranked for the player who can move.

    After a forced pass, passed identifies the original player and the moves
    belong to the opponent. PVs contain placements in play order. The root
    score is absent when no root value is available. An unresolved exact EX
    request may still carry evaluated candidates. An EX root with
    unresolved siblings can report the best terminal line's disc margin as
    terminal_line_disc_difference. Only exact_disc_difference certifies a
    searched position's optimal disc margin. An optional backend identifies
    which implementation computed the checkpoint.
    """

    candidates: tuple[Candidate, ...]
    value_kind: str
    perspective: Color
    scoring_id: str
    source: str
    status: str
    depth: int | None
    score: int | None = None
    passed: Color | None = None
    bound: str | None = None
    completeness: str | None = None
    asset_id: str | None = None
    candidate_range: CandidateRange | None = None
    legal_count: int | None = None
    pv_complete: bool | None = None
    selective: bool = False
    backend: str | None = None
    search_policy: str | None = None
    search_revision: str | None = field(default=None, kw_only=True)
    termination_reason: str | None = field(default=None, kw_only=True)

    def has_unresolved_proof(self, requested: str | None) -> bool:
        """A verified iteration exists, but the requested root proof is outstanding."""
        return (requested in ("actual_discs", "wdl") and self.scoring_id == requested
                and self.source == "search" and self.completeness != "exact"
                and bool(self.candidates) and isinstance(self.candidates[0], ExCandidate))
