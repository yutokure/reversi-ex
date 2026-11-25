"""Versioned match records and an idempotent local EXP ledger."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import os
from pathlib import Path

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, legacy_ex_profile
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings, ModeSetup
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase, StudySource, TrialParent
from reversi_ex.application.match import AiConfigurationChanged, MatchEnded, MatchEvent, MoveApplied, SearchTrace, TurnPassed
from reversi_ex.application.rewards import ExpReward, RewardOutcome
from reversi_ex.domain import Capture, Cell, Color, Coordinate, DiscCounts, MatchResult, Mode, Move, Victory
from reversi_ex.generation import DungeonAttempt, DungeonProvenance

from .json_files import read_json, write_json
from .legacy_board import legacy_board_size, parse_legacy_board, serialize_legacy_board

_SCHEMA_VERSION = 1


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    return value


def _array(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("Expected a JSON array.")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty string.")
    return value


def _integer(value: object, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Expected an integer of at least {minimum}.")
    return value


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("Expected a boolean.")
    return value


def _color(value: object) -> Color:
    if value == "black":
        return Cell.BLACK
    if value == "white":
        return Cell.WHITE
    raise ValueError("Expected a black or white color.")


def _pair(value: object, minimum: int = 0) -> tuple[int, int]:
    first, second = _array(value)
    return _integer(first, minimum), _integer(second, minimum)


def _envelope(kind: str) -> dict:
    return {"type": kind, "schema_version": _SCHEMA_VERSION}


def _read_envelope(value: object, kind: str) -> dict:
    data = _object(value)
    if data.get("type") != kind or _integer(data.get("schema_version")) != _SCHEMA_VERSION:
        raise ValueError(f"Unknown {kind} document type or schema version.")
    return data


def _write_profile(profile: EngineProfile) -> dict:
    return {**asdict(profile), "fingerprint": profile.fingerprint}


def _read_profile(value: object, legacy_ex: bool) -> EngineProfile:
    data = _object(value)
    migrated = legacy_ex and "engine_id" not in data
    difficulty = DifficultyId(_string(data.get("difficulty_id")))
    if migrated:
        # The engine-less schema predates the current EX evaluation.
        defaults = asdict(legacy_ex_profile(difficulty))
        data = defaults | data
    profile = EngineProfile(
        engine_id=EngineId(_string(data.get("engine_id"))),
        difficulty_id=difficulty,
        profile_version=_integer(data.get("profile_version"), 1),
        budget_ms=_integer(data.get("budget_ms"), 1),
        book_enabled=_boolean(data.get("book_enabled")),
        book_accuracy=None if data.get("book_accuracy") is None else _integer(data["book_accuracy"]),
        search_mode=_string(data.get("search_mode")),
        level=None if data.get("level") is None else _integer(data["level"], 1),
        engine_version=_string(data.get("engine_version")),
    )
    if (not migrated or "fingerprint" in data) and data.get("fingerprint") != profile.fingerprint:
        raise ValueError("Effective AI profile does not match its fingerprint.")
    return profile


def _write_seat(seat: AiSeatConfig | None) -> dict | None:
    return None if seat is None else _write_profile(seat.profile)


def _read_seat(value: object, legacy_ex: bool) -> AiSeatConfig | None:
    return None if value is None else AiSeatConfig(_read_profile(value, legacy_ex))


def _write_settings(settings: MatchSettings) -> dict:
    return {
        "black": _write_seat(settings.black),
        "white": _write_seat(settings.white),
        "analysis": {
            "profile": _write_profile(settings.analysis.profile),
            "visible": settings.analysis.visible,
            "scoring_id": settings.analysis.scoring_id,
        },
    }


def _read_settings(value: object, legacy_ex: bool) -> MatchSettings:
    data = _object(value)
    if "black" not in data or "white" not in data:
        raise ValueError("Both seat assignments are required.")
    analysis = _object(data.get("analysis"))
    scoring_id = analysis.get("scoring_id")
    return MatchSettings(
        _read_seat(data["black"], legacy_ex), _read_seat(data["white"], legacy_ex),
        AnalysisConfig(
            _read_profile(analysis.get("profile"), legacy_ex), _boolean(analysis.get("visible")),
            None if scoring_id is None else _string(scoring_id),
        ),
    )


def _write_event(event: MatchEvent) -> dict:
    data = {"match_id": event.match_id, "sequence": event.sequence}
    if isinstance(event, MatchEnded):
        result = event.result
        return data | {
            "type": "end", "counts": asdict(result.counts), "victory": result.victory,
            "winner": None if result.winner is None else result.winner.name.lower(),
        }
    data["color"] = event.color.name.lower()
    if isinstance(event, TurnPassed):
        return data | {"type": "pass"}
    if isinstance(event, MoveApplied):
        if event.search is not None:
            data["search"] = asdict(event.search)
        return data | {"type": "move", "move": {
            "coordinate": list(event.move.coordinate),
            "captures": [
                {"direction": list(capture.direction), "indices": list(capture.indices)}
                for capture in event.move.captures
            ],
        }}
    return data | {
        "type": "ai_change", "before": _write_seat(event.before), "after": _write_seat(event.after),
        "controller_revision": event.controller_revision,
    }


def _read_move(value: object) -> Move:
    move = _object(value)
    captures = []
    for item in _array(move.get("captures")):
        capture = _object(item)
        indices = tuple(_integer(index) for index in _array(capture.get("indices")))
        captures.append(Capture(_pair(capture.get("direction"), -1), indices))
    return Move(_pair(move.get("coordinate")), tuple(captures))


def _read_event(value: object, legacy_ex: bool) -> MatchEvent:
    data = _object(value)
    match_id, sequence = _string(data.get("match_id")), _integer(data.get("sequence"), 1)
    kind = data.get("type")
    if kind == "end":
        counts = _object(data.get("counts"))
        winner = data.get("winner")
        result = MatchResult(
            DiscCounts(_integer(counts.get("black")), _integer(counts.get("white"))),
            Victory(data.get("victory")), None if winner is None else _color(winner),
        )
        return MatchEnded(match_id, sequence, result)
    color = _color(data.get("color"))
    if kind == "pass":
        return TurnPassed(match_id, sequence, color)
    if kind == "move":
        search = None
        if data.get("search") is not None:
            trace = _object(data["search"])
            search = SearchTrace(
                _string(trace.get("engine_version")), _string(trace.get("backend")),
                depth=_integer(trace["depth"]) if trace.get("depth") is not None else None,
                **{key: _string(trace[key]) for key in (
                    "asset_id", "search_policy", "search_revision", "source", "completeness", "candidate_range",
                )
                   if trace.get(key) is not None},
                preliminary=None if trace.get("preliminary") is None else _boolean(trace["preliminary"]),
            )
        return MoveApplied(match_id, sequence, color, _read_move(data.get("move")), search)
    if kind == "ai_change":
        return AiConfigurationChanged(
            match_id, sequence, color, AiSeatConfig(_read_profile(data.get("before"), legacy_ex)),
            AiSeatConfig(_read_profile(data.get("after"), legacy_ex)), _integer(data.get("controller_revision"), 1),
        )
    raise ValueError(f"Unknown match event type: {kind!r}")


def _result_export(game: GameSession, reward: ExpReward | None) -> dict | None:
    result = game.latest.result
    if result is None:
        return None
    reason = "draw" if result.winner is None else "completed"
    if reward is not None:
        reason = reward.outcome.value
    return {
        "gameId": "exothello",
        "reason": reason,
        "mode": game.mode,
        "match_id": game.match_id,
        "exp": reward.exp if reward is not None else 0,
        "reward_event_id": reward.event_id if reward is not None else None,
    }


def match_to_dict(game: GameSession) -> dict:
    reward = game.reward
    record = _envelope("match") | {
        "origin": "reversi_ex",
        "rules_id": RULES_ID,
        "match_id": game.match_id,
        "mode": game.mode,
        "initial_position": {
            "board": serialize_legacy_board(game.initial_position),
            "side_to_move": game.initial_position.side_to_move.name.lower(),
            "victory": game.initial_position.victory,
        },
        "initial_settings": _write_settings(game.initial_settings),
        "current_settings": _write_settings(game.settings),
        "controller_revisions": {
            "black": game.controller_revision(Cell.BLACK), "white": game.controller_revision(Cell.WHITE),
        },
        "analysis_revision": game.analysis_revision,
        "analysis_used": game.analysis_used,
        "position_revision": game.latest.position_revision,
        "phase": game.phase,
        "display_sequence": game.displayed.sequence,
        "events": [_write_event(event) for event in game.events],
        "reward": None if reward is None else asdict(reward),
    }
    if (result := _result_export(game, reward)) is not None:
        record["result"] = result
    if game.trial_parent is not None:
        record["trial_parent"] = asdict(game.trial_parent)
    if game.dungeon_source is not None:
        dungeon = asdict(game.dungeon_source)
        if game.dungeon_source.provenance is None:
            del dungeon["provenance"]
        else:
            # JSON arrays are also used by the in-memory match_to_dict round trip.
            for attempt in dungeon["provenance"]["attempts"]:
                attempt["source_size"] = list(attempt["source_size"])
                attempt["opening"] = list(attempt["opening"])
                attempt["wall_overrides"] = [list(square) for square in attempt["wall_overrides"]]
                attempt["diagnostics"] = list(attempt["diagnostics"])
            dungeon["provenance"]["attempts"] = list(dungeon["provenance"]["attempts"])
        record["dungeon_source"] = dungeon
    if game.study_source is not None:
        source = asdict(game.study_source)
        if game.study_source.preview_move is not None:
            source["preview_move"] = list(game.study_source.preview_move)
        record["study_source"] = source
    return record


def _read_dungeon_attempt(value: object) -> DungeonAttempt:
    data = _object(value)
    playable = data.get("playable")
    return DungeonAttempt(
        seed=_integer(data.get("seed")),
        generator_id=_string(data.get("generator_id")),
        actual_generator_id=_string(data.get("actual_generator_id")),
        source_size=_pair(data.get("source_size"), 1),
        opening=_pair(data.get("opening")),
        wall_overrides=tuple(_pair(square) for square in _array(data.get("wall_overrides"))),
        random_draws=_integer(data.get("random_draws")),
        diagnostics=tuple(_string(detail) for detail in _array(data.get("diagnostics"))),
        playable=None if playable is None else _boolean(playable),
    )


def _read_dungeon_source(value: object) -> DungeonSource:
    data = _object(value)
    trace = None
    if (raw_trace := data.get("provenance")) is not None:
        provenance = _object(raw_trace)
        seed = provenance.get("seed")
        attempts = _array(provenance.get("attempts"))
        if type(seed) is not int or not 1 <= len(attempts) <= 8 or provenance.get("failure_reason") is not None:
            raise ValueError("Invalid trace for a playable dungeon match.")
        trace = DungeonProvenance(
            seed, _string(provenance.get("generator_version")), _string(provenance.get("rng_version")),
            tuple(_read_dungeon_attempt(attempt) for attempt in attempts),
        )
    return DungeonSource(data.get("seed"), data.get("generator_id"), data.get("generator_version"), trace)


def _read_match_header(value: object) -> dict:
    data = _read_envelope(value, "match")
    if data.get("rules_id") != RULES_ID or data.get("origin") not in ("reversi_ex", "legacy_ex"):
        raise ValueError("Unknown match rules version or provenance.")
    return data


def match_from_dict(value: object, *, animate: bool = True) -> GameSession:
    data = _read_match_header(value)
    legacy_ex = data["origin"] == "legacy_ex"
    initial = _object(data.get("initial_position"))
    current = _read_settings(data.get("current_settings"), legacy_ex)
    parent = _object(data["trial_parent"]) if "trial_parent" in data else None
    dungeon = _object(data["dungeon_source"]) if "dungeon_source" in data else None
    study = _object(data["study_source"]) if "study_source" in data else None
    game = GameSession.restore(
        _string(data.get("match_id")),
        parse_legacy_board(
            _string(initial.get("board")), side_to_move=_color(initial.get("side_to_move")),
            victory=Victory(initial.get("victory")),
        ),
        (_read_event(event, legacy_ex) for event in _array(data.get("events"))),
        initial_settings=_read_settings(data.get("initial_settings"), legacy_ex), analysis=current.analysis,
        analysis_revision=_integer(data.get("analysis_revision")), display_sequence=_integer(data.get("display_sequence")),
        phase=MatchPhase(data.get("phase")), mode=Mode(data.get("mode")),
        analysis_used=_boolean(data.get("analysis_used")), animate=animate,
        trial_parent=None if parent is None else TrialParent(
            _string(parent.get("match_id")), _integer(parent.get("sequence")),
        ),
        dungeon_source=None if dungeon is None else _read_dungeon_source(dungeon),
        study_source=None if study is None else StudySource(
            _string(study.get("document_id")), _integer(study.get("node_id")),
            None if study.get("preview_move") is None else _pair(study["preview_move"]),
        ),
    )
    revisions = _object(data.get("controller_revisions"))
    reward = data.get("reward")
    if (game.settings != current or game.latest.position_revision != _integer(data.get("position_revision"))
            or game.controller_revision(Cell.BLACK) != _integer(revisions.get("black"))
            or game.controller_revision(Cell.WHITE) != _integer(revisions.get("white"))
            or game.reward != (None if reward is None else _read_reward(reward))):
        raise ValueError("Current match data disagrees with the recorded events.")
    if "result" in data:
        result = _object(data["result"])
        _integer(result.get("exp"))
        if result != _result_export(game, game.reward):
            raise ValueError("Result export disagrees with the recorded events.")
    return game


def save_match(path: Path | str, game: GameSession) -> None:
    write_json(path, match_to_dict(game))


def load_match(path: Path | str, *, animate: bool = True) -> GameSession:
    return match_from_dict(read_json(path), animate=animate)


@dataclass(frozen=True, slots=True)
class MatchSummary:
    match_id: str
    mode: Mode
    victory: Victory
    size: Coordinate
    saved_at_ns: int
    size_bytes: int


def load_match_summary(path: Path) -> MatchSummary:
    """Read library metadata without replaying a saved match."""
    data = _read_match_header(read_json(path))
    initial = _object(data.get("initial_position"))
    stat = path.stat()
    return MatchSummary(
        _string(data.get("match_id")), Mode(data.get("mode")), Victory(initial.get("victory")),
        legacy_board_size(_string(initial.get("board"))), stat.st_mtime_ns, stat.st_size,
    )


def match_record_path(root: Path, match_id: str) -> Path:
    """Locate the existing per-match record without treating an ID as a path."""
    identity = sha256(_string(match_id).encode("utf-8")).hexdigest()
    return root / "matches" / f"{identity}.json"


def visible_match_archives(root: Path) -> tuple[Path, ...]:
    """List catalog paths. Hidden records remain available by match identity."""
    directory = root / "matches"
    hidden = {marker.stem for marker in directory.glob("*.hidden") if marker.is_file()}
    return tuple(path for path in directory.glob("*.json") if path.stem not in hidden)


def hidden_match_archives(root: Path) -> tuple[Path, ...]:
    return tuple(marker.with_suffix(".json") for marker in (root / "matches").glob("*.hidden") if marker.is_file())


def restore_match_archive(root: Path, match_id: str) -> None:
    """Restore catalog visibility without replaying the match or settling its reward."""
    archive = match_record_path(root, match_id)
    with _record_lock(archive):
        if load_match_summary(archive).match_id != match_id:
            raise ValueError("Archived match ID does not match the requested match.")
        marker = archive.with_suffix(".hidden")
        try:
            removal = _read_envelope(read_json(marker), "match_library_removal")
        except FileNotFoundError:
            return
        if removal.get("match_id") != match_id:
            raise ValueError("Removal marker belongs to another match.")
        marker.unlink()


def hide_match_archive(root: Path, match_id: str) -> None:
    """Remove a record from the catalog while retaining its history and reward."""
    archive = match_record_path(root, match_id)
    with _record_lock(archive):
        if load_match_summary(archive).match_id != match_id:
            raise ValueError("Archived match ID does not match the requested match.")
        try:
            checkpoint_id = load_match_summary(root / "match.json").match_id
        except FileNotFoundError:
            checkpoint_id = None
        if checkpoint_id == match_id:
            raise ValueError("The saved match is needed to continue play.")
        marker = archive.with_suffix(".hidden")
        if not marker.is_file():
            write_json(marker, _envelope("match_library_removal") | {"match_id": match_id})


class TerminalMatchConflict(ValueError):
    """A different final history has already been published for this match."""


def _read_archive(path: Path, match_id: str, *, animate: bool = True) -> GameSession | None:
    try:
        game = load_match(path, animate=animate)
    except FileNotFoundError:
        return None
    if game.match_id != match_id:
        raise ValueError("Archived match ID does not match the requested match.")
    return game


def _check_settlement(ledger: "ExpLedger", match_id: str, archived: GameSession | None) -> bool:
    """Validate any existing EXP entry and report whether settlement is complete."""
    settled = ledger.reward_for(match_id)
    if settled is None:
        return False
    if archived is None or archived.phase is not MatchPhase.FINISHED:
        raise ValueError("EXP is already settled for this match, but its final record is unavailable.")
    if archived.reward != settled:
        raise ValueError("Archived match reward disagrees with the EXP ledger.")
    return True


def _terminal_history(game: GameSession) -> tuple:
    return (
        game.match_id, game.mode, game.initial_position, game.trial_parent, game.dungeon_source, game.study_source,
        game.initial_settings.black, game.initial_settings.white, game.events, game.latest.result, game.reward,
    )


def _require_same_terminal(game: GameSession, final: GameSession) -> None:
    if game.phase is not MatchPhase.FINISHED or _terminal_history(game) != _terminal_history(final):
        raise TerminalMatchConflict("A different final history has already been saved for this match.")


def _read_checkpoint(
    slot: Path, match_id: str, archived: GameSession | None, *, animate: bool = True,
) -> tuple[GameSession | None, int, OSError | ValueError | None]:
    try:
        modified = slot.stat().st_mtime_ns
        record = read_json(slot)
        saved = match_from_dict(record, animate=animate)
    except (OSError, ValueError) as error:
        return None, 0, error
    if saved.match_id != match_id:
        return None, 0, None
    if saved.phase is MatchPhase.FINISHED:
        # The archive-first writer always included the result export in its own terminal slots.
        # Older records without it and imported legacy EX records can predate publication.
        if archived is not None and archived.phase is MatchPhase.FINISHED:
            if _terminal_history(saved) != _terminal_history(archived):
                raise ValueError("The final record is unavailable. It conflicts with the terminal checkpoint.")
        elif record["origin"] == "reversi_ex" and "result" in record:
            raise ValueError("The final record is unavailable. The terminal checkpoint has been preserved.")
    return saved, modified, None


def save_match_by_id(
    root: Path, game: GameSession, *, ledger: "ExpLedger", checkpoint: bool = False, settle: bool = False,
) -> None:
    """Publish a validated record. Explicit checkpoints may update a terminal view."""
    archive = match_record_path(root, game.match_id)
    slot = root / "match.json"
    record = match_to_dict(game)
    validated = match_from_dict(record)
    with _record_lock(archive):
        archived = _read_archive(archive, game.match_id)
        already_settled = _check_settlement(ledger, game.match_id, archived)
        saved, _, _ = _read_checkpoint(slot, game.match_id, archived)
        if archived is not None and archived.phase is MatchPhase.FINISHED:
            _require_same_terminal(validated, archived)
        elif saved is not None and saved.phase is MatchPhase.FINISHED:
            _require_same_terminal(validated, saved)
            if not checkpoint:
                validated = saved
                record = match_to_dict(saved)
        if (archived is None or archived.phase is not MatchPhase.FINISHED or checkpoint) and (
            archived is None or match_to_dict(archived) != record
        ):
            write_json(archive, record)
            archived = validated
        if checkpoint:
            write_json(slot, record)
    # Other writers can update the view of this terminal history. Its reward is immutable.
    if settle and not already_settled and archived.reward is not None:
        ledger.award(archived.reward)


def settle_match_by_id(root: Path, game: GameSession, *, ledger: "ExpLedger") -> None:
    """Settle a reopened terminal history without writing its in-memory view."""
    archive = match_record_path(root, game.match_id)
    with _record_lock(archive):
        archived = _read_archive(archive, game.match_id)
        already_settled = _check_settlement(ledger, game.match_id, archived)
        saved, _, _ = _read_checkpoint(root / "match.json", game.match_id, archived)
        if archived is None or archived.phase is not MatchPhase.FINISHED:
            if saved is None or saved.phase is not MatchPhase.FINISHED:
                raise ValueError("The final record is unavailable for this match.")
            _require_same_terminal(game, saved)
            # Import only the validated old checkpoint as it exists on disk.
            write_json(archive, match_to_dict(saved))
            archived = saved
        else:
            _require_same_terminal(game, archived)
    if not already_settled and archived.reward is not None:
        ledger.award(archived.reward)


def load_match_by_id(
    root: Path, match_id: str, *, animate: bool = True, ledger: "ExpLedger | None" = None,
    checkpoint: GameSession | None = None, held: GameSession | None = None,
) -> GameSession:
    """Resolve the exact match, checking its archive and settlement before any fallback."""
    ledger = ledger if ledger is not None else ExpLedger(root / "exp.json")
    archive = match_record_path(root, match_id)
    if checkpoint is not None and checkpoint.match_id != match_id:
        raise ValueError("Checkpoint ID does not match the requested match.")
    if held is not None and held.match_id != match_id:
        raise ValueError("Held match ID does not match the requested match.")
    with _record_lock(archive):
        archived = _read_archive(archive, match_id, animate=animate)
        _check_settlement(ledger, match_id, archived)
        saved, slot_time, slot_error = _read_checkpoint(root / "match.json", match_id, archived, animate=animate)
        if archived is not None and archived.phase is MatchPhase.FINISHED:
            if held is not None and match_to_dict(held) == match_to_dict(archived):
                return held
            return archived

        explicit_checkpoint = checkpoint is not None
        if saved is not None and saved.phase is MatchPhase.FINISHED:
            return saved
        if checkpoint is not None and checkpoint.phase is MatchPhase.FINISHED:
            raise ValueError("The final record is unavailable for this match.")
        if not explicit_checkpoint:
            checkpoint = saved
        if held is not None and (not explicit_checkpoint or held.phase is MatchPhase.FINISHED):
            return held
        if checkpoint is not None and (
            explicit_checkpoint or archived is None or slot_time > archive.stat().st_mtime_ns
        ):
            return checkpoint
        if archived is not None:
            return archived
        if slot_error is not None and not isinstance(slot_error, FileNotFoundError):
            raise slot_error
        raise FileNotFoundError("No saved record for the requested match.")


def save_mode_setups(path: Path | str, selected: Mode, setups: dict[Mode, ModeSetup]) -> None:
    write_json(path, _envelope("mode_setups") | {
        "selected": selected,
        "modes": {
            mode: {
                "width": setup.width, "height": setup.height, "victory": setup.victory,
                "settings": _write_settings(setup.settings),
            }
            for mode, setup in setups.items()
        },
    })


def load_mode_setups(path: Path | str) -> tuple[Mode, dict[Mode, ModeSetup]]:
    data = _read_envelope(read_json(path), "mode_setups")
    selected = Mode(data.get("selected"))
    setups = {}
    for name, item in _object(data.get("modes")).items():
        mode = Mode(name)
        item = _object(item)
        setups[mode] = ModeSetup(
            mode, _integer(item.get("width")), _integer(item.get("height")), Victory(item.get("victory")),
            _read_settings(item.get("settings"), legacy_ex=False),
        )
    if selected not in setups:
        raise ValueError("The selected mode has no saved settings.")
    return selected, setups


def _read_reward(value: object) -> ExpReward:
    data = _object(value)
    reward = ExpReward(
        _string(data.get("match_id")), _string(data.get("event_id")),
        RewardOutcome(data.get("outcome")), _integer(data.get("exp")),
    )
    if reward.outcome is RewardOutcome.LOSS and reward.exp != 0:
        raise ValueError("A loss has zero EXP.")
    return reward


@contextmanager
def _record_lock(path: Path):
    """Serialize the read/modify/replace across application instances."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{path.name}.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class ExpLedger:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path).resolve()

    def _read(self) -> tuple[ExpReward, ...]:
        try:
            value = read_json(self._path)
        except FileNotFoundError:
            return ()
        data = _read_envelope(value, "exp_ledger")
        rewards = tuple(_read_reward(item) for item in _array(data.get("rewards")))
        if len({r.match_id for r in rewards}) != len(rewards) or len({r.event_id for r in rewards}) != len(rewards):
            raise ValueError("Duplicate match or reward event in EXP ledger.")
        return rewards

    @property
    def total(self) -> int:
        return sum(reward.exp for reward in self._read())

    def contains(self, reward: ExpReward) -> bool:
        return reward in self._read()

    def reward_for(self, match_id: str) -> ExpReward | None:
        return next((reward for reward in self._read() if reward.match_id == match_id), None)

    def award(self, reward: ExpReward | None) -> bool:
        """Return whether this finalized reward was written on this call."""
        if reward is None:
            return False
        reward = _read_reward(asdict(reward))
        with _record_lock(self._path):
            rewards = self._read()
            if reward in rewards:
                return False
            if any(r.match_id == reward.match_id or r.event_id == reward.event_id for r in rewards):
                raise ValueError("Conflicting reward for a recorded match or reward event.")
            write_json(self._path, _envelope("exp_ledger") | {
                "rewards": [asdict(item) for item in (*rewards, reward)],
            })
        return True
