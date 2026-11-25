"""Versioned search settings for the two independently selected engines."""

import json
from dataclasses import asdict, dataclass, replace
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


# Semantics of the Python search used in 4fa622f. Backend, policy and evaluation
# asset are separate parts of the identity; old records omit the revision.
EX_PYTHON_SEARCH_REVISION = "ex-python-r1"
EX_PYTHON_POLICY = "ex-python-pvs"
EX_TRIAL_POLICY = "ex-python-v5-preset"

EX_ENGINE_VERSION = "ex-v3"
EX_EXPERIMENTAL_VERSION = "ex-v5-experiment"
EX_NATIVE_VERSION = "ex-v6-native"
EX_NATIVE_ASSET = "ex-v6-native-v3-1"
EX_PROFILE_VERSION = 2
EX_NATIVE_PROFILE_VERSION = 3
EX_GEOMETRY_WEIGHTS = "ex-v3-geometry-1"
EX_ENGINE_VERSIONS = frozenset(("ex-v1", "ex-v2", EX_ENGINE_VERSION, EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION))
_UPPER_EX_LEVELS = (DifficultyId.VERY_HARD, DifficultyId.MASTER)

_LEGACY_EX_LIMITS = {
    DifficultyId.VERY_EASY: (100, 1),
    DifficultyId.EASY: (200, 2),
    DifficultyId.NORMAL: (400, 4),
    DifficultyId.HARD: (1200, 6),
    DifficultyId.VERY_HARD: (2400, 8),
    DifficultyId.MASTER: (6000, None),
}
_EX_LIMITS = _LEGACY_EX_LIMITS | {DifficultyId.VERY_HARD: (2400, 12)}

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
        profile = EngineProfile(
            engine_id, difficulty_id, EX_PROFILE_VERSION, budget, False, None,
            "depth_capped" if depth is not None else "time_iterative",
            depth, EX_ENGINE_VERSION,
        )
        return set_native_ex(profile) if difficulty_id in _UPPER_EX_LEVELS else profile

    budget, level, book = _EGAROUCID_LIMITS[difficulty_id]
    return EngineProfile(
        engine_id, difficulty_id, 1, budget, book, 0 if book else None,
        "level_capped" if level is not None else "time_iterative",
        level, "0c1b84ef12829b68b6d178deb35e2630e7ab5a18",
    )


def legacy_ex_profile(
    difficulty_id: DifficultyId | str, *, engine_version: str = "ex-v1",
) -> EngineProfile:
    """Resolve defaults for saves created before EX profile version 2."""
    difficulty = DifficultyId(difficulty_id)
    if engine_version not in ("ex-v1", "ex-v2"):
        raise ValueError("A historical EX version is required.")
    budget, depth = _LEGACY_EX_LIMITS[difficulty]
    return EngineProfile(
        EngineId.EX, difficulty, 1, budget, False, None,
        "depth_capped" if depth is not None else "time_iterative", depth, engine_version,
    )


def upgrade_ex_profile(profile: EngineProfile) -> EngineProfile:
    """Migrate a known legacy preset and retain its saved time budget."""
    if (profile.engine_id is not EngineId.EX or profile.engine_version not in ("ex-v1", "ex-v2")
            or type(profile.budget_ms) is not int or profile.budget_ms <= 0):
        return profile
    old = legacy_ex_profile(profile.difficulty_id, engine_version=profile.engine_version)
    if replace(profile, budget_ms=old.budget_ms) != old:
        return profile
    return python_ex_profile(profile)


def ex_evaluation_version(profile: EngineProfile) -> int:
    if profile.engine_version == "ex-v1":
        return 1
    if profile.engine_version == EX_EXPERIMENTAL_VERSION:
        return 5
    if profile.engine_version in (EX_ENGINE_VERSION, EX_NATIVE_VERSION) and profile.difficulty_id in _UPPER_EX_LEVELS:
        return 3
    return 2


def supports_ex_experiment(profile: EngineProfile) -> bool:
    return (profile.engine_id is EngineId.EX and profile.difficulty_id in _UPPER_EX_LEVELS
            and profile.engine_version in (EX_ENGINE_VERSION, EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION))


def python_ex_profile(profile: EngineProfile) -> EngineProfile:
    """Recover the fixed compatibility profile with the caller's saved budget."""
    _, depth = _EX_LIMITS[profile.difficulty_id]
    return EngineProfile(
        EngineId.EX, profile.difficulty_id, EX_PROFILE_VERSION, profile.budget_ms, False, None,
        "depth_capped" if depth is not None else "time_iterative", depth, EX_ENGINE_VERSION,
    )


def set_ex_experiment(profile: EngineProfile, enabled: bool) -> EngineProfile:
    if not supports_ex_experiment(profile):
        return profile
    standard = python_ex_profile(profile)
    return replace(standard, engine_version=EX_EXPERIMENTAL_VERSION) if enabled else standard


def set_native_ex(profile: EngineProfile) -> EngineProfile:
    if not supports_ex_experiment(profile):
        return profile
    return replace(profile, engine_version=EX_NATIVE_VERSION, profile_version=EX_NATIVE_PROFILE_VERSION,
                   search_mode="time_iterative", level=None)


def ex_evaluation_asset(profile: EngineProfile) -> str | None:
    if profile.engine_version == EX_NATIVE_VERSION:
        return EX_NATIVE_ASSET
    version = ex_evaluation_version(profile)
    if version == 5:
        from .evaluation import verified_learned_asset

        try:
            return verified_learned_asset()
        except ValueError:
            return None
    return EX_GEOMETRY_WEIGHTS if version == 3 else "builtin"
