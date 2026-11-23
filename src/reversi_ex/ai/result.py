"""Shared engine results expressed from the original position's turn."""

from dataclasses import dataclass

from ..domain.board import Color, Coordinate


@dataclass(frozen=True, slots=True)
class Candidate:
    move: Coordinate
    score: int
    pv: tuple[Coordinate, ...] = ()


@dataclass(frozen=True, slots=True)
class EngineResult:
    """Scores use perspective; candidates are ranked for the player who can move.

    After a forced pass, passed identifies the original player and the moves
    belong to the opponent. PVs contain placements in play order. The root
    score is absent when no evaluated result is available.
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
