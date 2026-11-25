"""Commit moves once and expose the same event sequence for live play and replay."""

from collections.abc import Iterable
from dataclasses import dataclass

from reversi_ex.domain import Color, Coordinate, MatchResult, Move, Position, apply_move, resolve_turn

from .configuration import AiSeatConfig


@dataclass(frozen=True, slots=True)
class SearchTrace:
    engine_version: str
    backend: str
    asset_id: str | None = None
    search_policy: str | None = None
    search_revision: str | None = None
    source: str | None = None
    depth: int | None = None
    completeness: str | None = None
    candidate_range: str | None = None
    preliminary: bool | None = None


@dataclass(frozen=True, slots=True)
class MoveApplied:
    match_id: str
    sequence: int
    color: Color
    move: Move
    search: SearchTrace | None = None


@dataclass(frozen=True, slots=True)
class TurnPassed:
    match_id: str
    sequence: int
    color: Color


@dataclass(frozen=True, slots=True)
class MatchEnded:
    match_id: str
    sequence: int
    result: MatchResult


@dataclass(frozen=True, slots=True)
class AiConfigurationChanged:
    match_id: str
    sequence: int
    color: Color
    before: AiSeatConfig
    after: AiSeatConfig
    controller_revision: int


type MatchEvent = MoveApplied | TurnPassed | MatchEnded | AiConfigurationChanged


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    sequence: int
    position: Position
    event: MatchEvent | None = None
    last_move: MoveApplied | None = None
    result: MatchResult | None = None
    position_revision: int = 0


class MatchStateError(ValueError):
    """The session state prevents the requested start or move."""


def _resolve_entry(match_id: str, entry: HistoryEntry) -> tuple[HistoryEntry, ...]:
    resolution = resolve_turn(entry.position)
    sequence = entry.sequence + 1
    if resolution.passed is not None:
        passed = TurnPassed(match_id, sequence, resolution.passed)
        return (HistoryEntry(
            sequence, resolution.position, passed, entry.last_move,
            position_revision=entry.position_revision + 1,
        ),)
    if resolution.result is not None:
        ended = MatchEnded(match_id, sequence, resolution.result)
        return (HistoryEntry(
            sequence, resolution.position, ended, entry.last_move, ended.result, entry.position_revision,
        ),)
    return ()


def _starting_entries(match_id: str, initial_position: Position) -> tuple[HistoryEntry, ...]:
    if not isinstance(match_id, str) or not match_id.strip():
        raise ValueError("A match ID is required.")
    first = HistoryEntry(0, initial_position)
    entries = (first, *_resolve_entry(match_id, first))
    if entries[-1].result is not None:
        raise MatchStateError("Cannot start a match when neither color can move.")
    return entries


def _move_entries(
    match_id: str, previous: HistoryEntry, coordinate: Coordinate, search: SearchTrace | None = None,
) -> tuple[HistoryEntry, ...]:
    if previous.result is not None:
        raise MatchStateError("The match has ended.")
    position, move = apply_move(previous.position, coordinate)
    sequence = previous.sequence + 1
    applied = MoveApplied(match_id, sequence, previous.position.side_to_move, move, search)
    entry = HistoryEntry(sequence, position, applied, applied, position_revision=previous.position_revision + 1)
    return entry, *_resolve_entry(match_id, entry)


def _events(entries: Iterable[HistoryEntry]) -> tuple[MatchEvent, ...]:
    return tuple(entry.event for entry in entries if entry.event is not None)


def replay_history(
    match_id: str, initial_position: Position, events: Iterable[MatchEvent]
) -> tuple[HistoryEntry, ...]:
    """Recompute history and validate the recorded IDs, order and rule outcomes.

    The supplied events must include every generated pass and end event,
    including any opening pass. Replay works from data and has no callbacks.
    """
    recorded = tuple(events)
    entries = list(_starting_entries(match_id, initial_position))
    offset = len(entries) - 1
    if recorded[:offset] != _events(entries):
        raise ValueError("Recorded events do not match the starting turn.")
    while offset < len(recorded):
        event = recorded[offset]
        if isinstance(event, AiConfigurationChanged):
            previous = entries[-1]
            if event.match_id != match_id or event.sequence != offset + 1 or previous.result is not None:
                raise ValueError(f"Invalid configuration change at event {offset + 1}.")
            entries.append(HistoryEntry(
                event.sequence, previous.position, event, previous.last_move,
                position_revision=previous.position_revision,
            ))
            offset += 1
            continue
        if not isinstance(event, MoveApplied):
            raise ValueError(f"Expected a move at event {offset + 1}.")
        new_entries = _move_entries(match_id, entries[-1], event.move.coordinate, event.search)
        end = offset + len(new_entries)
        if recorded[offset:end] != _events(new_entries):
            raise ValueError(f"Recorded events do not match the move at event {offset + 1}.")
        entries.extend(new_entries)
        offset = end
    return tuple(entries)


class MatchSession:
    """A live match owned by the application, with a separate history cursor.

    The initial position carries the selected starting color. Normal mode
    presets start with Black. For a sandbox draft, use start_trial to select
    the starting color independently of the player color.
    """

    def __init__(self, match_id: str, initial_position: Position) -> None:
        self._entries = list(_starting_entries(match_id, initial_position))
        self._match_id = match_id
        self._display_sequence = self.latest.sequence

    @classmethod
    def restore(
        cls, match_id: str, initial_position: Position, events: Iterable[MatchEvent],
        *, display_sequence: int,
    ) -> "MatchSession":
        session = cls.__new__(cls)
        session._match_id = match_id
        session._entries = list(replay_history(match_id, initial_position, events))
        session.show_sequence(display_sequence)
        return session

    @classmethod
    def start_trial(
        cls,
        match_id: str,
        draft: Position,
        *,
        player_color: Color,
        starting_color: Color | None = None,
    ) -> "MatchSession":
        """Start from an immutable draft, defaulting to the player's color."""
        return cls(match_id, draft.with_turn(player_color if starting_color is None else starting_color))

    @property
    def match_id(self) -> str:
        return self._match_id

    @property
    def initial_position(self) -> Position:
        return self._entries[0].position

    @property
    def events(self) -> tuple[MatchEvent, ...]:
        return _events(self._entries)

    @property
    def history(self) -> tuple[HistoryEntry, ...]:
        return tuple(self._entries)

    @property
    def latest(self) -> HistoryEntry:
        return self._entries[-1]

    @property
    def displayed(self) -> HistoryEntry:
        return self._entries[self._display_sequence]

    @property
    def at_latest(self) -> bool:
        return self._display_sequence == self.latest.sequence

    def submit_move(self, coordinate: Coordinate, *, search: SearchTrace | None = None) -> tuple[MatchEvent, ...]:
        """Commit the move and forced follow-up before returning events for presentation."""
        if not self.at_latest:
            raise MatchStateError("Return to the latest position before submitting a move.")
        new_entries = _move_entries(self.match_id, self.latest, coordinate, search)
        self._entries.extend(new_entries)
        self._display_sequence = self.latest.sequence
        return _events(new_entries)

    def record_ai_change(
        self, color: Color, before: AiSeatConfig, after: AiSeatConfig, controller_revision: int,
    ) -> AiConfigurationChanged:
        previous = self.latest
        if not self.at_latest or previous.result is not None:
            raise MatchStateError("AI configuration can change only at the live position.")
        event = AiConfigurationChanged(
            self.match_id, previous.sequence + 1, color, before, after, controller_revision,
        )
        self._entries.append(HistoryEntry(
            event.sequence, previous.position, event, previous.last_move,
            position_revision=previous.position_revision,
        ))
        self._display_sequence = event.sequence
        return event

    def show_sequence(self, sequence: int) -> HistoryEntry:
        if type(sequence) is not int or not 0 <= sequence <= self.latest.sequence:
            raise ValueError(f"History sequence out of range: {sequence!r}")
        self._display_sequence = sequence
        return self.displayed

    def show_first(self) -> HistoryEntry:
        return self.show_sequence(0)

    def show_previous(self) -> HistoryEntry:
        return self.show_sequence(max(0, self._display_sequence - 1))

    def show_next(self) -> HistoryEntry:
        return self.show_sequence(min(self.latest.sequence, self._display_sequence + 1))

    def show_latest(self) -> HistoryEntry:
        return self.show_sequence(self.latest.sequence)
