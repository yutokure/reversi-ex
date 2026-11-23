"""Run one search through the pinned Egaroucid Generic JSON Lines bridge."""

from collections.abc import Callable
from dataclasses import replace
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import subprocess
import sys
from threading import Thread
from time import monotonic
from typing import BinaryIO
from uuid import uuid4

from ..domain.board import Cell, Position, Victory
from ..domain.rules import IllegalMove, apply_move, resolve_turn
from .profiles import EngineId, EngineProfile
from .result import Candidate, EngineResult


_BRIDGE_PATH = (
    Path(__file__).resolve().parents[3]
    / "native" / "egaroucid_bridge" / "build" / "egaroucid-bridge-generic.exe"
)
_SUPPORTED_LEVELS = (1, 3, 18)
_STARTUP_TIMEOUT = 10.0
_POLL_INTERVAL = 0.01
_EXIT_GRACE = 0.05
_MAX_LINE_BYTES = 4096
_CELLS = ".BW"
_SCORE_KIND = "egaroucid_disc_difference"
_SCORING_ID = "egaroucid_discs"
_SCORE_POLICY = "winner_gets_empties"
_INITIALIZATION_ERRORS = (
    "hash_initialization_failed", "eval_initialization_failed", "book_initialization_failed",
)


class _BridgeFailure(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def _status(position: Position, status: str) -> EngineResult:
    return EngineResult((), "uncomputed", position.side_to_move, _SCORING_ID, "none", status, None)


def _start_bridge(path: Path) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            [path], cwd=path.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except FileNotFoundError as exc:
        raise _BridgeFailure("bridge_missing") from exc
    except OSError as exc:
        status = "cpu_unsupported" if getattr(exc, "winerror", None) == 216 else "launch_failed"
        raise _BridgeFailure(status) from exc


def _read_stdout(stream: BinaryIO, inbox: SimpleQueue[tuple[float, bytes]]) -> None:
    try:
        while line := stream.readline(_MAX_LINE_BYTES + 1):
            inbox.put((monotonic(), line))
            if len(line) > _MAX_LINE_BYTES or not line.endswith(b"\n"):
                break
    except OSError:
        pass
    inbox.put((monotonic(), b""))


def _exit_failure(child: subprocess.Popen[bytes]) -> _BridgeFailure:
    try:
        code = child.wait(timeout=_EXIT_GRACE)
    except subprocess.TimeoutExpired:
        return _BridgeFailure("bridge_exited")
    if code & 0xFFFFFFFF == 0xC000001D:  # Windows STATUS_ILLEGAL_INSTRUCTION
        return _BridgeFailure("cpu_unsupported")
    return _BridgeFailure("bridge_exited")


def _receive(
    child: subprocess.Popen[bytes],
    inbox: SimpleQueue[tuple[float, bytes]],
    deadline: float,
    cancelled: Callable[[], bool],
    timeout_status: str,
) -> dict:
    while True:
        if cancelled():
            raise _BridgeFailure("cancelled")
        remaining = max(0.0, deadline - monotonic())
        try:
            received_at, line = inbox.get(timeout=min(remaining, _POLL_INTERVAL))
        except Empty:
            if remaining == 0.0:
                raise _BridgeFailure(timeout_status) from None
            continue
        if received_at > deadline:
            raise _BridgeFailure(timeout_status)
        if not line:
            raise _exit_failure(child)
        if len(line) > _MAX_LINE_BYTES or not line.endswith(b"\n"):
            raise _BridgeFailure("protocol_error")
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise _BridgeFailure("protocol_error") from exc
        if not isinstance(message, dict):
            raise _BridgeFailure("protocol_error")
        return message


def _validate_ready(message: dict, profile: EngineProfile) -> None:
    if message.get("event") == "error" and "job_id" in message and message["job_id"] is None:
        code = message.get("code")
        if code in _INITIALIZATION_ERRORS:
            raise _BridgeFailure(code)
    levels = message.get("levels")
    if (
        message.get("event") != "ready"
        or type(message.get("protocol")) is not int
        or message["protocol"] != 1
        or message.get("engine_id") != EngineId.EGAROUCID
        or message.get("cpu_target") != "Generic"
        or not isinstance(levels, list)
        or any(type(level) is not int for level in levels)
        or type(message.get("book_loaded")) is not bool
    ):
        raise _BridgeFailure("protocol_error")
    if message.get("engine_version") != profile.engine_version:
        raise _BridgeFailure("engine_version_mismatch")
    if profile.level not in levels:
        raise _BridgeFailure("unsupported_level")
    # V1 always loads this asset, including for searches that disable book use.
    if not message["book_loaded"]:
        raise _BridgeFailure("book_initialization_failed")


def _require_event(message: dict, job_id: str, event: str) -> None:
    if message.get("job_id") != job_id:
        raise _BridgeFailure("protocol_error")
    if message.get("event") == "error" and message.get("code") == "search_failed":
        raise _BridgeFailure("search_failed")
    if message.get("event") != event:
        raise _BridgeFailure("protocol_error")


def _completed_result(message: dict, original: Position, position: Position, level: int) -> EngineResult:
    profile = message.get("profile")
    score = message.get("score")
    move = message.get("move")
    depth = message.get("depth")
    mpc = message.get("mpc_percent")
    book = level == 18
    if (
        not isinstance(profile, dict)
        or profile.get("method") != "level_capped"
        or type(profile.get("level")) is not int
        or profile["level"] != level
        or profile.get("book") is not book
        or not isinstance(move, str)
        or re.fullmatch(r"[a-h][1-8]", move) is None
        or "depth" not in message
        or (depth is not None and (type(depth) is not int or not 0 <= depth <= 64))
        or type(mpc) is not int
        or not 0 <= mpc <= 100
        or not isinstance(score, dict)
        or score.get("kind") != _SCORE_KIND
        or score.get("unit") != "disc"
        or score.get("policy") != _SCORE_POLICY
        or score.get("perspective") != "side_to_move"
        or score.get("bound") != "unreported"
        or score.get("source") not in (("search", "book") if book else ("search",))
        or type(score.get("value")) is not int
        or not -64 <= score["value"] <= 64
    ):
        raise _BridgeFailure("protocol_error")

    coordinate = (ord(move[0]) - ord("a"), int(move[1]) - 1)
    try:
        after, _ = apply_move(position, coordinate)
    except IllegalMove as exc:
        raise _BridgeFailure("protocol_error") from exc
    if (
        message.get("after_board") != "".join(_CELLS[stone] for stone in after.stones)
        or message.get("after_turn") != _CELLS[after.side_to_move]
    ):
        raise _BridgeFailure("protocol_error")

    value = score["value"] if original.side_to_move is position.side_to_move else -score["value"]
    return EngineResult(
        (Candidate(coordinate, value),), _SCORE_KIND, original.side_to_move, _SCORING_ID,
        score["source"], "complete", depth, score=value,
        bound=score["bound"], completeness=f"level_{level}",
    )


def _run_search(
    original: Position,
    position: Position,
    profile: EngineProfile,
    path: Path,
    cancelled: Callable[[], bool],
    search_started: float,
) -> EngineResult:
    latest = None
    done = False
    try:
        startup_started = monotonic()
        with _start_bridge(path) as child:
            assert child.stdin is not None and child.stdout is not None
            inbox = SimpleQueue()
            reader = Thread(target=_read_stdout, args=(child.stdout, inbox), daemon=True)
            try:
                reader.start()
                ready = _receive(child, inbox, startup_started + _STARTUP_TIMEOUT, cancelled, "startup_timeout")
                _validate_ready(ready, profile)

                # Asset loading has its own startup bound. Everything in the
                # search shares the profile budget, including preflight and TT clears.
                deadline = monotonic() + profile.budget_ms / 1000 - (startup_started - search_started)
                if cancelled():
                    raise _BridgeFailure("cancelled")
                if monotonic() >= deadline:
                    raise _BridgeFailure("timeout")
                job_id = uuid4().hex
                request = {
                    "op": "analyze", "job_id": job_id,
                    "board": "".join(_CELLS[stone] for stone in position.stones),
                    "turn": _CELLS[position.side_to_move], "level": profile.level,
                }
                try:
                    child.stdin.write(json.dumps(request).encode("ascii") + b"\n")
                    # The bridge accepts EOF as an idle shutdown after this request.
                    child.stdin.close()
                except OSError as exc:
                    raise _exit_failure(child) from exc

                stages = (1, 18) if profile.level == 18 else (profile.level,)
                for level in stages:
                    started = _receive(child, inbox, deadline, cancelled, "timeout")
                    _require_event(started, job_id, "started")
                    if type(started.get("level")) is not int or started["level"] != level:
                        raise _BridgeFailure("protocol_error")
                    if started.get("book") is not (level == 18):
                        raise _BridgeFailure("protocol_error")
                    completed = _receive(child, inbox, deadline, cancelled, "timeout")
                    _require_event(completed, job_id, "completed")
                    latest = _completed_result(completed, original, position, level)
                _require_event(_receive(child, inbox, deadline, cancelled, "timeout"), job_id, "done")
                done = True
            finally:
                if done:
                    try:
                        child.wait(timeout=_EXIT_GRACE)
                    except subprocess.TimeoutExpired:
                        pass
                if child.poll() is None:
                    child.kill()
                child.wait()
                if reader.ident is not None:
                    reader.join()
    except _BridgeFailure as exc:
        if cancelled():
            return _status(original, "cancelled")
        if exc.status == "timeout" and latest is not None:
            return replace(latest, status="timeout")
        return _status(original, exc.status)
    if cancelled():
        return _status(original, "cancelled")
    assert latest is not None
    return latest


def search_native(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
    bridge_path: str | Path | None = None,
) -> EngineResult:
    """Return a validated native result or a concrete unavailable status.

    A timeout can include the latest completed level, identified by completeness.
    Candidate moves after a forced pass belong to the normalized turn. Scores
    always use the original turn's perspective.
    """
    search_started = monotonic()
    is_cancelled = cancelled if cancelled is not None else lambda: False
    if is_cancelled():
        return _status(position, "cancelled")
    if profile.engine_id != EngineId.EGAROUCID:
        return _status(position, "unsupported_engine")
    if (position.topology.width, position.topology.height) != (8, 8):
        return _status(position, "unsupported_board_size")
    if any(position.topology.wall_mask):
        return _status(position, "unsupported_walls")
    if position.victory is not Victory.MOST:
        return _status(position, "unsupported_victory")

    turn = resolve_turn(position)
    if turn.result is not None:
        counts = turn.result.counts
        value = counts.black - counts.white
        if position.side_to_move is Cell.WHITE:
            value = -value
        return EngineResult(
            (), "terminal_disc_difference", position.side_to_move, "actual_discs", "rules",
            "complete", 0, score=value, bound="exact", completeness="exact",
        )
    if 64 - position.stones.count(Cell.EMPTY) < 4:
        return _status(position, "outside_eval_domain")
    if profile.search_mode != "level_capped":
        return _status(position, "unsupported_search_mode")
    if type(profile.level) is not int or profile.level not in _SUPPORTED_LEVELS:
        return _status(position, "unsupported_level")
    if profile.level == 18:
        supported_book = (
            profile.book_enabled is True and type(profile.book_accuracy) is int
            and profile.book_accuracy == 0
        )
    else:
        supported_book = profile.book_enabled is False and profile.book_accuracy is None
    if not supported_book:
        return _status(position, "unsupported_book_policy")
    if type(profile.budget_ms) is not int or profile.budget_ms < 0:
        return _status(position, "invalid_budget")
    if profile.budget_ms == 0:
        return _status(position, "timeout")

    path = Path(bridge_path).absolute() if bridge_path is not None else _BRIDGE_PATH
    result = _run_search(position, turn.position, profile, path, is_cancelled, search_started)
    return replace(result, passed=turn.passed) if turn.passed is not None else result
