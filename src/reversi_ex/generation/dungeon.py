"""Run a seeded mixed dungeon job in one dedicated V8 child process."""

import json
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from reversi_ex.domain.board import Cell, Coordinate, Position, Victory
from reversi_ex.domain.modes import MODE_DEFINITIONS, Mode, assemble_dungeon_position
from reversi_ex.domain.rules import legal_moves

_MAX_ATTEMPTS = 8
_MAX_DIAGNOSTICS = 8
_MAX_DIAGNOSTIC_LENGTH = 512
_RNG_MASK = (1 << 32) - 1


class DungeonFailureReason(StrEnum):
    NO_PLAYABLE_OPENING = "no_playable_opening"
    NO_CANDIDATE = "no_candidate"
    GENERATION_ERROR = "generation_error"
    TIMEOUT = "timeout"
    WORKER_EXIT = "worker_exit"
    INVALID_REPLY = "invalid_reply"
    INVALID_REQUEST = "invalid_request"
    WORKER_START_FAILED = "worker_start_failed"


@dataclass(frozen=True, slots=True)
class DungeonAttempt:
    seed: int
    generator_id: str
    actual_generator_id: str
    source_size: tuple[int, int]
    opening: Coordinate
    wall_overrides: tuple[Coordinate, ...]
    random_draws: int
    diagnostics: tuple[str, ...]
    playable: bool | None  # None if validation of the returned terrain failed.

    @property
    def used_fallback(self) -> bool:
        return self.actual_generator_id != self.generator_id


@dataclass(frozen=True, slots=True)
class DungeonProvenance:
    seed: int
    generator_version: str | None = None
    rng_version: str | None = None
    attempts: tuple[DungeonAttempt, ...] = ()
    failure_reason: DungeonFailureReason | None = None

    @property
    def generator_id(self) -> str | None:
        return self.attempts[0].generator_id if self.attempts else None

    @property
    def actual_generator_id(self) -> str | None:
        """The generator that supplied the last observed terrain."""
        return self.attempts[-1].actual_generator_id if self.attempts else None


@dataclass(frozen=True, slots=True)
class DungeonResult:
    position: Position
    seed: int
    generator_id: str
    generator_version: str
    rng_version: str
    floor_mask: tuple[tuple[bool, ...], ...]
    attempts: tuple[DungeonAttempt, ...]

    @property
    def provenance(self) -> DungeonProvenance:
        return DungeonProvenance(self.seed, self.generator_version, self.rng_version, self.attempts)

    @property
    def wall_overrides(self) -> tuple[Coordinate, ...]:
        return self.attempts[-1].wall_overrides


class DungeonGenerationError(RuntimeError):
    def __init__(self, message: str, provenance: DungeonProvenance) -> None:
        super().__init__(_bounded_detail(message))
        self.provenance = provenance

    @property
    def attempts(self) -> tuple[DungeonAttempt, ...]:
        return self.provenance.attempts


def _bounded_detail(text: str) -> str:
    if len(text) > _MAX_DIAGNOSTIC_LENGTH:
        return text[:_MAX_DIAGNOSTIC_LENGTH - 1] + "…"
    return text


def _floor_mask(terrain: list[str]) -> tuple[tuple[bool, ...], ...]:
    if any(set(row) - {".", "#"} for row in terrain):
        raise ValueError("Unexpected cell in generated dungeon terrain.")
    return tuple(tuple(cell == "." for cell in row) for row in terrain)


def _attempt(data: dict) -> DungeonAttempt:
    return DungeonAttempt(
        seed=data["seed"],
        generator_id=data["generator_id"],
        actual_generator_id=data["actual_generator_id"],
        source_size=tuple(data["source_size"]),
        opening=(data["opening"]["x"], data["opening"]["y"]),
        wall_overrides=tuple(tuple(square) for square in data["wall_overrides"]),
        random_draws=data["random_draws"],
        diagnostics=tuple(data["diagnostics"]),
        playable=data["playable"],
    )


def _position(width: int, height: int, mask: tuple[tuple[bool, ...], ...], data: dict, victory: Victory) -> Position:
    return assemble_dungeon_position(
        width, height, mask, (data["opening"]["x"], data["opening"]["y"]),
        wall_overrides=tuple(tuple(square) for square in data["wall_overrides"]), victory=victory,
    )


def _write_reply(path: Path, reply: dict) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")
    pending.replace(path)


def _run_generation(width: int, height: int, seed: int, victory: Victory, reply_path: Path) -> None:
    attempts = []
    reply = {"attempts": attempts}
    try:
        from ._runtime import generation_runtime

        with generation_runtime() as runtime:
            reply["generator_version"] = runtime.eval("GENERATION_SOURCE", timeout_sec=2)
            reply["rng_version"] = runtime.eval("GENERATION_RNG", timeout_sec=2)
            selected_id = None
            for index in range(_MAX_ATTEMPTS):
                # Retry in the same generator with the next seed in the V8 RNG's 32-bit space.
                attempt_seed = (seed + index) & _RNG_MASK
                data = runtime.call("generateDungeonAttempt", {
                    "width": width, "height": height, "seed": attempt_seed, "generator_id": selected_id,
                }, timeout_sec=2)
                selected_id = data["generator_id"]
                if not selected_id:
                    reply.update(error="The generation pack did not select a mixed candidate.",
                                 failure_reason=DungeonFailureReason.NO_CANDIDATE)
                    break
                attempt = {key: value for key, value in data.items() if key not in ("terrain", "board")}
                attempt["playable"] = None
                attempt["diagnostics"] = [
                    _bounded_detail(item) for item in data["diagnostics"][-(_MAX_DIAGNOSTICS - 1):]
                ]
                attempts.append(attempt)
                position = _position(width, height, _floor_mask(data["terrain"]), data, victory)
                attempt["playable"] = bool(legal_moves(position) or legal_moves(position, Cell.WHITE))
                if attempt["playable"]:
                    reply["terrain"] = data["terrain"]
                    break
                attempt["diagnostics"].append("Neither side has a legal opening move.")
                # Keep completed attempts available even if the next attempt must be terminated.
                _write_reply(reply_path, reply)
            else:
                reply.update(error=f"{selected_id} produced no playable opening in {_MAX_ATTEMPTS} attempts.",
                             failure_reason=DungeonFailureReason.NO_PLAYABLE_OPENING)
    except Exception as error:
        reply.update(error=_bounded_detail(f"{type(error).__name__}: {error}"),
                     failure_reason=DungeonFailureReason.GENERATION_ERROR)
    _write_reply(reply_path, reply)


class DungeonWorker:
    """One cancellable generation request. Call close after completion or cancellation."""

    def __init__(
        self, width: int, height: int, *, seed: int, victory: Victory = Victory.MOST, timeout: float = 10.0,
    ) -> None:
        definition = MODE_DEFINITIONS[Mode.DUNGEON]
        definition.validate_dimensions(width, height)
        self._victory = definition.select_victory(victory)
        if type(seed) is not int:
            raise ValueError("Dungeon seed must be an integer.")
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("Dungeon worker timeout must be finite and nonnegative.")
        self._request = (width, height, seed)
        self._directory = TemporaryDirectory(prefix="reversi-ex-dungeon-")
        self._reply_path = Path(self._directory.name) / "reply.json"
        self._process = get_context("spawn").Process(
            target=_run_generation, args=(width, height, seed, self._victory, self._reply_path),
        )
        self._deadline = monotonic() + timeout
        self._result: DungeonResult | None = None
        self._error: DungeonGenerationError | None = None
        self._closed = False
        try:
            self._process.start()
        except BaseException:
            self._process.close()
            self._directory.cleanup()
            raise
        self.pid = self._process.pid

    def __enter__(self) -> "DungeonWorker":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def poll(self) -> DungeonResult | None:
        """Return None while active, the completed board, or raise DungeonGenerationError."""
        if self._closed:
            raise RuntimeError("Dungeon worker is closed.")
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result

        exitcode = self._process.exitcode
        if exitcode is None:
            if monotonic() < self._deadline:
                return None
            self._process.terminate()
            self._error = self._worker_error("Dungeon generation exceeded its deadline.", DungeonFailureReason.TIMEOUT)
        elif exitcode != 0:
            self._error = self._worker_error(f"Dungeon worker exited with code {exitcode}.", DungeonFailureReason.WORKER_EXIT)
        else:
            try:
                self._result = self._read_reply()
            except DungeonGenerationError as error:
                self._error = error
            except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
                self._error = self._worker_error(f"Invalid dungeon worker reply: {error}", DungeonFailureReason.INVALID_REPLY)
        if self._error is not None:
            raise self._error
        return self._result

    def _worker_error(self, message: str, reason: DungeonFailureReason) -> DungeonGenerationError:
        if reason in (DungeonFailureReason.TIMEOUT, DungeonFailureReason.WORKER_EXIT):
            try:
                data = json.loads(self._reply_path.read_text(encoding="utf-8"))
                return DungeonGenerationError(message, self._read_provenance(data, reason))
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                pass  # The child stopped before writing a usable reply.
        return DungeonGenerationError(message, DungeonProvenance(self._request[2], failure_reason=reason))

    def _read_provenance(
        self, data: dict, reason: DungeonFailureReason | None = None,
    ) -> DungeonProvenance:
        attempts = data["attempts"]
        if not isinstance(attempts, list) or len(attempts) > _MAX_ATTEMPTS:
            raise ValueError("Invalid dungeon generation attempts.")
        return DungeonProvenance(
            self._request[2], data.get("generator_version"), data.get("rng_version"),
            tuple(_attempt(attempt) for attempt in attempts), reason,
        )

    def _read_reply(self) -> DungeonResult:
        data = json.loads(self._reply_path.read_text(encoding="utf-8"))
        width, height, seed = self._request
        if "error" in data:
            raise DungeonGenerationError(data["error"], self._read_provenance(
                data, DungeonFailureReason(data["failure_reason"]),
            ))
        attempts = self._read_provenance(data).attempts
        mask = _floor_mask(data["terrain"])
        final = data["attempts"][-1]
        return DungeonResult(
            _position(width, height, mask, final, self._victory), seed, attempts[0].generator_id,
            data["generator_version"], data["rng_version"], mask, attempts,
        )

    def close(self) -> None:
        if self._closed:
            return
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(timeout=1)
            if self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=1)
        self._process.close()
        self._directory.cleanup()
        self._closed = True


def generate_dungeon(
    width: int, height: int, *, seed: int, victory: Victory = Victory.MOST,
) -> DungeonResult:
    """Generate a playable board. The V8 RNG uses the low 32 bits of the saved seed."""
    with DungeonWorker(width, height, seed=seed, victory=victory) as worker:
        while (result := worker.poll()) is None:
            sleep(0.01)
        return result
