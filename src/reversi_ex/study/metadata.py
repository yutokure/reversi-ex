"""User-editable details for a saved research document."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class StudyMetadata:
    played_on: date | None = None
    black_player: str = ""
    white_player: str = ""
    tags: tuple[str, ...] = ()
    memo: str = ""

    def __post_init__(self) -> None:
        if self.played_on is not None and type(self.played_on) is not date:
            raise ValueError("A study date must be a calendar date.")
        if any(not isinstance(value, str) for value in (self.black_player, self.white_player, self.memo)):
            raise ValueError("Study players and memo must be text.")
        if not isinstance(self.tags, tuple) or any(not isinstance(tag, str) or not tag.strip() for tag in self.tags):
            raise ValueError("Study tags must be non-empty text.")
