"""Shared immutable board and rules for Reversi EX."""

from .board import DIRECTIONS, BoardTopology, Cell, Color, Coordinate, Position, Victory, opponent
from .modes import MODE_DEFINITIONS, Mode, ModeDefinition, assemble_dungeon_position, initial_position
from .rules import (
    Capture,
    DiscCounts,
    IllegalMove,
    MatchResult,
    Move,
    TurnResolution,
    apply_move,
    count_discs,
    iter_legal_moves,
    legal_moves,
    move_at,
    resolve_turn,
)

__all__ = [
    "DIRECTIONS",
    "MODE_DEFINITIONS",
    "BoardTopology",
    "Capture",
    "Cell",
    "Color",
    "Coordinate",
    "DiscCounts",
    "IllegalMove",
    "MatchResult",
    "Mode",
    "ModeDefinition",
    "Move",
    "Position",
    "TurnResolution",
    "Victory",
    "apply_move",
    "assemble_dungeon_position",
    "count_discs",
    "initial_position",
    "iter_legal_moves",
    "legal_moves",
    "move_at",
    "opponent",
    "resolve_turn",
]
