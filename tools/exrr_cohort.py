"""Deterministic, evaluation-free opening generator for the frozen EXRR acceptance set."""

import json
from hashlib import sha256
from random import Random

from reversi_ex.domain import apply_move, initial_position, legal_moves, resolve_turn
from reversi_ex.storage.legacy_board import serialize_legacy_board


def canonical_rows(rows):
    transpose = tuple("".join(column) for column in zip(*rows))
    return min(
        tuple(row[::-1] for row in grid) if mirror else tuple(grid)
        for frame in (tuple(rows), transpose) for grid in (frame, frame[::-1])
        for mirror in (False, True)
    )


def final_openings(fixtures):
    seen = set()
    for split in ("tuning", "holdout", "reserve"):
        for old in json.loads((fixtures / (split + ".json")).read_text()):
            if old["victory"] == "most":
                seen.add(canonical_rows(old["rows"]))
    starts = []
    initial = initial_position()
    for index in range(32):
        seed = 2026112599 + index
        generator = Random(seed)
        for _ in range(100):
            position = initial
            placements = []
            for _ in range(8 + index % 16):
                turn = resolve_turn(position)
                if turn.result is not None:
                    break
                moves = sorted(move.coordinate for move in legal_moves(turn.position))
                x, y = generator.choice(moves)
                placements.append(chr(65 + x) + str(y + 1))
                position = apply_move(turn.position, (x, y))[0]
            rows = serialize_legacy_board(position).splitlines()
            orbit = canonical_rows(rows)
            if resolve_turn(position).result is None and orbit not in seen:
                break
        else:
            raise ValueError("Could not generate a unique acceptance opening")
        seen.add(orbit)
        starts.append({
            "id": f"exrr-final-{index + 1:02}", "split": "exrr-final", "stage": "game",
            "sequence_seed": seed, "mode": "normal", "group": "standard", "victory": "most",
            "turn": position.side_to_move.name.lower(), "origin": "legal_prefix",
            "placements": placements, "rows": rows, "position_hash": position.position_hash,
            "terrain_sha256": sha256(bytes((8, 8)) + initial.topology.wall_mask).hexdigest(),
        })
    return starts
