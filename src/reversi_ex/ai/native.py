"""Select and run the pinned Egaroucid JSON Lines bridge."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic
from typing import BinaryIO
from uuid import uuid4

from ..domain.board import Cell, Coordinate, Position, Victory
from ..domain.rules import IllegalMove, apply_move, legal_moves, resolve_turn
from .profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from .result import Candidate, EngineResult


_NATIVE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3])) / "native" / "egaroucid_bridge"
_ASSET_LOCK_PATH = _NATIVE_DIR / "asset-lock.json"
_GENERIC_EXE = "egaroucid-bridge-generic.exe"
_AVX2_EXE = "egaroucid-bridge-avx2.exe"
_FORCE_GENERIC = "REVERSI_EX_FORCE_GENERIC"
_CPU_PROBE_TIMEOUT = 1.0
_VERIFY_ASSETS = "--verify-assets"
_BASE_ASSETS = (
    ("resources/hash/hash25.eghs", "hash_initialization_failed"),
    ("resources/eval.egev2", "eval_initialization_failed"),
    ("resources/eval_move_ordering_end.egev", "eval_initialization_failed"),
)
_BOOK_ASSETS = (("resources/book.egbk3", "book_initialization_failed"),)
type _FileStamp = tuple[int, int, int, int, int]
_verified_digests: dict[Path, tuple[_FileStamp, str]] = {}
_digest_lock = Lock()
_SUPPORTED_LEVELS = (1, 3, 6, 10, 18)
_SELECTIVITY = (74, 88, 93, 98, 99, 99.9, 100)
_STARTUP_TIMEOUT = 10.0
_POLL_INTERVAL = 0.01
_STOP_GRACE = 0.075
_MAX_LINE_BYTES = 65536
_MAX_BUDGET_MS = 2**31 - 1
_MAX_PV_LENGTH = 12
_CELLS = ".BW"
_SCORE_KIND = "egaroucid_disc_difference"
_SCORING_ID = "egaroucid_discs"
_SCORE_POLICY = "winner_gets_empties"
_INITIALIZATION_ERRORS = ("hash_initialization_failed", "eval_initialization_failed")


@dataclass(frozen=True, slots=True)
class NativeCandidate(Candidate):
    """A candidate's evaluated search conditions and source for each PV move."""

    source: str = "search"
    depth: int | None = None
    mpc_percent: float | None = None
    bound: str = "unreported"
    completeness: str = "estimated"
    pv_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NativeResult(EngineResult):
    """A native checkpoint, with separate conditions for its candidate comparison."""

    search_mode: str = ""
    level: int | None = None
    book_accuracy: int | None = None
    mpc_percent: float | None = None
    all_candidates: bool = False
    preliminary: bool = False
    comparison_depth: int | None = None
    comparison_mpc_percent: float | None = None


class _BridgeFailure(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def _status(position: Position, status: str) -> EngineResult:
    return EngineResult(
        (), "uncomputed", position.side_to_move, _SCORING_ID, "none", status, None,
        completeness="uncomputed",
    )


@lru_cache(maxsize=4)
def _supports_avx2(directory: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        probe = subprocess.run(
            [directory / _GENERIC_EXE, "--supports-avx2"], cwd=directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_CPU_PROBE_TIMEOUT,
            creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # An older Generic bridge can exit successfully after greeting and seeing EOF.
    return probe.returncode == 0 and probe.stdout.strip() == b"egaroucid-avx2-supported"


def select_native_bridge() -> Path:
    """Find the bridge in the source or frozen layout, with Generic as the baseline."""
    directory = _NATIVE_DIR / "build"
    optimized = directory / _AVX2_EXE
    if os.environ.get(_FORCE_GENERIC) != "1" and optimized.is_file() and _supports_avx2(directory):
        return optimized
    return directory / _GENERIC_EXE


def _start_bridge(path: Path) -> subprocess.Popen[bytes]:
    if path.name.lower() == _AVX2_EXE and path.is_file() and not _supports_avx2(path.parent):
        raise _BridgeFailure("cpu_unsupported")
    try:
        return subprocess.Popen(
            [path, _VERIFY_ASSETS], cwd=path.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except FileNotFoundError as exc:
        raise _BridgeFailure("bridge_missing") from exc
    except OSError as exc:
        status = "cpu_unsupported" if getattr(exc, "winerror", None) == 216 else "launch_failed"
        raise _BridgeFailure(status) from exc


def _asset_lock(engine_version: str) -> dict[str, str]:
    try:
        lock = json.loads(_ASSET_LOCK_PATH.read_text(encoding="utf-8"))
        if lock["upstream"]["commit"] == engine_version and isinstance(lock["assets"], dict):
            return lock["assets"]
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    raise _BridgeFailure("eval_initialization_failed")


def _open_asset(path: Path) -> BinaryIO:
    if sys.platform != "win32":
        return path.open("rb")
    import _winapi
    import msvcrt

    # Keep the verified file readable by the bridge and deny write/delete
    # sharing until the engine has copied it into memory.
    share_read, normal_attributes = 0x1, 0x80
    handle = _winapi.CreateFile(
        str(path), _winapi.GENERIC_READ, share_read, 0, _winapi.OPEN_EXISTING, normal_attributes, 0,
    )
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def _file_stamp(stat: os.stat_result) -> _FileStamp:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_digest(file: BinaryIO, check: Callable[[], None]) -> str:
    digest = sha256()
    while chunk := file.read(1024 * 1024):
        check()
        digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _verified_assets(
    root: Path, expected: dict[str, str], files: tuple[tuple[str, str], ...], check: Callable[[], None],
) -> Iterator[None]:
    with ExitStack() as readers:
        stamps = []
        for relative, status in files:
            check()
            path = root / relative
            want = expected.get(relative)
            if not isinstance(want, str) or re.fullmatch(r"[0-9a-f]{64}", want) is None:
                raise _BridgeFailure(status)
            try:
                file = readers.enter_context(_open_asset(path))
                stamp = _file_stamp(os.fstat(file.fileno()))
                with _digest_lock:
                    cached = _verified_digests.get(path)
                if not stamp[1] or cached != (stamp, want):
                    if _read_digest(file, check) != want or _file_stamp(os.fstat(file.fileno())) != stamp:
                        raise _BridgeFailure(status)
                    if stamp[1]:
                        with _digest_lock:
                            if len(_verified_digests) >= 32:
                                _verified_digests.pop(next(iter(_verified_digests)))
                            _verified_digests[path] = stamp, want
            except OSError as exc:
                raise _BridgeFailure(status) from exc
            stamps.append((path, stamp, status))

        check()
        yield
        # The engine has acknowledged loading. Check that the name still
        # identifies the verified file as well (including a replaced parent).
        for path, stamp, status in stamps:
            try:
                # Windows reports different ctime values through Path.stat
                # and fstat. Compare two handles using the same stat API.
                with _open_asset(path) as current:
                    if _file_stamp(os.fstat(current.fileno())) != stamp:
                        raise _BridgeFailure(status)
            except OSError as exc:
                raise _BridgeFailure(status) from exc
        check()


def _asset_id(assets: dict[str, str], book: bool) -> str:
    files = _BASE_ASSETS + (_BOOK_ASSETS if book else ())
    payload = json.dumps({name: assets[name] for name, _ in files}, sort_keys=True, separators=(",", ":"))
    return f"sha256:{sha256(payload.encode('ascii')).hexdigest()}"


def _check_deadline(cancelled: Callable[[], bool], deadline: float, timeout_status: str) -> None:
    if cancelled():
        raise _BridgeFailure("cancelled")
    if monotonic() >= deadline:
        raise _BridgeFailure(timeout_status)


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
        code = child.wait(timeout=_STOP_GRACE)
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


def _send(child: subprocess.Popen[bytes], payload: dict) -> None:
    assert child.stdin is not None
    try:
        child.stdin.write(json.dumps(payload).encode("ascii") + b"\n")
        child.stdin.flush()
    except OSError as exc:
        raise _exit_failure(child) from exc


def _reap(child: subprocess.Popen[bytes]) -> None:
    assert child.stdin is not None
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(timeout=_STOP_GRACE)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


@contextmanager
def _bridge_process(path: Path) -> Iterator[tuple[subprocess.Popen[bytes], SimpleQueue[tuple[float, bytes]]]]:
    with _start_bridge(path) as child:
        assert child.stdout is not None
        inbox = SimpleQueue()
        reader = Thread(target=_read_stdout, args=(child.stdout, inbox), daemon=True)
        try:
            reader.start()
            yield child, inbox
        finally:
            _reap(child)
            if reader.ident is not None:
                reader.join()


def _validate_ready(message: dict, profile: EngineProfile, cpu_target: str) -> None:
    if message.get("event") == "error" and "job_id" in message and message["job_id"] is None:
        code = message.get("code")
        if code in _INITIALIZATION_ERRORS:
            raise _BridgeFailure(code)
    levels = message.get("levels")
    if (
        message.get("event") != "ready"
        or type(message.get("protocol")) is not int
        or message["protocol"] != 2
        or message.get("engine_id") != EngineId.EGAROUCID
        or message.get("cpu_target") != cpu_target
        or not isinstance(levels, list)
        or any(type(level) is not int for level in levels)
        or type(message.get("time_iterative")) is not bool
    ):
        raise _BridgeFailure("protocol_error")
    if message.get("engine_version") != profile.engine_version:
        raise _BridgeFailure("engine_version_mismatch")
    if profile.search_mode == "time_iterative":
        if not message["time_iterative"]:
            raise _BridgeFailure("unsupported_search_mode")
    elif profile.level not in levels:
        raise _BridgeFailure("unsupported_level")


def _initialize_bridge(
    child: subprocess.Popen[bytes], inbox: SimpleQueue[tuple[float, bytes]], deadline: float,
    cancelled: Callable[[], bool], profile: EngineProfile, path: Path,
) -> dict[str, str] | None:
    cpu_target = "AVX2" if path.name.lower() == _AVX2_EXE else "Generic"
    message = _receive(child, inbox, deadline, cancelled, "startup_timeout")
    if message.get("event") != "verify_assets":
        _validate_ready(message, profile, cpu_target)
        if _VERIFY_ASSETS in child.args:
            raise _BridgeFailure("protocol_error")
        # A directly injected JSON Lines test child can use the base protocol.
        return None
    if type(message.get("protocol")) is not int or message["protocol"] != 2:
        raise _BridgeFailure("protocol_error")
    if message.get("engine_version") != profile.engine_version:
        raise _BridgeFailure("engine_version_mismatch")
    assets = _asset_lock(profile.engine_version)
    with _verified_assets(path.parent, assets, _BASE_ASSETS,
                          lambda: _check_deadline(cancelled, deadline, "startup_timeout")):
        _send(child, {"op": "initialize"})
        _validate_ready(_receive(child, inbox, deadline, cancelled, "startup_timeout"), profile, cpu_target)
    return assets


def check_native_startup(bridge_path: str | Path | None = None) -> str | None:
    """Check the selected target, engine initialization, and packaged assets without searching."""
    path = _path(bridge_path)
    profile = resolve_profile(EngineId.EGAROUCID, DifficultyId.VERY_EASY)
    deadline = monotonic() + _STARTUP_TIMEOUT
    cancelled = lambda: False
    try:
        with _bridge_process(path) as (child, inbox):
            assets = _initialize_bridge(child, inbox, deadline, cancelled, profile, path)
            if assets is None:
                raise _BridgeFailure("protocol_error")
            with _verified_assets(path.parent, assets, _BOOK_ASSETS,
                                  lambda: _check_deadline(cancelled, deadline, "startup_timeout")):
                pass
    except _BridgeFailure as exc:
        return exc.status
    return None


def _check_job(message: dict, job_id: str) -> None:
    if message.get("job_id") != job_id:
        raise _BridgeFailure("protocol_error")
    if message.get("event") == "error" and message.get("code") in (
        "search_failed", "book_initialization_failed",
    ):
        raise _BridgeFailure(message["code"])


def _check_profile(actual: object, requested: EngineProfile) -> None:
    if (
        not isinstance(actual, dict)
        or actual.keys() != {"method", "level", "book", "book_accuracy"}
        or actual["method"] != requested.search_mode
        or type(actual["level"]) is not type(requested.level)
        or actual["level"] != requested.level
        or actual["book"] is not requested.book_enabled
        or type(actual["book_accuracy"]) is not type(requested.book_accuracy)
        or actual["book_accuracy"] != requested.book_accuracy
    ):
        raise _BridgeFailure("protocol_error")


def _coord(value: object) -> Coordinate:
    if not isinstance(value, str) or re.fullmatch(r"[a-h][1-8]", value) is None:
        raise _BridgeFailure("protocol_error")
    return ord(value[0]) - ord("a"), int(value[1]) - 1


def _score(
    data: dict, position: Position, profile: EngineProfile,
) -> tuple[int, str, str, int | None, float | None]:
    score = data.get("score")
    if not isinstance(score, dict):
        raise _BridgeFailure("protocol_error")
    value, source, bound = score.get("value"), score.get("source"), score.get("bound")
    depth, mpc = data.get("depth"), data.get("mpc_percent")
    if (
        score.get("kind") != _SCORE_KIND or score.get("unit") != "disc"
        or score.get("policy") != _SCORE_POLICY or score.get("perspective") != "side_to_move"
        or type(value) is not int or not -64 <= value <= 64
        or bound not in ("unreported", "exact")
        or "depth" not in data or "mpc_percent" not in data
    ):
        raise _BridgeFailure("protocol_error")
    if source == "book":
        if not profile.book_enabled or depth is not None or mpc is not None or bound != "unreported":
            raise _BridgeFailure("protocol_error")
    elif source == "search":
        empties = position.stones.count(Cell.EMPTY)
        if (
            type(depth) is not int or not 1 <= depth <= empties
            or type(mpc) not in (int, float) or mpc not in _SELECTIVITY
            or (bound == "exact" and (mpc != 100 or depth != empties))
        ):
            raise _BridgeFailure("protocol_error")
    else:
        raise _BridgeFailure("protocol_error")
    return value, source, bound, depth, mpc


def _candidate(data: object, position: Position, profile: EngineProfile) -> NativeCandidate:
    if not isinstance(data, dict):
        raise _BridgeFailure("protocol_error")
    value, source, bound, depth, mpc = _score(data, position, profile)
    move = _coord(data.get("move"))
    line = data.get("pv")
    if not isinstance(line, list) or not 1 <= len(line) <= min(depth or _MAX_PV_LENGTH, _MAX_PV_LENGTH):
        raise _BridgeFailure("protocol_error")
    pv = []
    pv_sources = []
    current = position
    for index, step in enumerate(line):
        if not isinstance(step, dict):
            raise _BridgeFailure("protocol_error")
        coordinate = _coord(step.get("move"))
        step_source = step.get("source")
        expected_source = source if index == 0 or source == "book" else "tt"
        if step_source != expected_source or (index == 0 and coordinate != move):
            raise _BridgeFailure("protocol_error")
        turn = resolve_turn(current)
        if turn.result is not None:
            raise _BridgeFailure("protocol_error")
        try:
            current, _ = apply_move(turn.position, coordinate)
        except IllegalMove as exc:
            raise _BridgeFailure("protocol_error") from exc
        pv.append(coordinate)
        pv_sources.append(step_source)
    completeness = "exact" if bound == "exact" else "book" if source == "book" else "estimated"
    return NativeCandidate(move, value, tuple(pv), source, depth, mpc, bound, completeness, tuple(pv_sources))


def _completed_result(
    message: dict, original: Position, position: Position, profile: EngineProfile,
    legal: set[Coordinate],
) -> NativeResult:
    _check_profile(message.get("profile"), profile)
    value, source, bound, depth, mpc = _score(message, position, profile)
    all_candidates = message.get("all_candidates")
    preliminary = message.get("preliminary")
    listing = message.get("candidates")
    if (
        type(all_candidates) is not bool or type(preliminary) is not bool
        or not isinstance(listing, list) or not 1 <= len(listing) <= len(legal)
    ):
        raise _BridgeFailure("protocol_error")
    if not all_candidates and (len(listing) != 1 or profile.level is None or source != "search"):
        raise _BridgeFailure("protocol_error")

    candidates = tuple(_candidate(item, position, profile) for item in listing)
    moves = {candidate.move for candidate in candidates}
    root = candidates[0]
    comparison = {(item.depth, item.mpc_percent) for item in candidates if item.source == "search"}
    if (
        len(comparison) > 1 or len(moves) != len(candidates) or not moves <= legal
        or (all_candidates and moves != legal)
        or any(first.score < second.score for first, second in zip(candidates, candidates[1:]))
        or root.move != _coord(message.get("move"))
        or (root.score, root.source, root.depth, root.mpc_percent) != (value, source, depth, mpc)
        or (bound == "exact" and any(candidate.bound != "exact" for candidate in candidates))
        or (preliminary and (profile.level != 18 or not all_candidates or comparison != {(1, 100)}))
    ):
        raise _BridgeFailure("protocol_error")

    after, _ = apply_move(position, root.move)
    if (
        message.get("after_board") != "".join(_CELLS[stone] for stone in after.stones)
        or message.get("after_turn") != _CELLS[after.side_to_move]
    ):
        raise _BridgeFailure("protocol_error")

    if original.side_to_move is not position.side_to_move:
        candidates = tuple(replace(candidate, score=-candidate.score) for candidate in candidates)
        value = -value
    comparison_depth, comparison_mpc = next(iter(comparison), (None, None))
    completeness = (
        "level_18_presearch" if preliminary else "exact" if bound == "exact" else "book" if source == "book"
        else "time_iteration" if profile.level is None else f"level_{profile.level}"
    )
    return NativeResult(
        candidates, _SCORE_KIND, original.side_to_move, _SCORING_ID, source, "complete", depth,
        score=value, bound=bound, completeness=completeness,
        search_mode=profile.search_mode, level=profile.level, book_accuracy=profile.book_accuracy,
        mpc_percent=mpc, all_candidates=all_candidates, preliminary=preliminary, comparison_depth=comparison_depth,
        comparison_mpc_percent=comparison_mpc,
    )


def _check_progress(previous: NativeResult | None, current: NativeResult) -> None:
    if previous is None:
        return
    if current.level is not None:
        if current.preliminary:
            raise _BridgeFailure("protocol_error")
        if previous.preliminary:
            if current.comparison_depth is None or current.comparison_depth <= previous.comparison_depth:
                raise _BridgeFailure("protocol_error")
            return
        if (
            previous.all_candidates or not current.all_candidates
            or current.comparison_depth != previous.comparison_depth
            or current.comparison_mpc_percent != previous.comparison_mpc_percent
        ):
            raise _BridgeFailure("protocol_error")
        return
    old = (previous.comparison_depth, previous.comparison_mpc_percent)
    new = (current.comparison_depth, current.comparison_mpc_percent)
    if None in old or None in new or new <= old:
        raise _BridgeFailure("protocol_error")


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
    job_id = None
    try:
        startup_started = monotonic()
        with _bridge_process(path) as (child, inbox):
            try:
                assets = _initialize_bridge(child, inbox, startup_started + _STARTUP_TIMEOUT,
                                            cancelled, profile, path)

                # The one-time engine startup has a separate watchdog. Charge
                # all job work, including Python preflight and optional book load.
                deadline = monotonic() + profile.budget_ms / 1000 - (startup_started - search_started)
                legal = {move.coordinate for move in legal_moves(position)}
                job_id = uuid4().hex

                def receive() -> dict:
                    message = _receive(child, inbox, deadline, cancelled, "timeout")
                    _check_job(message, job_id)
                    return message

                if profile.book_enabled:
                    check = lambda: _check_deadline(cancelled, deadline, "timeout")
                    check()
                    book = (
                        _verified_assets(path.parent, assets, _BOOK_ASSETS, check)
                        if assets is not None else nullcontext()
                    )
                    with book:
                        _send(child, {"op": "prepare", "job_id": job_id, "book": True})
                        prepared = receive()
                        if prepared.get("event") != "prepared" or prepared.get("book") is not True:
                            raise _BridgeFailure("protocol_error")

                asset_id = _asset_id(assets, profile.book_enabled) if assets is not None else None

                request = {
                    "op": "analyze", "job_id": job_id,
                    "board": "".join(_CELLS[stone] for stone in position.stones),
                    "turn": _CELLS[position.side_to_move],
                    "method": profile.search_mode, "level": profile.level,
                }
                remaining_ms = int((deadline - monotonic()) * 1000)
                if cancelled():
                    raise _BridgeFailure("cancelled")
                if remaining_ms <= 0:
                    raise _BridgeFailure("timeout")
                _send(child, request | {"budget_ms": remaining_ms})
                started = receive()
                if started.get("event") != "started":
                    raise _BridgeFailure("protocol_error")
                _check_profile(started.get("profile"), profile)

                while True:
                    message = receive()
                    if message.get("event") == "done":
                        done = True
                        status = message.get("status")
                        if status in ("timeout", "cancelled"):
                            raise _BridgeFailure(status)
                        if status != "complete" or latest is None or not latest.all_candidates or latest.preliminary:
                            raise _BridgeFailure("protocol_error")
                        break
                    if message.get("event") != "completed":
                        raise _BridgeFailure("protocol_error")
                    current = _completed_result(message, original, position, profile, legal)
                    _check_progress(latest, current)
                    latest = replace(current, asset_id=asset_id)
            finally:
                if job_id is not None and not done and child.poll() is None:
                    try:
                        _send(child, {"op": "cancel", "job_id": job_id})
                    except _BridgeFailure:
                        pass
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


def _position_reason(position: Position, profile: EngineProfile) -> str | None:
    if profile.engine_id != EngineId.EGAROUCID:
        return "unsupported_engine"
    if (position.topology.width, position.topology.height) != (8, 8):
        return "unsupported_board_size"
    if any(position.topology.wall_mask):
        return "unsupported_walls"
    if position.victory is not Victory.MOST:
        return "unsupported_victory"
    return None


def _search_reason(position: Position, profile: EngineProfile, scoring_id: str | None) -> str | None:
    if 64 - position.stones.count(Cell.EMPTY) < 4:
        return "outside_eval_domain"
    if scoring_id not in (None, _SCORING_ID):
        return "unsupported_scoring"
    if profile.search_mode == "level_capped":
        if type(profile.level) is not int or profile.level not in _SUPPORTED_LEVELS:
            return "unsupported_level"
    elif profile.search_mode == "time_iterative":
        if profile.level is not None:
            return "unsupported_level"
    else:
        return "unsupported_search_mode"
    book = profile.level in (None, 18)
    if profile.book_enabled is not book or (
        (type(profile.book_accuracy) is not int or profile.book_accuracy != 0)
        if book else profile.book_accuracy is not None
    ):
        return "unsupported_book_policy"
    if type(profile.budget_ms) is not int or not 0 <= profile.budget_ms <= _MAX_BUDGET_MS:
        return "invalid_budget"
    return None


def _path(bridge_path: str | Path | None) -> Path:
    return Path(bridge_path).absolute() if bridge_path is not None else select_native_bridge()


def native_capability(
    position: Position,
    profile: EngineProfile,
    *,
    scoring_id: str | None = _SCORING_ID,
    bridge_path: str | Path | None = None,
) -> str | None:
    """Return a capability reason without starting the bridge.

    A supported terminal position needs no executable. CPU and asset failures
    are determined at runtime by the bridge startup and book preparation.
    """
    reason = _position_reason(position, profile)
    if reason is not None or resolve_turn(position).result is not None:
        return reason
    reason = _search_reason(position, profile, scoring_id)
    if reason is not None:
        return reason
    path = _path(bridge_path)
    if not path.is_file():
        return "bridge_missing"
    if path.name.lower() == _AVX2_EXE and not _supports_avx2(path.parent):
        return "cpu_unsupported"
    return None


def search_native(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
    bridge_path: str | Path | None = None,
    scoring_id: str | None = _SCORING_ID,
) -> EngineResult:
    """Return the latest validated checkpoint or a concrete unavailable state.

    A timeout can retain a completed root or an entire comparison. Candidate
    moves after a forced pass belong to the normalized turn, while all scores
    use the original turn's perspective.
    """
    search_started = monotonic()
    is_cancelled = cancelled if cancelled is not None else lambda: False
    if is_cancelled():
        return _status(position, "cancelled")
    reason = _position_reason(position, profile)
    if reason is not None:
        return _status(position, reason)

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
    reason = _search_reason(position, profile, scoring_id)
    if reason is not None:
        return _status(position, reason)
    if profile.budget_ms == 0:
        return _status(position, "timeout")

    result = _run_search(position, turn.position, profile, _path(bridge_path), is_cancelled, search_started)
    return replace(result, passed=turn.passed) if turn.passed is not None else result
