"""Versioned match records and an idempotent local EXP ledger."""

from contextlib import contextmanager
from dataclasses import asdict, replace
import os
from pathlib import Path

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings, ModeSetup
from reversi_ex.application.game import DungeonSource, GameSession, MatchPhase, StudySource, TrialParent
from reversi_ex.application.match import AiConfigurationChanged, MatchEnded, MatchEvent, MoveApplied, TurnPassed
from reversi_ex.application.rewards import ExpReward, RewardOutcome
from reversi_ex.domain import Capture, Cell, Color, DiscCounts, MatchResult, Mode, Move, Victory

from .json_files import read_json, write_json
from .legacy_board import parse_legacy_board, serialize_legacy_board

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
        defaults = asdict(replace(resolve_profile(EngineId.EX, difficulty), engine_version="ex-v1"))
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
        return MoveApplied(match_id, sequence, color, _read_move(data.get("move")))
    if kind == "ai_change":
        return AiConfigurationChanged(
            match_id, sequence, color, AiSeatConfig(_read_profile(data.get("before"), legacy_ex)),
            AiSeatConfig(_read_profile(data.get("after"), legacy_ex)), _integer(data.get("controller_revision"), 1),
        )
    raise ValueError(f"Unknown match event type: {kind!r}")


def match_to_dict(game: GameSession) -> dict:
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
        "reward": None if game.reward is None else asdict(game.reward),
    }
    if game.trial_parent is not None:
        record["trial_parent"] = asdict(game.trial_parent)
    if game.dungeon_source is not None:
        record["dungeon_source"] = asdict(game.dungeon_source)
    if game.study_source is not None:
        source = asdict(game.study_source)
        if game.study_source.preview_move is not None:
            source["preview_move"] = list(game.study_source.preview_move)
        record["study_source"] = source
    return record


def match_from_dict(value: object, *, animate: bool = True) -> GameSession:
    data = _read_envelope(value, "match")
    if data.get("rules_id") != RULES_ID or data.get("origin") not in ("reversi_ex", "legacy_ex"):
        raise ValueError("Unknown match rules version or provenance.")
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
        dungeon_source=None if dungeon is None else DungeonSource(
            dungeon.get("seed"), dungeon.get("generator_id"), dungeon.get("generator_version"),
        ),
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
    return game


def save_match(path: Path | str, game: GameSession) -> None:
    write_json(path, match_to_dict(game))


def load_match(path: Path | str, *, animate: bool = True) -> GameSession:
    return match_from_dict(read_json(path), animate=animate)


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
def _ledger_lock(path: Path):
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

    def award(self, reward: ExpReward | None) -> bool:
        """Return whether this finalized reward was written on this call."""
        if reward is None:
            return False
        reward = _read_reward(asdict(reward))
        with _ledger_lock(self._path):
            rewards = self._read()
            if reward in rewards:
                return False
            if any(r.match_id == reward.match_id or r.event_id == reward.event_id for r in rewards):
                raise ValueError("Conflicting reward for a recorded match or reward event.")
            write_json(self._path, _envelope("exp_ledger") | {
                "rewards": [asdict(item) for item in (*rewards, reward)],
            })
        return True
