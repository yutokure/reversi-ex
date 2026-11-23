"""Run a seeded mixed dungeon job in one dedicated V8 child process."""

import json
from dataclasses import dataclass
from math import isfinite
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from reversi_ex.domain.board import Cell, Coordinate, Position, Victory
from reversi_ex.domain.modes import MODE_DEFINITIONS, Mode, assemble_dungeon_position
from reversi_ex.domain.rules import legal_moves

_MAX_ATTEMPTS = 8
_RNG_MASK = (1 << 32) - 1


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
    playable: bool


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
    def wall_overrides(self) -> tuple[Coordinate, ...]:
        return self.attempts[-1].wall_overrides


class DungeonGenerationError(RuntimeError):
    def __init__(self, message: str, *, attempts: tuple[DungeonAttempt, ...] = ()) -> None:
        super().__init__(message)
        self.attempts = attempts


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


def _run_generation(width: int, height: int, seed: int, victory: Victory, reply_path: Path) -> None:
    attempts = []
    try:
        from ._runtime import generation_runtime

        with generation_runtime() as runtime:
            version = runtime.eval("GENERATION_SOURCE", timeout_sec=2)
            rng_version = runtime.eval("GENERATION_RNG", timeout_sec=2)
            selected_id = None
            for index in range(_MAX_ATTEMPTS):
                # Retry in the same generator with the next seed in the V8 RNG's 32-bit space.
                attempt_seed = (seed + index) & _RNG_MASK
                data = runtime.call("generateDungeonAttempt", {
                    "width": width, "height": height, "seed": attempt_seed, "generator_id": selected_id,
                }, timeout_sec=2)
                selected_id = data["generator_id"]
                if not selected_id:
                    raise DungeonGenerationError("The generation pack did not select a mixed candidate.")
                position = _position(width, height, _floor_mask(data["terrain"]), data, victory)
                data["playable"] = bool(legal_moves(position) or legal_moves(position, Cell.WHITE))
                if not data["playable"]:
                    data["diagnostics"].append("Neither side has a legal opening move.")
                attempts.append({key: value for key, value in data.items() if key not in ("terrain", "board")})
                if data["playable"]:
                    reply = {
                        "terrain": data["terrain"], "generator_version": version,
                        "rng_version": rng_version, "attempts": attempts,
                    }
                    break
            else:
                raise DungeonGenerationError(f"{selected_id} produced no playable opening in {_MAX_ATTEMPTS} attempts.")
    except DungeonGenerationError as error:
        reply = {"error": str(error), "attempts": attempts}
    except Exception as error:
        reply = {"error": f"{type(error).__name__}: {error}", "attempts": attempts}
    reply_path.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")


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
            self._error = DungeonGenerationError("Dungeon generation exceeded its deadline.")
        elif exitcode != 0:
            self._error = DungeonGenerationError(f"Dungeon worker exited with code {exitcode}.")
        else:
            try:
                self._result = self._read_reply()
            except DungeonGenerationError as error:
                self._error = error
            except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
                self._error = DungeonGenerationError(f"Invalid dungeon worker reply: {error}")
        if self._error is not None:
            raise self._error
        return self._result

    def _read_reply(self) -> DungeonResult:
        data = json.loads(self._reply_path.read_text(encoding="utf-8"))
        attempts = tuple(_attempt(attempt) for attempt in data["attempts"])
        if "error" in data:
            raise DungeonGenerationError(data["error"], attempts=attempts)
        width, height, seed = self._request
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
