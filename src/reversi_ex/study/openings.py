"""Opening names for standard positions and their legal continuations."""

from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path

from reversi_ex.domain import Coordinate, Position, apply_move, legal_moves

from .standard import is_standard_position, parse_standard_position, parse_standard_transcript


def _symmetries(stones: bytes) -> tuple[bytes, ...]:
    transpose = bytes(stones[x * 8 + y] for y in range(8) for x in range(8))
    return stones, stones[::-1], transpose, transpose[::-1]


class OpeningTable:
    def __init__(self, entries: Iterable[tuple[Position, str]], *, source: str) -> None:
        self.source = source
        self._names: dict[bytes, str] = {}
        for position, name in entries:
            for stones in _symmetries(position.stones):
                self._names.setdefault(stones, name)

    @classmethod
    def basic(cls, *, japanese: bool) -> "OpeningTable":
        # The three replies to f5, cross-checked against the pinned opening table.
        lines = (
            ("f5d6", "縦取り" if japanese else "Perpendicular"),
            ("f5f6", "斜め取り" if japanese else "Diagonal"),
            ("f5f4", "平行取り" if japanese else "Parallel"),
        )
        return cls(
            ((parse_standard_transcript(line).selected_node.position, name) for line, name in lines),
            source="basic-opening-names",
        )

    @classmethod
    def load(cls, path: Path | str) -> "OpeningTable":
        """Read a pinned Egaroucid openings.txt supplied by the caller."""
        data = Path(path).read_bytes()
        entries = []
        for index, line in enumerate(data.decode("utf-8-sig").splitlines(), 1):
            if not line.strip():
                continue
            board, _, name = line.partition(" ")
            if len(board) != 64 or not name.strip():
                raise ValueError(f"Invalid opening at line {index}.")
            entries.append((parse_standard_position(board + "B"), name.strip()))
        return cls(entries, source=f"openings.txt sha256:{sha256(data).hexdigest()}")

    def name(self, position: Position) -> str | None:
        return self._names.get(position.stones) if is_standard_position(position) else None

    def suggestions(self, position: Position) -> tuple[tuple[Coordinate, str], ...]:
        if not is_standard_position(position):
            return ()
        suggestions = []
        for move in legal_moves(position):
            after, _ = apply_move(position, move.coordinate)
            name = self.name(after)
            if name is not None:
                suggestions.append((move.coordinate, name))
        return tuple(suggestions)
