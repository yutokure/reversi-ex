"""Pure EXP calculation from the finalized match and the opponent's last profile."""

from dataclasses import dataclass
from enum import StrEnum

from reversi_ex.ai.profiles import DifficultyId
from reversi_ex.domain import Cell, MatchResult, Position, Victory

from .configuration import MatchSettings
from .match import MatchEnded

_WIN_MULTIPLIER_TENTHS = {
    DifficultyId.VERY_EASY: 5,
    DifficultyId.EASY: 10,
    DifficultyId.NORMAL: 14,
    DifficultyId.HARD: 20,
    DifficultyId.VERY_HARD: 30,
    DifficultyId.MASTER: 30,
}


class RewardOutcome(StrEnum):
    WIN = "win"
    DRAW = "draw"
    LOSS = "loss"


@dataclass(frozen=True, slots=True)
class ExpReward:
    match_id: str
    event_id: str
    outcome: RewardOutcome
    exp: int


def _outcome(result: MatchResult, human: Cell) -> RewardOutcome:
    if result.winner is None:
        return RewardOutcome.DRAW
    return RewardOutcome.WIN if result.winner is human else RewardOutcome.LOSS


def match_reward(
    ended: MatchEnded, initial_position: Position, settings: MatchSettings,
) -> ExpReward | None:
    if (settings.black is None) == (settings.white is None):
        return None
    human = Cell.BLACK if settings.black is None else Cell.WHITE
    ai = settings.black or settings.white
    outcome = _outcome(ended.result, human)
    width, height = initial_position.topology.width, initial_position.topology.height
    base = max(80, width * height // 4)
    exp = 0
    if outcome is RewardOutcome.WIN:
        multiplier = _WIN_MULTIPLIER_TENTHS[ai.profile.difficulty_id]
        victory_multiplier = 15 if ended.result.victory is Victory.LEAST else 10
        exp = base * multiplier * victory_multiplier // 100
    elif outcome is RewardOutcome.DRAW:
        exp = base * 3 // 10
    return ExpReward(ended.match_id, f"{ended.match_id}:{ended.sequence}:exp", outcome, exp)
