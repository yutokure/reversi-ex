"""Independent profiles for the two seats and the analysis display."""

from dataclasses import dataclass, field

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from reversi_ex.domain import Cell, Color, opponent


@dataclass(frozen=True, slots=True)
class AiSeatConfig:
    profile: EngineProfile

    @classmethod
    def choose(cls, engine_id: EngineId | str, difficulty_id: DifficultyId | str) -> "AiSeatConfig":
        return cls(resolve_profile(engine_id, difficulty_id))


@dataclass(frozen=True, slots=True)
class AnalysisConfig:
    profile: EngineProfile
    visible: bool = False
    scoring_id: str | None = None

    @classmethod
    def choose(
        cls, engine_id: EngineId | str, difficulty_id: DifficultyId | str,
        *, visible: bool = False, scoring_id: str | None = None,
    ) -> "AnalysisConfig":
        return cls(resolve_profile(engine_id, difficulty_id), visible, scoring_id)


@dataclass(frozen=True, slots=True)
class MatchSettings:
    """None denotes a human seat. Each AI has its own effective profile."""

    black: AiSeatConfig | None = None
    white: AiSeatConfig | None = field(default_factory=lambda: AiSeatConfig.choose("ex", "normal"))
    analysis: AnalysisConfig = field(default_factory=lambda: AnalysisConfig.choose("ex", "master"))

    def seat(self, color: Color) -> AiSeatConfig | None:
        opponent(color)
        return self.black if color is Cell.BLACK else self.white
