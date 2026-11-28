"""Direct engine and difficulty controls shared by play and research."""

from collections.abc import Callable

import pygame

from reversi_ex.ai.profiles import (
    EX_ENGINE_VERSION, EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile, resolve_profile,
    supports_ex_experiment,
)

from .table_view import DIFFICULTY_LABELS, ENGINE_LABELS
from .widgets import Skin, distribute


def draw_profile_choices(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect, profile: EngineProfile,
    choose_engine: Callable[[EngineId], None], choose_difficulty: Callable[[DifficultyId], None],
    *, engine_enabled: Callable[[EngineId], bool] = lambda _: True, key_prefix: str = "",
    default_engine: EngineId | None = None,
) -> None:
    """Draw three rows of direct choices in the supplied area."""
    engines, first, second = distribute(area, 3, vertical=True)
    for engine, bounds in zip(EngineId, distribute(engines, 2)):
        label = ENGINE_LABELS[engine]
        if engine is default_engine:
            label += skin.language("（既定）", " (default)")
        skin.tab(surface, key_prefix + f"engine-{engine.value}", label, bounds,
                 lambda engine=engine: choose_engine(engine), selected=profile.engine_id is engine,
                 enabled=engine_enabled(engine))
    difficulty_bounds = (*distribute(first, 3), *distribute(second, 3))
    for difficulty, bounds in zip(DifficultyId, difficulty_bounds):
        budget = resolve_profile(profile.engine_id, difficulty).budget_ms
        name = DIFFICULTY_LABELS[difficulty]
        seconds = f"{budget / 1000:g}"
        description = skin.language(f"探索時間の上限は既定で{seconds}秒", f"Default search limit: {seconds} s")
        skin.button(surface, key_prefix + f"difficulty-{difficulty.value}", name, bounds,
                    lambda difficulty=difficulty: choose_difficulty(difficulty), selected=profile.difficulty_id is difficulty,
                    tooltip=description)


def profile_description(skin: Skin, profile: EngineProfile) -> str:
    t = skin.language
    if profile.engine_id is EngineId.EX:
        scope = t("EXは壁のある盤面、少数勝利、最大64×64の盤面に対応します。",
                  "EX supports walls, fewest-disc rules, and boards up to 64×64.")
        detail = (t("終盤の完全読みを試みます。", "Tries to solve suitable endgames.")
                  if profile.difficulty_id in (DifficultyId.VERY_HARD, DifficultyId.MASTER)
                  else t("難易度によって探索の深さや時間が変わります。", "Search depth and time vary by difficulty."))
    else:
        scope = t("Egaroucidは壁のない8×8の多数勝利で使えます。",
                  "Egaroucid requires a wall-free 8×8 board and most-disc rules.")
        detail = (t("定石を参照します。", "Uses its opening book.") if profile.book_enabled
                  else t("標準盤向けの専用評価を使います。", "Uses an evaluation tuned for standard boards."))
    budget = f"{profile.budget_ms / 1000:g}"
    limit = t(f"探索時間の上限は{budget}秒です。", f"Search limit: {budget} s.")
    return t("", " ").join((scope, detail, limit))


def ex_edition_label(skin: Skin, profile: EngineProfile) -> str:
    versions = {
        EX_ENGINE_VERSION: ("EX v3 参照", "EX v3 reference"),
        EX_EXPERIMENTAL_VERSION: ("EX v5 実験", "EX v5 trial"),
        EX_NATIVE_VERSION: ("EX v6 ネイティブ", "Native EX v6"),
    }
    label = skin.language(*versions.get(profile.engine_version, (profile.engine_version,) * 2))
    if profile.engine_version == resolve_profile(EngineId.EX, profile.difficulty_id).engine_version:
        label += skin.language("（既定）", " (default)")
    return label


def draw_ex_experiment(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect, profile: EngineProfile,
    change: Callable[[bool], None], *, key_prefix: str = "", choose_native: Callable[[], None] | None = None,
) -> None:
    if not supports_ex_experiment(profile):
        return
    t = skin.language
    version = profile.engine_version
    settings = [
        ("ex-standard", t("EX v3 参照", "v3 Reference"), lambda: change(False),
         version not in (EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION),
         t("比較に使う参照版", "Reference version for comparison")),
        ("ex-experiment", t("EX v5 実験", "EX v5 trial"), lambda: change(True), version == EX_EXPERIMENTAL_VERSION,
         t("学習評価と新しい探索を試す", "Try learned evaluation and new search")),
    ]
    if choose_native is not None:
        settings.append(("ex-native", t("EX v6 ネイティブ", "Native EX v6"), choose_native,
                         version == EX_NATIVE_VERSION,
                         t("中盤からC++で探索します。", "Searches from the midgame in C++.")))
    for (key, label, action, selected, tooltip), bounds in zip(settings, distribute(area, len(settings))):
        skin.button(surface, key_prefix + key, label, bounds, action, selected=selected, text_size=15, tooltip=tooltip)
