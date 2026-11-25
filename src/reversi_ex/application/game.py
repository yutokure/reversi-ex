"""Own the live game, controller revisions and presentation handoff."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import blake2b
from random import Random
from uuid import uuid4

from reversi_ex.ai.native import NativeResult
from reversi_ex.ai.result import CandidateRange
from reversi_ex.ai.profiles import EX_ENGINE_VERSION, DifficultyId, EngineId
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime, capability_reason
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Color, Coordinate, Mode, Position, initial_position, legal_moves, move_at, opponent,
    resolve_turn,
)
from reversi_ex.generation import DungeonProvenance

from .configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from .match import (
    AiConfigurationChanged, HistoryEntry, MatchEnded, MatchEvent, MatchSession, MatchStateError, MoveApplied, SearchTrace,
)
from .rewards import ExpReward, match_reward


class MatchPhase(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    FINISHED = "finished"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class AnimationToken:
    match_id: str
    move_sequence: int
    id: str


@dataclass(frozen=True, slots=True)
class TrialParent:
    match_id: str
    sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.match_id, str) or not self.match_id.strip():
            raise ValueError("A parent match ID is required.")
        if type(self.sequence) is not int or self.sequence < 0:
            raise ValueError("The parent sequence must be a nonnegative integer.")


@dataclass(frozen=True, slots=True)
class DungeonSource:
    seed: int
    generator_id: str
    generator_version: str | None = None
    provenance: DungeonProvenance | None = None

    def __post_init__(self) -> None:
        if type(self.seed) is not int or not isinstance(self.generator_id, str) or not self.generator_id.strip():
            raise ValueError("Generation provenance requires an integer seed and a generator ID.")
        if self.generator_version is not None and (
            not isinstance(self.generator_version, str) or not self.generator_version.strip()
        ):
            raise ValueError("The generator version must be nonempty text.")
        if self.provenance is not None:
            trace = self.provenance
            if (trace.seed != self.seed or trace.generator_id != self.generator_id
                    or trace.generator_version != self.generator_version or trace.failure_reason is not None
                    or not 1 <= len(trace.attempts) <= 8 or trace.attempts[-1].playable is not True):
                raise ValueError("Generation trace does not match the playable dungeon source.")


@dataclass(frozen=True, slots=True)
class StudySource:
    document_id: str
    node_id: int
    preview_move: Coordinate | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.document_id, str) or not self.document_id.strip():
            raise ValueError("A source study ID is required.")
        if type(self.node_id) is not int or self.node_id < 0:
            raise ValueError("A source study node must be a nonnegative integer.")


class GameSession:
    """A single owner for player commands, engine replies and the match history."""

    def __init__(
        self, match: MatchSession, settings: MatchSettings, mode: Mode, *, animate: bool,
        trial_parent: TrialParent | None = None, dungeon_source: DungeonSource | None = None,
        study_source: StudySource | None = None,
    ) -> None:
        mode = Mode(mode)
        position = match.initial_position
        definition = MODE_DEFINITIONS[mode]
        definition.validate_dimensions(position.topology.width, position.topology.height)
        definition.select_victory(position.victory)
        if trial_parent is not None and (
            mode is not Mode.SANDBOX or trial_parent.match_id == match.match_id
            or trial_parent.sequence > match.latest.sequence
        ):
            raise ValueError("Invalid parent for this sandbox trial.")
        if dungeon_source is not None and mode is not Mode.DUNGEON:
            raise ValueError("Only a dungeon match can carry generation provenance.")
        self._match = match
        self._initial_settings = settings
        self._settings = settings
        self._mode = mode
        self._trial_parent = trial_parent
        self._dungeon_source = dungeon_source
        self._study_source = study_source
        self._phase = MatchPhase.ACTIVE
        self._suspended = False
        self._animate = animate
        self._controller_revisions = {Cell.BLACK: 0, Cell.WHITE: 0}
        self._analysis_revision = 0
        self._analysis_used = False
        self._decision_numbers = {Cell.BLACK: 0, Cell.WHITE: 0}
        self._runtime: SearchRuntime | None = None
        self._game_request: SearchRequest | None = None
        self._analysis_request: SearchRequest | None = None
        self._ai_reply: SearchReply | None = None
        self._analysis_reply: SearchReply | None = None
        self._analysis_suppressed = False
        self._pending_move: tuple[SearchReply, Coordinate] | None = None
        self._animation_token: AnimationToken | None = None

    @classmethod
    def start(
        cls, position: Position | None = None, *, settings: MatchSettings | None = None,
        match_id: str | None = None, animate: bool = True, mode: Mode = Mode.NORMAL,
        dungeon_source: DungeonSource | None = None, study_source: StudySource | None = None,
    ) -> "GameSession":
        return cls(
            MatchSession(uuid4().hex if match_id is None else match_id, position or initial_position(mode)),
            (settings or MatchSettings()).for_new_match(), mode, animate=animate, dungeon_source=dungeon_source,
            study_source=study_source,
        )

    @classmethod
    def start_trial(
        cls, draft: Position, *, settings: MatchSettings, starting_color: Color | None = None,
        match_id: str | None = None, animate: bool = True,
    ) -> "GameSession":
        humans = tuple(color for color in (Cell.BLACK, Cell.WHITE) if settings.seat(color) is None)
        player_color = humans[0] if len(humans) == 1 else draft.side_to_move
        match = MatchSession.start_trial(
            uuid4().hex if match_id is None else match_id, draft,
            player_color=player_color, starting_color=starting_color,
        )
        return cls(match, settings.for_new_match(), Mode.SANDBOX, animate=animate)

    @classmethod
    def restore(
        cls, match_id: str, position: Position, events: Iterable[MatchEvent], *,
        initial_settings: MatchSettings, analysis: AnalysisConfig, analysis_revision: int,
        display_sequence: int, phase: MatchPhase, mode: Mode, analysis_used: bool = False,
        animate: bool = True, trial_parent: TrialParent | None = None, dungeon_source: DungeonSource | None = None,
        study_source: StudySource | None = None,
    ) -> "GameSession":
        match = MatchSession.restore(match_id, position, events, display_sequence=display_sequence)
        game = cls(match, initial_settings, mode, animate=animate, trial_parent=trial_parent,
                   dungeon_source=dungeon_source, study_source=study_source)
        if (phase is MatchPhase.FINISHED) != (match.latest.result is not None):
            raise ValueError("Match phase disagrees with the recorded result.")
        game._phase = phase
        for event in match.events:
            if isinstance(event, MoveApplied) and game.settings.seat(event.color) is not None:
                game._decision_numbers[event.color] += 1
            if isinstance(event, AiConfigurationChanged):
                old = game.settings.seat(event.color)
                revision = game.controller_revision(event.color) + 1
                if (old is None or old != event.before or event.before == event.after
                        or event.controller_revision != revision):
                    raise ValueError("AI configuration event disagrees with the preceding settings.")
                game._set_seat(event.color, event.after, revision)
        game._settings = replace(game.settings, analysis=analysis)
        game._analysis_revision = analysis_revision
        game._analysis_used = analysis_used
        return game

    @property
    def match_id(self) -> str:
        return self._match.match_id

    @property
    def initial_position(self) -> Position:
        return self._match.initial_position

    @property
    def mode(self) -> Mode:
        return self._mode

    @property
    def trial_parent(self) -> TrialParent | None:
        return self._trial_parent

    @property
    def dungeon_source(self) -> DungeonSource | None:
        return self._dungeon_source

    @property
    def study_source(self) -> StudySource | None:
        return self._study_source

    @property
    def initial_settings(self) -> MatchSettings:
        return self._initial_settings

    @property
    def settings(self) -> MatchSettings:
        return self._settings

    @property
    def phase(self) -> MatchPhase:
        return self._phase

    @property
    def latest(self) -> HistoryEntry:
        return self._match.latest

    @property
    def displayed(self) -> HistoryEntry:
        return self._match.displayed

    @property
    def at_latest(self) -> bool:
        return self._match.at_latest

    @property
    def history(self) -> tuple[HistoryEntry, ...]:
        return self._match.history

    @property
    def events(self) -> tuple[MatchEvent, ...]:
        return self._match.events

    @property
    def controller_color(self) -> Color:
        return self.latest.position.side_to_move

    def controller_revision(self, color: Color) -> int:
        opponent(color)
        return self._controller_revisions[color]

    @property
    def analysis_revision(self) -> int:
        return self._analysis_revision

    @property
    def analysis_used(self) -> bool:
        return self._analysis_used

    @property
    def animation_token(self) -> AnimationToken | None:
        return self._animation_token

    @property
    def ai_reply(self) -> SearchReply | None:
        return self._ai_reply

    @property
    def ex_preparing(self) -> bool:
        return isinstance(self._runtime, SearchRuntime) and self._runtime.ex_preparing(self._game_request)

    @property
    def analysis_reply(self) -> SearchReply | None:
        return self._analysis_reply

    @property
    def analysis_request(self) -> SearchRequest | None:
        return self._analysis_request

    @property
    def reward(self) -> ExpReward | None:
        event = self.latest.event
        if isinstance(event, MatchEnded):
            return match_reward(event, self.initial_position, self.settings)
        return None

    @property
    def can_move(self) -> bool:
        return self._is_live() and self.animation_token is None and self.settings.seat(self.controller_color) is None

    def _is_live(self) -> bool:
        return (
            not self._suspended and self.phase is MatchPhase.ACTIVE and self.at_latest
            and (self.latest.last_move is not None or self.start_issue() is None)
        )

    def _invalidate_analysis(self) -> None:
        request = self._analysis_request or self._preparing_request(self._analysis_reply)
        if request is not None and self._runtime is not None:
            self._runtime.cancel(request)
        self._analysis_request = None
        self._analysis_reply = None
        self._analysis_suppressed = False

    def cancel_analysis(self) -> None:
        self._invalidate_analysis()
        self._analysis_suppressed = True

    def _invalidate_game_search(self) -> None:
        request = self._game_request or self._preparing_request(self._ai_reply)
        if request is not None and self._runtime is not None:
            self._runtime.cancel(request)
        self._game_request = None
        self._pending_move = None
        self._ai_reply = None

    def _invalidate(self) -> None:
        self._invalidate_game_search()
        self._invalidate_analysis()
        self._animation_token = None

    def pause(self) -> None:
        if self.phase is MatchPhase.ACTIVE:
            self._phase = MatchPhase.PAUSED
        self._invalidate()

    def suspend(self) -> None:
        """Remove the session from play without changing its saved phase."""
        self._suspended = True
        self._invalidate()

    def activate(self) -> None:
        """Return to the foreground, respecting the explicit pause and history cursor."""
        self._suspended = False

    def resume(self) -> None:
        if self.phase is MatchPhase.PAUSED:
            self._invalidate()
            self._phase = MatchPhase.ACTIVE

    def end(self) -> None:
        if self.phase is not MatchPhase.FINISHED:
            self._phase = MatchPhase.STOPPED
        self._invalidate()

    def rematch(
        self, *, match_id: str | None = None, settings: MatchSettings | None = None, pause_source: bool = True,
    ) -> "GameSession":
        if match_id == self.match_id:
            raise ValueError("A rematch needs a new match ID.")
        game = self.start(
            self.initial_position, settings=settings or self.settings, match_id=match_id,
            animate=self._animate, mode=self.mode, dungeon_source=self.dungeon_source, study_source=self.study_source,
        )
        if pause_source:
            self.pause()
        return game

    @property
    def can_retry_from_displayed(self) -> bool:
        entry = self.displayed
        return (
            self.mode is Mode.SANDBOX and self.study_source is None and self.phase is not MatchPhase.STOPPED
            and not self.at_latest and entry.result is None
            and self.settings.seat(entry.position.side_to_move) is None
            and bool(legal_moves(entry.position))
        )

    def retry_from_displayed(self, *, match_id: str | None = None, pause_source: bool = True) -> "GameSession":
        if not self.can_retry_from_displayed:
            raise MatchStateError("Choose a past sandbox position where a human can move.")
        new_id = uuid4().hex if match_id is None else match_id
        sequence = self.displayed.sequence
        child = self.restore(
            new_id, self.initial_position,
            (replace(event, match_id=new_id) for event in self.events[:sequence]),
            initial_settings=self.initial_settings, analysis=self.settings.analysis, analysis_revision=0,
            display_sequence=sequence, phase=MatchPhase.ACTIVE, mode=self.mode, animate=self._animate,
            trial_parent=TrialParent(self.match_id, sequence),
        )
        if pause_source:
            self.pause()
        return child

    def show_sequence(self, sequence: int) -> HistoryEntry:
        previous = self.displayed.sequence
        entry = self._match.show_sequence(sequence)
        if entry.sequence != previous:
            self._invalidate()
        return entry

    def show_first(self) -> HistoryEntry:
        return self.show_sequence(0)

    def show_previous(self) -> HistoryEntry:
        return self.show_sequence(max(0, self.displayed.sequence - 1))

    def show_next(self) -> HistoryEntry:
        return self.show_sequence(min(self.latest.sequence, self.displayed.sequence + 1))

    def show_latest(self) -> HistoryEntry:
        return self.show_sequence(self.latest.sequence)

    def _set_seat(self, color: Color, config: AiSeatConfig, revision: int) -> None:
        if color is Cell.BLACK:
            self._settings = replace(self.settings, black=config)
        else:
            self._settings = replace(self.settings, white=config)
        self._controller_revisions[color] = revision

    def change_ai(self, color: Color, config: AiSeatConfig) -> AiConfigurationChanged | None:
        if self.phase not in (MatchPhase.ACTIVE, MatchPhase.PAUSED):
            raise MatchStateError("AI configuration cannot change after the match.")
        old = self.settings.seat(color)
        if old is None:
            raise MatchStateError("The selected seat belongs to a human.")
        if old == config:
            return None
        revision = self.controller_revision(color) + 1
        event = self._match.record_ai_change(color, old, config, revision)
        self._set_seat(color, config, revision)
        self._invalidate()
        return event

    def change_analysis(self, config: AnalysisConfig) -> None:
        if config != self.settings.analysis:
            self._settings = replace(self.settings, analysis=config)
            self._analysis_revision += 1
            self._invalidate_analysis()

    def retry_ai(self) -> None:
        self._invalidate_game_search()

    def _upgrade_live_seats(self) -> tuple[AiConfigurationChanged, ...]:
        events = []
        for color in (Cell.BLACK, Cell.WHITE):
            seat = self.settings.seat(color)
            if seat is not None:
                event = self.change_ai(color, seat.for_new_search())
                if event is not None:
                    events.append(event)
        return tuple(events)

    def submit_move(self, coordinate: Coordinate) -> tuple[MatchEvent, ...]:
        if not self.can_move:
            raise MatchStateError("A human may move only on their own live turn after animation.")
        # Only an accepted live action can advance the saved profiles.
        upgrades = self._upgrade_live_seats() if self._legal(coordinate) else ()
        return upgrades + self._commit_move(coordinate)

    def _commit_move(self, coordinate: Coordinate, search: SearchTrace | None = None) -> tuple[MatchEvent, ...]:
        color = self.controller_color
        events = self._match.submit_move(coordinate, search=search)
        if self.settings.seat(color) is not None:
            self._decision_numbers[color] += 1
        self._invalidate()
        if self.latest.result is not None:
            self._phase = MatchPhase.FINISHED
        if self._animate:
            self._animation_token = AnimationToken(self.match_id, events[0].sequence, uuid4().hex)
        return events

    def finish_animation(self, token: AnimationToken) -> tuple[MatchEvent, ...]:
        if self.animation_token is None or token != self.animation_token:
            return ()
        self._animation_token = None
        return self._apply_pending()

    def _seed(self, color: Color) -> int:
        key = f"{self.match_id}:{int(color)}:{self._decision_numbers[color]}".encode("utf-8")
        return int.from_bytes(blake2b(key, digest_size=8).digest())

    def _request_fields(self, kind: SearchKind) -> dict:
        entry = self.latest if kind is SearchKind.GAME else self.displayed
        color = entry.position.side_to_move
        if kind is SearchKind.GAME:
            config = self.settings.seat(color)
            revision = self.controller_revision(color)
            scoring_id = None
        else:
            config = self.settings.analysis
            revision = self.analysis_revision
            scoring_id = config.scoring_id
        return dict(
            kind=kind, document_id=self.match_id, node_id=entry.sequence,
            position_revision=entry.position_revision, position=entry.position,
            profile=config.profile, settings_revision=revision, color=color,
            seed=self._seed(color) if kind is SearchKind.GAME else 0, scoring_id=scoring_id,
        )

    def _accepts_ai(self, reply: SearchReply) -> bool:
        return (
            self._game_request is not None and reply.request == self._game_request
            and self._is_live() and self.settings.seat(self.controller_color) is not None
            and reply.request.matches(**self._request_fields(SearchKind.GAME))
        )

    def _legal(self, coordinate: Coordinate) -> bool:
        position = self.latest.position
        return move_at(position.topology, position.stones, coordinate, position.side_to_move) is not None

    def accept_ai_reply(self, reply: SearchReply) -> tuple[MatchEvent, ...]:
        if self._ai_reply is not None or not self._accepts_ai(reply):
            return ()
        self._ai_reply = reply
        result = reply.result
        if (result is None or not result.candidates
                or reply.status not in ("complete", "timeout", "partial", "ok")):
            return ()
        if (result.status != reply.status or result.passed is not None
                or result.perspective is not self.controller_color or any(
            not self._legal(candidate.move) for candidate in result.candidates
        )):
            self._ai_reply = replace(reply, status="failed", error="Invalid game result from the engine.")
            return ()
        candidates = result.candidates
        difficulty = reply.request.profile.difficulty_id
        if (difficulty in (DifficultyId.VERY_EASY, DifficultyId.EASY)
                and result.depth is not None and len(candidates) > 1):
            pool = candidates[:3] if difficulty is DifficultyId.VERY_EASY else candidates[:2]
            chosen = Random(reply.request.seed).choice(pool)
        else:
            chosen = candidates[0]
        self._pending_move = reply, chosen.move
        return self._apply_pending()

    def _apply_pending(self) -> tuple[MatchEvent, ...]:
        if self._pending_move is None or self.animation_token is not None:
            return ()
        reply, coordinate = self._pending_move
        self._pending_move = None
        if self._accepts_ai(reply) and self._legal(coordinate):
            result = reply.result
            search = None
            if result is not None and result.backend is not None:
                version = (EX_ENGINE_VERSION if result.backend == "ex-python-fallback"
                           else reply.request.profile.engine_version)
                scope = result.candidate_range
                if isinstance(result, NativeResult):
                    scope = CandidateRange.ALL_CANDIDATES if result.all_candidates else CandidateRange.BEST_MOVE
                if result.source == "fallback":
                    scope = None  # A legal move was found before a ranked comparison completed.
                search = SearchTrace(
                    version, result.backend, result.asset_id, result.search_policy, result.search_revision,
                    source=result.source, depth=result.depth, completeness=result.completeness, candidate_range=scope,
                    preliminary=result.preliminary if isinstance(result, NativeResult) else None,
                )
            return self._commit_move(coordinate, search)
        return ()

    def _bind_runtime(self, runtime: SearchRuntime) -> None:
        if self._runtime is not runtime:
            self._invalidate_game_search()
            self._invalidate_analysis()
            self._runtime = runtime
            if isinstance(runtime, SearchRuntime):
                seats = (self.settings.black, self.settings.white)
                for seat in seats:
                    if seat is not None and seat.profile.engine_id is EngineId.EX:
                        runtime.prewarm_ex(seat.profile)
                        break

    def request_analysis(self, runtime: SearchRuntime) -> SearchRequest | None:
        if self._suspended or self.phase is MatchPhase.STOPPED:
            return None
        self._bind_runtime(runtime)
        self.change_analysis(self.settings.analysis.for_new_search())
        self._analysis_suppressed = False
        if self._analysis_request is None and self._can_prepare(self._analysis_reply):
            request = self._preparing_request(self._analysis_reply) or SearchRequest(**self._request_fields(SearchKind.ANALYSIS))
            self._analysis_reply = self._native_readiness(runtime, request)
            if self._analysis_reply is None and runtime.submit(request):
                self._analysis_request = request
        return self._analysis_request

    @staticmethod
    def _can_prepare(reply: SearchReply | None) -> bool:
        return reply is None or reply.status == "native_preparing"

    @staticmethod
    def _preparing_request(reply: SearchReply | None) -> SearchRequest | None:
        return reply.request if reply is not None and reply.status == "native_preparing" else None

    @staticmethod
    def _native_readiness(runtime: SearchRuntime, request: SearchRequest) -> SearchReply | None:
        if request.profile.engine_id is not EngineId.EGAROUCID:
            return None
        resolution = resolve_turn(request.position)
        if resolution.result is not None:
            return None
        reason = capability_reason(resolution.position, request.profile, request.scoring_id)
        if reason is not None:
            return SearchReply(request, "unsupported", error=reason)
        status = runtime.prepare_native(request)
        return SearchReply(request, status) if status is not None else None

    def _poll_analysis(self, runtime: SearchRuntime) -> None:
        request = self._analysis_request
        if request is None or self._analysis_reply is not None:
            return
        reply = runtime.poll(request)
        if reply is not None and reply.request == request and request.matches(
            **self._request_fields(SearchKind.ANALYSIS)
        ):
            self._analysis_reply = reply
            self._analysis_used |= reply.result is not None

    def update(self, runtime: SearchRuntime) -> tuple[MatchEvent, ...]:
        """Advance game search by one frame and return newly committed events."""
        if self._suspended:
            return ()
        self._bind_runtime(runtime)
        events = ()
        if self._is_live() and self.settings.seat(self.controller_color) is not None:
            if self._game_request is None and self._can_prepare(self._ai_reply):
                events = self._upgrade_live_seats()
                request = self._preparing_request(self._ai_reply) or SearchRequest(**self._request_fields(SearchKind.GAME))
                self._ai_reply = self._native_readiness(runtime, request)
                if self._ai_reply is None and runtime.submit(request):
                    self._game_request = request
            if self._game_request is not None and self._ai_reply is None:
                reply = runtime.poll(self._game_request)
                if reply is not None:
                    events += self.accept_ai_reply(reply)
        if not self._analysis_suppressed and (
            (self.settings.analysis.visible and self.phase in (MatchPhase.ACTIVE, MatchPhase.FINISHED))
            or (self._analysis_reply is not None and self._analysis_reply.status == "native_preparing")
        ):
            # A lower-priority evaluation can be retried after game search preempts it.
            if self._analysis_reply is not None and self._analysis_reply.status == "preempted":
                self._invalidate_analysis()
            self.request_analysis(runtime)
        self._poll_analysis(runtime)
        return events

    def start_issues(self) -> dict[Color, str]:
        """Explain a selected AI's incompatibility before the first move."""
        start = self.latest.position if self.latest.last_move is None else resolve_turn(self.initial_position).position
        issues = {}
        for color in (Cell.BLACK, Cell.WHITE):
            seat = self.settings.seat(color)
            if seat is not None:
                reason = capability_reason(start, seat.profile)
                if reason is not None:
                    issues[color] = reason
        return issues

    def start_issue(self) -> str | None:
        return next(iter(self.start_issues().values()), None)
