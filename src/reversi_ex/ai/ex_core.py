"""Explicitly loaded experimental Generic EX core for rule probes and exact search."""

from collections.abc import Iterable
from ctypes import CDLL, POINTER, Structure, byref, c_char_p, c_int, c_int32, c_uint32, c_uint64
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from os import environ
from pathlib import Path
import sys
from typing import Literal

from ..domain.board import Cell, Color, Coordinate, Position, Victory

type ExactScoring = Literal["actual_discs", "wdl"]
type ExactStatus = Literal["complete", "timeout", "node_limit", "ineligible"]

_ABI = 1
MAX_EXACT_EMPTIES = 24
_MAX_PV = 49
_EXACT_STATUS: tuple[ExactStatus, ...] = ("complete", "timeout", "node_limit", "ineligible")


class _ExactReply(Structure):
    _fields_ = [
        ("score", c_int32),
        ("pv_length", c_uint32),
        ("nodes", c_uint64),
        ("pv", c_int32 * _MAX_PV),
    ]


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
        dll = CDLL(str(Path(path).resolve(strict=True)))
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
        self._library = dll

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
            return ExactResult(_EXACT_STATUS[status], scoring, None, (), reply.nodes)
        pv = tuple(None if index == -1 else position.topology.coordinates(index)
                   for index in reply.pv[:reply.pv_length])
        return ExactResult("complete", scoring, reply.score, pv, reply.nodes)


@lru_cache(maxsize=2)
def _load_core(path: Path) -> NativeExCore:
    return NativeExCore(path)


def available_core() -> NativeExCore | None:
    """Reuse a loaded compatible core and allow missing copies to be repaired."""
    override = environ.get("REVERSI_EX_NATIVE_CORE")
    if override:
        path = Path(override)
    else:
        root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
        name = "reversi_ex_core.dll" if sys.platform == "win32" else "libreversi_ex_core.so"
        path = root / "native" / "ex_core" / name
    try:
        return _load_core(path.resolve(strict=True))
    except OSError:
        return None
