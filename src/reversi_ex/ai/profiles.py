"""Versioned search settings for the two independently selected engines."""

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256


class EngineId(StrEnum):
    EX = "ex"
    EGAROUCID = "egaroucid"


class DifficultyId(StrEnum):
    VERY_EASY = "very_easy"
    EASY = "easy"
    NORMAL = "normal"
    HARD = "hard"
    VERY_HARD = "very_hard"
    MASTER = "master"


@dataclass(frozen=True, slots=True)
class EngineProfile:
    """Effective settings, with level interpreted by the chosen search mode."""

    engine_id: EngineId
    difficulty_id: DifficultyId
    profile_version: int
    budget_ms: int
    book_enabled: bool
    book_accuracy: int | None
    search_mode: str
    level: int | None
    engine_version: str

    @property
    def fingerprint(self) -> str:
        """Identify the effective settings, including overrides and version changes."""
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return sha256(payload.encode("ascii")).hexdigest()


EX_ENGINE_VERSION = "ex-v2"
EX_ENGINE_VERSIONS = frozenset(("ex-v1", EX_ENGINE_VERSION))

_EX_LIMITS = {
    DifficultyId.VERY_EASY: (100, 1),
    DifficultyId.EASY: (200, 2),
    DifficultyId.NORMAL: (400, 4),
    DifficultyId.HARD: (1200, 6),
    DifficultyId.VERY_HARD: (2400, 8),
    DifficultyId.MASTER: (6000, None),
}

_EGAROUCID_LIMITS = {
    DifficultyId.VERY_EASY: (100, 1, False),
    DifficultyId.EASY: (200, 3, False),
    DifficultyId.NORMAL: (400, 6, False),
    DifficultyId.HARD: (1200, 10, False),
    DifficultyId.VERY_HARD: (2400, 18, True),
    DifficultyId.MASTER: (3000, None, True),
}


def master_ms_options(engine_id: EngineId) -> tuple[int, int, int]:
    """Return the short, standard and long MASTER time limits in milliseconds."""
    if engine_id is EngineId.EGAROUCID:
        return 1000, _EGAROUCID_LIMITS[DifficultyId.MASTER][0], 10000
    return 3000, _EX_LIMITS[DifficultyId.MASTER][0], 10000


master_budget_options = master_ms_options


def resolve_profile(
    engine_id: EngineId | str, difficulty_id: DifficultyId | str
) -> EngineProfile:
    """Resolve an explicit engine and difficulty to the initial effective profile."""
    engine_id = EngineId(engine_id)
    difficulty_id = DifficultyId(difficulty_id)
    if engine_id is EngineId.EX:
        budget, depth = _EX_LIMITS[difficulty_id]
        return EngineProfile(
            engine_id, difficulty_id, 1, budget, False, None,
            "depth_capped" if depth is not None else "time_iterative",
            depth, EX_ENGINE_VERSION,
        )

    budget, level, book = _EGAROUCID_LIMITS[difficulty_id]
    return EngineProfile(
        engine_id, difficulty_id, 1, budget, book, 0 if book else None,
        "level_capped" if level is not None else "time_iterative",
        level, "0c1b84ef12829b68b6d178deb35e2630e7ab5a18",
    )
