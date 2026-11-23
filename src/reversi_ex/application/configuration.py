"""Independent profiles for the two seats and the analysis display."""

from dataclasses import dataclass, field, replace

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile, upgrade_ex_profile
from reversi_ex.domain import MODE_DEFINITIONS, Cell, Color, Mode, Victory, opponent


@dataclass(frozen=True, slots=True)
class AiSeatConfig:
    profile: EngineProfile

    @classmethod
    def choose(cls, engine_id: EngineId | str, difficulty_id: DifficultyId | str) -> "AiSeatConfig":
        return cls(resolve_profile(engine_id, difficulty_id))

    def for_new_search(self) -> "AiSeatConfig":
        profile = upgrade_ex_profile(self.profile)
        return self if profile == self.profile else replace(self, profile=profile)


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

    def for_new_search(self) -> "AnalysisConfig":
        # An explicit historical scoring scale selects its original engine.
        if self.scoring_id not in (None, "actual_discs", "wdl"):
            return self
        profile = upgrade_ex_profile(self.profile)
        return self if profile == self.profile else replace(self, profile=profile)


@dataclass(frozen=True, slots=True)
class MatchSettings:
    """None denotes a human seat. Each AI has its own effective profile."""

    black: AiSeatConfig | None = None
    white: AiSeatConfig | None = field(default_factory=lambda: AiSeatConfig.choose("ex", "normal"))
    analysis: AnalysisConfig = field(default_factory=lambda: AnalysisConfig.choose("ex", "master"))

    def seat(self, color: Color) -> AiSeatConfig | None:
        opponent(color)
        return self.black if color is Cell.BLACK else self.white

    def for_new_match(self) -> "MatchSettings":
        return replace(
            self,
            black=None if self.black is None else self.black.for_new_search(),
            white=None if self.white is None else self.white.for_new_search(),
            analysis=self.analysis.for_new_search(),
        )


@dataclass(frozen=True, slots=True)
class ModeSetup:
    """The next match's choices, independent of a running match."""

    mode: Mode
    width: int
    height: int
    victory: Victory
    settings: MatchSettings = field(default_factory=MatchSettings)

    def __post_init__(self) -> None:
        definition = MODE_DEFINITIONS[self.mode]
        definition.validate_dimensions(self.width, self.height)
        definition.select_victory(self.victory)

    @classmethod
    def defaults(cls, mode: Mode) -> "ModeSetup":
        definition = MODE_DEFINITIONS[mode]
        return cls(mode, *definition.default_size, definition.select_victory(None))
