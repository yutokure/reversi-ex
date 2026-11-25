"""Research-only fixed-depth D0 search with incremental C++ motif evaluation."""

from ctypes import POINTER, Structure, byref, c_char_p, c_int, c_int32, c_uint64
from dataclasses import dataclass
from math import isfinite
from time import monotonic

from ..domain.board import Cell, Color, Coordinate, Position, Victory
from .ex_core import NativeExCore
from .pattern_v6 import PatternModel


class _Weight(Structure):
    _fields_ = [("key", c_int32), ("weight", c_int32)]


class _Reply(Structure):
    _fields_ = [
        ("passed", c_int32), ("root_evaluation", c_int32), ("legal_count", c_int32),
        ("windows", c_int32), ("nodes", c_uint64), ("window_updates", c_uint64),
        ("pattern_bytes", c_uint64), ("preparation_us", c_uint64), ("search_us", c_uint64),
    ]


@dataclass(frozen=True, slots=True)
class PatternSearchResult:
    """Heuristic root probe and full-width candidate values for the normalized mover."""

    status: str
    asset_id: str
    backend: str
    passed: Color | None = None
    root_evaluation: int | None = None
    candidates: tuple[tuple[Coordinate, int], ...] = ()
    nodes: int = 0
    windows: int = 0
    window_updates: int = 0
    pattern_bytes: int = 0
    preparation_us: int = 0
    search_us: int = 0


def search_pattern(
    core: NativeExCore, model: PatternModel, position: Position, *, depth: int, deadline: float,
    rebuild: bool = False,
) -> PatternSearchResult:
    """Run a research search. Depth zero probes only the original mover's static score.

    Pass an already validated model. Asset I/O belongs inside the outer request
    deadline when timing a cold request. No completed result survives a timeout.
    """
    if type(depth) is not int or not 0 <= depth <= 128 or not isfinite(deadline):
        raise ValueError("Invalid pattern search limits.")
    backend = f"ex-native-{core.variant}-pattern-v1"
    if monotonic() >= deadline:
        return PatternSearchResult("timeout", model.asset_id, backend)
    run = getattr(core._library, "rex_core_pattern_search_v1", None)
    if run is None:
        return PatternSearchResult("ineligible", model.asset_id, backend)
    run.argtypes = (c_int, c_int, c_char_p, c_char_p, c_int, c_int, POINTER(_Weight), c_int,
                    c_int, c_uint64, c_int, POINTER(_Reply), POINTER(c_int32))
    run.restype = c_int
    head = model.weights[position.victory]
    packed = (_Weight * len(head))(*(_Weight(key, weight) for key, weight in sorted(head.items())))
    board = core._board(position, None)
    reply = _Reply()
    raw = (c_int32 * len(position.stones))()
    remaining_us = int((deadline - monotonic()) * 1_000_000)
    if remaining_us <= 0:
        return PatternSearchResult("timeout", model.asset_id, backend)
    status = run(*board, position.victory is Victory.LEAST, packed, len(head), depth,
                 min(60_000_000, remaining_us), rebuild, byref(reply), raw)
    if status == 1 or monotonic() >= deadline:
        return PatternSearchResult("timeout", model.asset_id, backend, nodes=reply.nodes)
    if status == 6:
        return PatternSearchResult("no_memory", model.asset_id, backend)
    if (status or reply.passed not in (0, int(position.side_to_move))
            or abs(reply.root_evaluation) > 4096 or not 0 <= reply.windows <= 5 * len(raw)):
        raise OSError("Invalid native pattern search result.")
    candidates = []
    if depth:
        for square, value in enumerate(raw):
            if value == -16384:
                continue
            if abs(value) > 8192 + len(raw):
                raise OSError("Invalid native pattern candidate.")
            candidates.append((position.topology.coordinates(square), value))
    if len(candidates) != reply.legal_count:
        raise OSError("Incomplete native pattern candidate set.")
    candidates.sort(key=lambda item: -item[1])
    if monotonic() >= deadline:
        return PatternSearchResult("timeout", model.asset_id, backend, nodes=reply.nodes)
    return PatternSearchResult(
        "complete", model.asset_id, backend, Cell(reply.passed) if reply.passed else None,
        reply.root_evaluation, tuple(candidates), reply.nodes, reply.windows, reply.window_updates,
        reply.pattern_bytes, reply.preparation_us, reply.search_us,
    )
