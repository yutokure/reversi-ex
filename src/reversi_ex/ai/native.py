"""Select and run the pinned Egaroucid JSON Lines bridge."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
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
from ..domain.rules import IllegalMove, MatchResult, apply_move, legal_moves, resolve_turn
from .profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from .result import Candidate, EngineResult


_NATIVE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3])) / "native" / "egaroucid_bridge"
_ASSET_LOCK_PATH = _NATIVE_DIR / "asset-lock.json"
_GENERIC_EXE = "egaroucid-bridge-generic.exe"
_AVX2_EXE = "egaroucid-bridge-avx2.exe"
_FORCE_GENERIC = "REVERSI_EX_FORCE_GENERIC"
# The Generic process can take several seconds to launch on a cold system.
# Charge the probe to preparation and reserve time for the selected bridge.
_CPU_PROBE_TIMEOUT = 6.0
_cpu_support: dict[Path, bool] = {}
_VERIFY_ASSETS = "--verify-assets"
_PROTOCOL = 3
_BASE_ASSETS = (
    ("resources/hash/hash25.eghs", "hash_initialization_failed"),
    ("resources/eval.egev2", "eval_initialization_failed"),
    ("resources/eval_move_ordering_end.egev", "eval_initialization_failed"),
)
_BOOK_ASSETS = (("resources/book.egbk3", "book_initialization_failed"),)
type _FileStamp = tuple[int, int, int, int, int]
type _AssetStamps = tuple[tuple[Path, _FileStamp, str], ...]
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
_ACTUAL_SCORING_ID = "actual_discs"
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

    def completes_profile(self, profile: EngineProfile) -> bool:
        """Distinguish a finished comparison from a displayable checkpoint."""
        if (not self.all_candidates or self.preliminary or self.search_mode != profile.search_mode
                or self.level != profile.level or self.book_accuracy != profile.book_accuracy):
            return False
        if self.completeness == "exact":
            return self.bound == "exact"
        if profile.level is not None:
            return self.completeness in (f"level_{profile.level}", "book")
        if self.completeness == "book" and all(
            isinstance(candidate, NativeCandidate) and candidate.source == "book" for candidate in self.candidates
        ):
            return True
        return self.completeness in ("time_iteration", "book") and self.status in ("complete", "timeout")


class _BridgeFailure(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def _status(position: Position, status: str) -> EngineResult:
    return EngineResult(
        (), "uncomputed", position.side_to_move, _SCORING_ID, "none", status, None,
        completeness="uncomputed",
    )


def _supports_avx2(
    directory: Path, timeout: float = _CPU_PROBE_TIMEOUT, cancelled: Callable[[], bool] | None = None,
) -> bool:
    if sys.platform != "win32":
        return False
    if directory in _cpu_support:
        return _cpu_support[directory]
    try:
        with subprocess.Popen(
            [directory / _GENERIC_EXE, "--supports-avx2"], cwd=directory, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        ) as probe:
            deadline = monotonic() + timeout
            try:
                while probe.poll() is None:
                    if cancelled is not None and cancelled():
                        raise _BridgeFailure("cancelled")
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return False
                    try:
                        probe.wait(timeout=min(_POLL_INTERVAL, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                assert probe.stdout is not None
                # Old Generic bridges can exit successfully after greeting and seeing EOF.
                supported = probe.returncode == 0 and probe.stdout.read(128).strip() == b"egaroucid-avx2-supported"
            finally:
                if probe.poll() is None:
                    probe.kill()
                    probe.wait()
    except OSError:
        return False
    _cpu_support[directory] = supported
    return supported


def _probe_avx2(directory: Path, deadline: float | None, cancelled: Callable[[], bool] | None) -> bool:
    if deadline is None and cancelled is None:
        return _supports_avx2(directory)
    remaining = _CPU_PROBE_TIMEOUT if deadline is None else min(_CPU_PROBE_TIMEOUT, (deadline - monotonic()) * 0.6)
    return remaining > 0 and _supports_avx2(directory, remaining, cancelled)


def select_native_bridge(*, deadline: float | None = None, cancelled: Callable[[], bool] | None = None) -> Path:
    """Find the bridge in the source or frozen layout, with Generic as the baseline."""
    directory = _NATIVE_DIR / "build"
    optimized = directory / _AVX2_EXE
    if os.environ.get(_FORCE_GENERIC) != "1" and optimized.is_file() and _probe_avx2(directory, deadline, cancelled):
        return optimized
    return directory / _GENERIC_EXE


def _start_bridge(path: Path) -> subprocess.Popen[bytes]:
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
) -> Iterator[_AssetStamps]:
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
        yield tuple(stamps)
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


def _assets_current(stamps: _AssetStamps) -> bool:
    try:
        for path, expected, _ in stamps:
            with _open_asset(path) as current:
                if not expected[1] or _file_stamp(os.fstat(current.fileno())) != expected:
                    return False
    except OSError:
        return False
    return True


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
    checkpoint_cutoff: Callable[[], float | None] = lambda: None,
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
        cutoff = checkpoint_cutoff()
        if cutoff is not None and received_at > cutoff:
            raise _BridgeFailure("cancelled")
        return _decode(child, line)


def _decode(child: subprocess.Popen[bytes], line: bytes) -> dict:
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
        or message["protocol"] != _PROTOCOL
        or message.get("engine_id") != EngineId.EGAROUCID
        or message.get("cpu_target") != cpu_target
        or ("search_revision" in message and not (
            isinstance(message["search_revision"], str) and 0 < len(message["search_revision"]) <= 96
        ))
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
    cancelled: Callable[[], bool], profile: EngineProfile, path: Path, timeout_status: str,
) -> tuple[dict, dict[str, str] | None, _AssetStamps]:
    cpu_target = "AVX2" if path.name.lower() == _AVX2_EXE else "Generic"
    message = _receive(child, inbox, deadline, cancelled, timeout_status)
    if message.get("event") != "verify_assets":
        _validate_ready(message, profile, cpu_target)
        if _VERIFY_ASSETS in child.args:
            raise _BridgeFailure("protocol_error")
        # A directly injected JSON Lines test child can use the base protocol.
        return message, None, ()
    if type(message.get("protocol")) is not int or message["protocol"] != _PROTOCOL:
        raise _BridgeFailure("protocol_error")
    if message.get("engine_version") != profile.engine_version:
        raise _BridgeFailure("engine_version_mismatch")
    assets = _asset_lock(profile.engine_version)
    with _verified_assets(path.parent, assets, _BASE_ASSETS,
                          lambda: _check_deadline(cancelled, deadline, timeout_status)) as stamps:
        _send(child, {"op": "initialize"})
        ready = _receive(child, inbox, deadline, cancelled, timeout_status)
        _validate_ready(ready, profile, cpu_target)
    return ready, assets, stamps


def check_native_installation(bridge_path: str | Path | None = None) -> str | None:
    """Check packaged file availability without launching a process or hashing assets."""
    path = Path(bridge_path) if bridge_path is not None else _NATIVE_DIR / "build" / _GENERIC_EXE
    if not path.is_file():
        return "bridge_missing"
    profile = resolve_profile(EngineId.EGAROUCID, DifficultyId.VERY_EASY)
    try:
        assets = _asset_lock(profile.engine_version)
    except _BridgeFailure as exc:
        return exc.status
    for name, status in _BASE_ASSETS + _BOOK_ASSETS:
        if name not in assets or not (path.parent / name).is_file():
            return status
    return None


def check_native_startup(bridge_path: str | Path | None = None) -> str | None:
    """Check the selected target, engine initialization, and packaged assets without searching."""
    profile = resolve_profile(EngineId.EGAROUCID, DifficultyId.VERY_EASY)
    deadline = monotonic() + _STARTUP_TIMEOUT
    cancelled = lambda: False
    try:
        path = _execution_path(bridge_path, deadline, cancelled, "startup_timeout")
        with _bridge_process(path) as (child, inbox):
            _, assets, _ = _initialize_bridge(child, inbox, deadline, cancelled, profile, path, "startup_timeout")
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
        "search_failed", "book_initialization_failed", "unsupported_book_policy",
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
        or (preliminary and (profile.level not in (6, 18) or not all_candidates or comparison != {(1, 100)}
                             or bound == "exact" or any(candidate.bound == "exact" for candidate in candidates)))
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
        f"level_{profile.level}_presearch" if preliminary else "exact" if bound == "exact" else "book" if source == "book"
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


@dataclass(slots=True)
class _Connection:
    process: subprocess.Popen[bytes]
    inbox: SimpleQueue[tuple[float, bytes]]
    path: Path
    ready: dict
    assets: dict[str, str] | None
    base: _AssetStamps
    book: _AssetStamps | None = None

    def current(self, profile: EngineProfile) -> bool:
        book = self.book if profile.book_enabled and self.book is not None else ()
        return (self.process.poll() is None and self.ready["engine_version"] == profile.engine_version
                and (self.assets is None or self.assets == _asset_lock(profile.engine_version))
                and _assets_current(self.base + book))


@dataclass(frozen=True, slots=True)
class _VerifiedAssets:
    backend: str
    search_revision: str | None
    engine_version: str
    digests: dict[str, str]
    base: _AssetStamps
    book: _AssetStamps | None

    def asset_id(self, profile: EngineProfile) -> str | None:
        if profile.engine_version != self.engine_version or (profile.book_enabled and self.book is None):
            return None
        book = self.book if profile.book_enabled and self.book is not None else ()
        if self.digests == _asset_lock(self.engine_version) and _assets_current(self.base + book):
            return _asset_id(self.digests, profile.book_enabled)
        return None


class NativeBridge:
    """One serial bridge connection, owned and closed by the search supervisor."""

    def __init__(self, bridge_path: str | Path | None = None) -> None:
        self._bridge_path = bridge_path
        self._stack = ExitStack()
        self._connection: _Connection | None = None
        self._verified: _VerifiedAssets | None = None

    def close(self) -> None:
        self._connection = None
        self._stack.close()

    def ready_for(self, profile: EngineProfile) -> bool:
        connection = self._connection
        try:
            if (connection is not None and (not profile.book_enabled or connection.book is not None)
                    and connection.current(profile)):
                cpu_target = "AVX2" if connection.path.name.lower() == _AVX2_EXE else "Generic"
                _validate_ready(connection.ready, profile, cpu_target)
                return True
        except _BridgeFailure:
            pass
        return False

    def asset_id(self, profile: EngineProfile) -> str | None:
        verified = self._verified
        try:
            return verified.asset_id(profile) if verified is not None else None
        except _BridgeFailure:
            return None

    @property
    def verified_search(self) -> tuple[str, str | None] | None:
        verified = self._verified
        return (verified.backend, verified.search_revision) if verified is not None else None

    def _observe_assets(self, connection: _Connection) -> None:
        if connection.assets is not None:
            previous = self._verified
            book = connection.book
            if (book is None and previous is not None and previous.base == connection.base
                    and previous.digests == connection.assets):
                book = previous.book
            self._verified = _VerifiedAssets(
                f"egaroucid-{connection.ready['cpu_target'].lower()}", connection.ready.get("search_revision"),
                connection.ready["engine_version"], connection.assets, connection.base, book,
            )

    def _connect(
        self, path: Path, profile: EngineProfile, deadline: float,
        cancelled: Callable[[], bool], timeout_status: str,
    ) -> _Connection:
        with ExitStack() as opening:
            child, inbox = opening.enter_context(_bridge_process(path))
            ready, assets, base = _initialize_bridge(child, inbox, deadline, cancelled, profile, path, timeout_status)
            connection = _Connection(child, inbox, path, ready, assets, base)
            self._stack.enter_context(opening.pop_all())
        return connection

    def _prepare(
        self, profile: EngineProfile, deadline: float, cancelled: Callable[[], bool],
        timeout_status: str,
    ) -> _Connection:
        check = lambda: _check_deadline(cancelled, deadline, timeout_status)
        check()
        connection = self._connection
        if connection is not None and not connection.current(profile):
            self.close()
            connection = None
        if connection is None:
            path = _execution_path(self._bridge_path, deadline, cancelled, timeout_status)
            check()
            try:
                connection = self._connect(path, profile, deadline, cancelled, timeout_status)
            except _BridgeFailure as exc:
                # Only auto-selection may retry a launch failure. Both children
                # share the original deadline and verify the same pinned assets.
                if (self._bridge_path is not None or path.name.lower() != _AVX2_EXE
                        or exc.status not in ("bridge_missing", "launch_failed", "bridge_exited", "cpu_unsupported")):
                    raise
                check()
                connection = self._connect(path.with_name(_GENERIC_EXE), profile, deadline, cancelled, timeout_status)
            self._connection = connection
            self._observe_assets(connection)
        else:
            cpu_target = "AVX2" if connection.path.name.lower() == _AVX2_EXE else "Generic"
            _validate_ready(connection.ready, profile, cpu_target)

        if profile.book_enabled and connection.book is None:
            child, inbox = connection.process, connection.inbox
            book_id = uuid4().hex
            verified = (
                _verified_assets(connection.path.parent, connection.assets, _BOOK_ASSETS, check)
                if connection.assets is not None else nullcontext(())
            )
            with verified as stamps:
                check()
                _send(child, {"op": "prepare", "job_id": book_id, "book": True})
                prepared = _receive(child, inbox, deadline, cancelled, timeout_status)
                _check_job(prepared, book_id)
                if prepared.get("event") != "prepared" or prepared.get("book") is not True:
                    raise _BridgeFailure("protocol_error")
            connection.book = stamps
            self._observe_assets(connection)
        return connection

    def warm(self, profile: EngineProfile, cancelled: Callable[[], bool]) -> str | None:
        """Initialize the selected resources before a job is dispatched."""
        try:
            self._prepare(profile, monotonic() + _STARTUP_TIMEOUT, cancelled, "startup_timeout")
        except _BridgeFailure as exc:
            self.close()
            return exc.status
        return None

    def search(
        self, original: Position, position: Position, profile: EngineProfile, deadline: float,
        cancelled: Callable[[], bool], checkpoint_cutoff: Callable[[], float | None],
    ) -> EngineResult:
        latest = None
        done = False
        started = False
        job_id = uuid4().hex
        child = None

        def process_checkpoint(message: dict) -> None:
            nonlocal latest
            current = _completed_result(message, original, position, profile, legal)
            _check_progress(latest, current)
            latest = replace(current, asset_id=asset_id, backend=f"egaroucid-{connection.ready['cpu_target'].lower()}",
                             search_policy=profile.search_mode, search_revision=connection.ready.get("search_revision"))

        try:
            try:
                startup_limit = monotonic() + _STARTUP_TIMEOUT
                connection = self._prepare(profile, min(deadline, startup_limit), cancelled,
                                           "startup_timeout" if startup_limit < deadline else "timeout")
                child, inbox = connection.process, connection.inbox
                asset_id = _asset_id(connection.assets, profile.book_enabled) if connection.assets is not None else None
                legal = {move.coordinate for move in legal_moves(position)}

                def receive() -> dict:
                    message = _receive(child, inbox, deadline, cancelled, "timeout", checkpoint_cutoff)
                    _check_job(message, job_id)
                    return message

                request = {
                    "op": "analyze", "job_id": job_id,
                    "board": "".join(_CELLS[stone] for stone in position.stones),
                    "turn": _CELLS[position.side_to_move],
                    "method": profile.search_mode, "level": profile.level, "book": profile.book_enabled,
                }
                _check_deadline(cancelled, deadline, "timeout")
                remaining_ms = int((deadline - monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise _BridgeFailure("timeout")
                _send(child, request | {"budget_ms": remaining_ms})
                message = receive()
                if message.get("event") != "started":
                    raise _BridgeFailure("protocol_error")
                _check_profile(message.get("profile"), profile)
                started = True

                while True:
                    message = receive()
                    if message.get("event") == "done":
                        status = message.get("status")
                        if status in ("timeout", "cancelled"):
                            done = True
                            raise _BridgeFailure(status)
                        if status != "complete" or latest is None or not latest.all_candidates or latest.preliminary:
                            raise _BridgeFailure("protocol_error")
                        done = True
                        break
                    if message.get("event") != "completed":
                        raise _BridgeFailure("protocol_error")
                    process_checkpoint(message)
            except _BridgeFailure as exc:
                cutoff = checkpoint_cutoff()
                if exc.status != "cancelled" or cutoff is None or child is None:
                    raise
                # Accept only already received, same-job checkpoints predating the stop.
                while not inbox.empty():
                    received_at, line = inbox.get_nowait()
                    if received_at > min(cutoff, deadline):
                        break
                    message = _decode(child, line)
                    _check_job(message, job_id)
                    if not started and message.get("event") == "started":
                        _check_profile(message.get("profile"), profile)
                        started = True
                        continue
                    if not started or message.get("event") != "completed":
                        break
                    process_checkpoint(message)
                raise
            finally:
                if not done:
                    if child is not None and child.poll() is None:
                        try:
                            _send(child, {"op": "cancel", "job_id": job_id})
                        except _BridgeFailure:
                            pass
                    self.close()
        except _BridgeFailure as exc:
            if exc.status in ("cancelled", "timeout"):
                if cancelled():
                    if latest is not None and checkpoint_cutoff() is not None:
                        return replace(latest, status="partial")
                    return _status(original, "cancelled")
                if exc.status == "timeout" and latest is not None:
                    return replace(latest, status="timeout")
            return _status(original, exc.status)
        if cancelled() and checkpoint_cutoff() is None:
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
    if type(profile.book_enabled) is not bool:
        return "unsupported_book_policy"
    if profile.book_enabled:
        if (profile.difficulty_id not in (DifficultyId.VERY_HARD, DifficultyId.MASTER)
                or profile.level not in (None, 18)
                or type(profile.book_accuracy) is not int or profile.book_accuracy != 0):
            return "unsupported_book_policy"
    elif profile.book_accuracy is not None:
        return "unsupported_book_policy"
    if type(profile.budget_ms) is not int or not 0 <= profile.budget_ms <= _MAX_BUDGET_MS:
        return "invalid_budget"
    return None


def _path(bridge_path: str | Path | None) -> Path:
    return Path(bridge_path).absolute() if bridge_path is not None else select_native_bridge()


def _execution_path(
    bridge_path: str | Path | None, deadline: float, cancelled: Callable[[], bool], timeout_status: str,
) -> Path:
    if bridge_path is None:
        return select_native_bridge(deadline=deadline, cancelled=cancelled)
    path = Path(bridge_path).absolute()
    if path.name.lower() == _AVX2_EXE and path.is_file():
        supported = _probe_avx2(path.parent, deadline, cancelled)
        _check_deadline(cancelled, deadline, timeout_status)
        if not supported:
            raise _BridgeFailure("cpu_unsupported")
    return path


def native_capability(
    position: Position,
    profile: EngineProfile,
    *,
    scoring_id: str | None = _SCORING_ID,
    bridge_path: str | Path | None = None,
    probe_cpu: bool = True,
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
    if profile.engine_version != resolve_profile(profile.engine_id, profile.difficulty_id).engine_version:
        return "engine_version_mismatch"
    if bridge_path is None and not probe_cpu:
        path = _NATIVE_DIR / "build" / _GENERIC_EXE
    else:
        path = _path(bridge_path)
    if not path.is_file():
        return "bridge_missing"
    if probe_cpu and path.name.lower() == _AVX2_EXE and not _supports_avx2(path.parent):
        return "cpu_unsupported"
    return None


def native_terminal_result(
    position: Position, terminal: MatchResult, profile: EngineProfile, scoring_id: str | None,
) -> EngineResult:
    """Compute terminal scores from the rules counts without opening native assets."""
    capability = _position_reason(position, profile)
    if scoring_id not in (None, _ACTUAL_SCORING_ID, _SCORING_ID):
        return _status(position, "unsupported_scoring")
    if scoring_id == _SCORING_ID and capability is not None:
        return _status(position, capability)
    counts = terminal.counts
    value = counts.black - counts.white
    official = capability is None and scoring_id != _ACTUAL_SCORING_ID
    if official and value != 0:
        empties = 64 - counts.black - counts.white
        value += empties if value > 0 else -empties
    if position.side_to_move is Cell.WHITE:
        value = -value
    return EngineResult(
        (), _SCORE_KIND if official else "terminal_disc_difference", position.side_to_move,
        _SCORING_ID if official else _ACTUAL_SCORING_ID, "rules", "complete", 0,
        score=value, bound="exact", completeness="exact",
    )


def search_native(
    position: Position,
    profile: EngineProfile,
    *,
    cancelled: Callable[[], bool] | None = None,
    bridge_path: str | Path | None = None,
    scoring_id: str | None = None,
    bridge: NativeBridge | None = None,
    deadline: float | None = None,
    checkpoint_cutoff: Callable[[], float | None] = lambda: None,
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
    turn = resolve_turn(position)
    if turn.result is not None and profile.engine_id is EngineId.EGAROUCID:
        return native_terminal_result(position, turn.result, profile, scoring_id)
    reason = _position_reason(position, profile)
    if reason is not None:
        return _status(position, reason)
    reason = _search_reason(position, profile, scoring_id)
    if reason is not None:
        return _status(position, reason)
    if profile.budget_ms == 0:
        return _status(position, "timeout")

    if deadline is None:
        deadline = search_started + profile.budget_ms / 1000
    connection = bridge if bridge is not None else NativeBridge(bridge_path)
    try:
        result = connection.search(position, turn.position, profile, deadline, is_cancelled, checkpoint_cutoff)
    finally:
        if bridge is None:
            connection.close()
    return replace(result, passed=turn.passed) if turn.passed is not None else result
