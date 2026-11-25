"""Explicitly loaded experimental Generic EX core for rule probes and exact search."""

from collections.abc import Callable, Iterable
from ctypes import (
    CDLL, CFUNCTYPE, POINTER, Structure, byref, cast, c_char_p, c_int, c_int32, c_uint32, c_uint64, c_void_p,
)
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from os import environ
from pathlib import Path
import sys
from threading import Event, Thread
from time import monotonic
from typing import Literal

from ..domain.board import Cell, Color, Coordinate, Position, Victory

type ExactScoring = Literal["actual_discs", "wdl"]
type ExactStatus = Literal["complete", "timeout", "node_limit", "ineligible"]

_ABI = 1
MAX_EXACT_EMPTIES = 24
_MAX_PV = 49
_EXACT_STATUS: tuple[ExactStatus, ...] = ("complete", "timeout", "node_limit", "ineligible")
_MIDGAME_ABI = 1
_MIDGAME_PV = 128
_MIDGAME_STATUS = ("complete", "timeout", "node_limit", "ineligible", "invalid_input", "cancelled", "no_memory")
_CORE_DISABLED = False
_MIDGAME_UNAVAILABLE = False

type CoreInstallation = tuple[tuple[str, int, int, int, int], ...]


class _ExactReply(Structure):
    _fields_ = [
        ("score", c_int32),
        ("pv_length", c_uint32),
        ("nodes", c_uint64),
        ("pv", c_int32 * _MAX_PV),
    ]


class _MidgameLine(Structure):
    _fields_ = [
        ("square", c_int32), ("utility", c_int32), ("flags", c_uint32),
        ("pv_length", c_uint32), ("pv", c_int32 * _MIDGAME_PV),
    ]


class _MidgameSnapshot(Structure):
    _fields_ = [
        ("depth", c_int32), ("passed", c_int32), ("legal_count", c_int32),
        ("solved", c_int32), ("root_utility", c_int32), ("nodes", c_uint64),
        ("candidate_count", c_uint32), ("candidates", POINTER(_MidgameLine)),
        ("tt_hits", c_uint64), ("tt_cutoffs", c_uint64),
    ]


class _PolicySnapshot(_MidgameSnapshot):
    _fields_ = [
        ("mobility_probes", c_uint64), ("threads", c_uint32), ("selective", c_uint32),
        ("reduction_trials", c_uint64), ("reduction_cuts", c_uint64),
    ]


class _EndgameSnapshot(_PolicySnapshot):
    _fields_ = [("wdl", c_uint32)]


class _SearchResearchSnapshot(_EndgameSnapshot):
    _fields_ = [("aspiration_high", c_uint64), ("aspiration_low", c_uint64), ("retry_nodes", c_uint64)]


_Checkpoint = CFUNCTYPE(None, POINTER(_MidgameSnapshot), c_void_p)


@dataclass(frozen=True, slots=True)
class MidgameLine:
    move: Coordinate
    utility: int
    pv: tuple[Coordinate, ...]
    terminal: bool
    solved: bool
    pv_complete: bool


@dataclass(frozen=True, slots=True)
class MidgameSnapshot:
    depth: int
    passed: Color | None
    legal_count: int
    solved: bool
    utility: int
    candidates: tuple[MidgameLine, ...]
    nodes: int
    tt_hits: int
    tt_cutoffs: int
    mobility_probes: int = 0
    threads: int = 1
    selective: bool = False
    reduction_trials: int = 0
    reduction_cuts: int = 0
    wdl: bool = False
    aspiration_high: int = 0
    aspiration_low: int = 0
    retry_nodes: int = 0


@dataclass(frozen=True, slots=True)
class ExactResult:
    """An experimental result from the original side to move's perspective.

    The actual-disc score is that side's physical stone margin. WDL is
    oriented to the victory condition. None within a completed PV is a pass.
    """

    status: ExactStatus
    scoring: ExactScoring
    score: int | None
    pv: tuple[Coordinate | None, ...]
    nodes: int
    backend: str = "ex-native-generic-v1"

    @property
    def best_move(self) -> Coordinate | None:
        return self.pv[0] if self.pv else None


class NativeExCore:
    """Generic EX implementation. Loading is explicit and never changes the product profile."""

    def __init__(self, path: Path | str) -> None:
        path = Path(path).resolve(strict=True)
        self.variant = "avx2" if "avx2" in path.stem.lower() else "generic"
        if self.variant == "avx2" and not _avx2_supported():
            raise OSError("This system cannot execute the AVX2 EX core.")
        dll = CDLL(str(path))
        board_args = (c_int, c_int, c_char_p, c_char_p, c_int)
        try:
            dll.rex_core_version.argtypes = ()
            dll.rex_core_version.restype = c_int
            if dll.rex_core_version() != _ABI:
                raise OSError("Unsupported Generic EX core ABI.")

            self._legal = dll.rex_core_legal
            self._legal.argtypes = (*board_args, POINTER(c_uint64))
            self._legal.restype = c_int
            self._flips = dll.rex_core_flips
            self._flips.argtypes = (*board_args, c_int, POINTER(c_uint64))
            self._flips.restype = c_int
            self._exact = dll.rex_core_exact
            self._exact.argtypes = (*board_args, c_int, c_int, c_uint64, c_uint64, POINTER(_ExactReply))
            self._exact.restype = c_int
        except AttributeError as error:
            raise OSError("Generic EX core exports are missing.") from error
        revision = getattr(dll, "rex_core_search_revision", None)
        self.search_revision: str | None = None
        if revision is not None:
            revision.argtypes = ()
            revision.restype = c_int
            number = revision()
            if number > 0:
                self.search_revision = f"ex-core-r{number}"
        self._library = dll
        self.has_midgame = self._bind_midgame(board_args)

    def _bind_midgame(self, board_args: tuple) -> bool:
        try:
            version = self._library.rex_core_search_version
            version.argtypes = ()
            version.restype = c_int
            if version() != _MIDGAME_ABI:
                return False
            self._create_cancel = self._library.rex_core_create_cancel
            self._cancel = self._library.rex_core_request_cancel
            self._destroy_cancel = self._library.rex_core_destroy_cancel
            self._search = self._library.rex_core_search
        except AttributeError:
            return False
        self._create_cancel.argtypes = ()
        self._create_cancel.restype = c_void_p
        for operation in (self._cancel, self._destroy_cancel):
            operation.argtypes = (c_void_p,)
            operation.restype = None
        self._search.argtypes = (
            *board_args, c_int, c_uint64, c_uint64, c_int, c_int, c_int, c_int,
            c_void_p, _Checkpoint, c_void_p,
        )
        self._search.restype = c_int
        self._policy = getattr(self._library, "rex_core_search_policy", None)
        if self._policy is not None:
            args = self._search.argtypes
            self._policy.argtypes = (*args[:-4], c_int32, *args[-4:])
            self._policy.restype = c_int
        self._endgame = getattr(self._library, "rex_core_search_endgame", None)
        if self._endgame is not None:
            args = self._search.argtypes
            self._endgame.argtypes = (*args[:-4], c_int32, *args[-4:])
            self._endgame.restype = c_int
        return True

    @property
    def has_endgame_controller(self) -> bool:
        return self.has_midgame and self._endgame is not None

    def _snapshot(self, board: Position, raw: _MidgameSnapshot, all_candidates: bool) -> MidgameSnapshot:
        size = len(board.stones)
        topology = board.topology
        maximum = raw.legal_count if all_candidates else min(1, raw.legal_count)
        if (not 0 <= raw.legal_count <= size or raw.candidate_count != maximum
                or not 0 <= raw.depth <= _MIDGAME_PV or raw.passed not in (0, int(board.side_to_move))
                or raw.solved not in (0, 1) or raw.candidate_count and not raw.candidates
                or (raw.depth == 0) != (raw.legal_count == 0)
                or not raw.candidate_count and (not raw.solved or raw.passed or abs(raw.root_utility) > 8192 + size)):
            raise OSError("Native EX midgame returned an invalid checkpoint.")
        candidates = []
        seen = set()
        for index in range(raw.candidate_count):
            line = raw.candidates[index]
            if (not 1 <= line.pv_length <= min(raw.depth, _MIDGAME_PV) or line.flags & ~7
                    or line.square != line.pv[0] or line.square in seen or abs(line.utility) > 8192 + size):
                raise OSError("Native EX midgame returned an invalid candidate.")
            seen.add(line.square)
            try:
                pv = tuple(topology.coordinates(square) for square in line.pv[:line.pv_length])
            except ValueError as error:
                raise OSError("Native EX midgame returned a PV outside the board.") from error
            candidates.append(MidgameLine(
                pv[0], line.utility, pv, bool(line.flags & 1), bool(line.flags & 2), bool(line.flags & 4),
            ))
        if candidates and raw.root_utility != candidates[0].utility:
            raise OSError("Native EX midgame root and best candidate disagree.")
        policy_stats = () if not isinstance(raw, _PolicySnapshot) else (
            raw.mobility_probes, raw.threads, bool(raw.selective), raw.reduction_trials, raw.reduction_cuts,
        )
        if isinstance(raw, _EndgameSnapshot):
            if raw.wdl not in (0, 1) or raw.wdl and (not raw.solved or raw.selective):
                raise OSError("Native EX returned an invalid proof scale.")
            policy_stats += (bool(raw.wdl),)
        if isinstance(raw, _SearchResearchSnapshot):
            policy_stats += (raw.aspiration_high, raw.aspiration_low, raw.retry_nodes)
        return MidgameSnapshot(
            raw.depth, Cell(raw.passed) if raw.passed else None, raw.legal_count, bool(raw.solved),
            raw.root_utility, tuple(candidates), raw.nodes, raw.tt_hits, raw.tt_cutoffs,
            *policy_stats,
        )

    def search_midgame(
        self, position: Position, *, deadline: float, depth_limit: int, all_candidates: bool,
        on_snapshot: Callable[[float, MidgameSnapshot], None], cancelled: Callable[[], bool] | None = None,
        fixed: bool = False, node_limit: int = 0, preferred: Coordinate | None = None, policy: int = 0,
        endgame_mode: int = 0,
    ) -> str:
        """Run an entire search in C++, with one callback per completed root depth."""
        if not self.has_midgame or policy and self._policy is None or endgame_mode and not self.has_endgame_controller:
            return "ineligible"
        if not (isfinite(deadline) and 1 <= depth_limit <= _MIDGAME_PV and 0 <= node_limit < 2 ** 64
                and 0 <= policy <= 1023 and ((policy >> 6) & 7) != 7
                and 0 <= endgame_mode <= 3 and not (policy and endgame_mode)):
            raise ValueError("Invalid native EX search limits.")
        context = self._create_cancel()
        if not context:
            return "no_memory"
        done = Event()
        failure: list[BaseException] = []

        def watch() -> None:
            while not done.wait(.004):
                if cancelled is not None and cancelled():
                    self._cancel(context)
                    return

        @_Checkpoint
        def receive(pointer, _unused) -> None:
            if failure:
                return
            try:
                captured = monotonic()
                if captured < deadline:
                    raw = pointer.contents
                    if endgame_mode:
                        raw = cast(pointer, POINTER(_EndgameSnapshot)).contents
                    elif policy >= 16:
                        raw = cast(pointer, POINTER(_SearchResearchSnapshot)).contents
                    elif policy:
                        raw = cast(pointer, POINTER(_PolicySnapshot)).contents
                    on_snapshot(captured, self._snapshot(position, raw, all_candidates))
            except BaseException as error:
                failure.append(error)
                self._cancel(context)

        monitor = Thread(target=watch, name="ex-native-cancel", daemon=True) if cancelled is not None else None
        try:
            if cancelled is not None and cancelled():
                return "cancelled"
            if monitor is not None:
                monitor.start()
            preferred_index = -1 if preferred is None else position.topology.index_at(preferred)
            run = self._policy if policy else self._search
            option = (policy,) if policy else ()
            if endgame_mode:
                run, option = self._endgame, (endgame_mode,)
            board = self._board(position, None)
            remaining_us = int((deadline - monotonic()) * 1_000_000)
            if remaining_us <= 0:
                return "timeout"
            status = run(
                *board, position.victory is Victory.LEAST,
                remaining_us, node_limit, depth_limit, fixed, all_candidates, *option, preferred_index, context,
                receive, None,
            )
            if failure:
                raise failure[0]
            if not 0 <= status < len(_MIDGAME_STATUS):
                raise OSError("Native EX midgame returned an unsupported status.")
            return _MIDGAME_STATUS[status]
        finally:
            done.set()
            if monitor is not None and monitor.ident is not None:
                monitor.join()
            self._destroy_cancel(context)

    @staticmethod
    def _board(position: Position, side: Color | None) -> tuple[int, int, bytes, bytes, int]:
        topology = position.topology
        turn = position.side_to_move if side is None else side
        if turn is not Cell.BLACK and turn is not Cell.WHITE:
            raise ValueError("Color must be BLACK or WHITE.")
        return topology.width, topology.height, topology.wall_mask, position.stones, int(turn)

    @staticmethod
    def _mask(output: Iterable[int]) -> int:
        return sum(word << (64 * index) for index, word in enumerate(output))

    def legal_bits(self, position: Position, side: Color | None = None) -> int:
        """Return a row-major bit per legal destination."""
        output = (c_uint64 * ((len(position.stones) + 63) // 64))()
        if self._legal(*self._board(position, side), output):
            raise OSError("Generic EX legal probe rejected the board.")
        return self._mask(output)

    def flip_bits(self, position: Position, move: Coordinate, side: Color | None = None) -> int:
        """Return the captured squares, or zero if the move is illegal."""
        square = position.topology.index_at(move)
        output = (c_uint64 * ((len(position.stones) + 63) // 64))()
        if self._flips(*self._board(position, side), square, output):
            raise OSError("Generic EX flip probe rejected the board.")
        return self._mask(output)

    def solve_exact(
        self, position: Position, *, budget_ms: float, scoring: ExactScoring = "actual_discs",
        node_limit: int | None = None,
    ) -> ExactResult:
        """Solve up to 24 empties. Interrupted searches publish no score or PV."""
        if not isfinite(budget_ms) or not 0 < budget_ms <= 60_000:
            raise ValueError("Budget must be finite and between 0 and 60,000 ms, excluding 0.")
        if scoring not in ("actual_discs", "wdl"):
            raise ValueError("Unknown exact search scoring.")
        if node_limit is not None and (type(node_limit) is not int or not 0 < node_limit < 2 ** 64):
            raise ValueError("Node limit must be a positive 64-bit unsigned integer.")
        reply = _ExactReply()
        status = self._exact(
            *self._board(position, None), position.victory is Victory.LEAST, scoring == "wdl",
            max(1, int(budget_ms * 1_000)), node_limit or 0, byref(reply),
        )
        if not 0 <= status < len(_EXACT_STATUS) or reply.pv_length > _MAX_PV:
            raise OSError("Generic EX exact search returned an unsupported reply.")
        if status != 0:
            return ExactResult(_EXACT_STATUS[status], scoring, None, (), reply.nodes, f"ex-native-{self.variant}-v1")
        pv = tuple(None if index == -1 else position.topology.coordinates(index)
                   for index in reply.pv[:reply.pv_length])
        return ExactResult("complete", scoring, reply.score, pv, reply.nodes, f"ex-native-{self.variant}-v1")


@lru_cache(maxsize=1)
def _avx2_supported() -> bool:
    if sys.platform == "win32":
        from ctypes import WinDLL

        probe = WinDLL("kernel32").IsProcessorFeaturePresent
        probe.argtypes = (c_uint32,)
        probe.restype = c_int
        return bool(probe(40))  # PF_AVX2_INSTRUCTIONS_AVAILABLE includes OS support.
    if sys.platform.startswith("linux"):
        try:
            info = Path("/proc/cpuinfo").read_text(encoding="ascii")
        except (OSError, UnicodeError):
            return False
        flags = [line.partition(":")[2].split() for line in info.splitlines() if line.partition(":")[0].strip() == "flags"]
        return bool(flags) and all("avx2" in features for features in flags)
    return False


@lru_cache(maxsize=2)
def _load_core(path: Path) -> NativeExCore:
    return NativeExCore(path)


def _core_path() -> Path:
    if override := environ.get("REVERSI_EX_NATIVE_CORE"):
        return Path(override)
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
    name = "reversi_ex_core.dll" if sys.platform == "win32" else "libreversi_ex_core.so"
    return root / "native" / "ex_core" / name


def core_installation() -> CoreInstallation:
    """Identify candidate files without loading executable code in the GUI."""
    path = _core_path()
    paths = [path]
    if not environ.get("REVERSI_EX_NATIVE_CORE") and environ.get("REVERSI_EX_FORCE_GENERIC") != "1":
        paths.append(path.with_stem(path.stem + "_avx2"))
    installed = []
    for candidate in paths:
        try:
            stat = candidate.stat()
        except OSError:
            continue
        installed.append((str(candidate), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(installed)


def midgame_load_failed() -> bool:
    """The worker's last real load found no usable midgame implementation."""
    return _MIDGAME_UNAVAILABLE


def available_core() -> NativeExCore | None:
    """Reuse a loaded compatible core and allow missing copies to be repaired."""
    global _MIDGAME_UNAVAILABLE
    _MIDGAME_UNAVAILABLE = False
    if _CORE_DISABLED:
        return None
    path = _core_path()
    if not environ.get("REVERSI_EX_NATIVE_CORE") and environ.get("REVERSI_EX_FORCE_GENERIC") != "1":
        optimized = path.with_stem(path.stem + "_avx2")
        if optimized.is_file() and _avx2_supported():
            try:
                candidate = _load_core(optimized.resolve(strict=True))
                if candidate.has_midgame:
                    return candidate
            except OSError:
                pass
    try:
        candidate = _load_core(path.resolve(strict=True))
    except OSError:
        _MIDGAME_UNAVAILABLE = True
        return None
    _MIDGAME_UNAVAILABLE = not candidate.has_midgame
    return candidate


def disable_core_for_worker() -> None:
    """Keep a replacement worker in the Python backend after a native process exit."""
    global _CORE_DISABLED
    _CORE_DISABLED = True
