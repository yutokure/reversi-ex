"""Direct engine and difficulty controls shared by play and research."""

from collections.abc import Callable

import pygame

from reversi_ex.ai.profiles import (
    EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile, resolve_profile,
    supports_ex_experiment,
)

from .table_view import DIFFICULTY_LABELS, ENGINE_LABELS
from .widgets import Skin, distribute


def draw_profile_choices(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect, profile: EngineProfile,
    choose_engine: Callable[[EngineId], None], choose_difficulty: Callable[[DifficultyId], None],
    *, engine_enabled: Callable[[EngineId], bool] = lambda _: True, key_prefix: str = "",
) -> None:
    """Draw three rows of direct choices in the supplied area."""
    engines, first, second = distribute(area, 3, vertical=True)
    for engine, bounds in zip(EngineId, distribute(engines, 2)):
        skin.tab(surface, key_prefix + f"engine-{engine.value}", ENGINE_LABELS[engine], bounds,
                 lambda engine=engine: choose_engine(engine), selected=profile.engine_id is engine,
                 enabled=engine_enabled(engine))
    difficulty_bounds = (*distribute(first, 3), *distribute(second, 3))
    for difficulty, bounds in zip(DifficultyId, difficulty_bounds):
        budget = resolve_profile(profile.engine_id, difficulty).budget_ms
        name = DIFFICULTY_LABELS[difficulty]
        description = skin.language(f"{name} · 既定 {budget} ms", f"{name} · default {budget} ms")
        skin.button(surface, key_prefix + f"difficulty-{difficulty.value}", name, bounds,
                    lambda difficulty=difficulty: choose_difficulty(difficulty), selected=profile.difficulty_id is difficulty,
                    tooltip=description)


def profile_description(skin: Skin, profile: EngineProfile) -> str:
    t = skin.language
    if profile.engine_id is EngineId.EX:
        scope = t("EXは壁・少数勝利・最大64×64の盤面に対応。", "EX supports walls, fewest-disc rules and boards up to 64×64.")
        detail = (t("終盤の完全読みを試みます。", "Tries to solve suitable endgames.")
                  if profile.difficulty_id in (DifficultyId.VERY_HARD, DifficultyId.MASTER)
                  else t("難易度に応じて先の手を読みます。", "Looks ahead according to the selected difficulty."))
    else:
        scope = t("Egaroucidは壁なし・多数勝利の8×8専用。", "Egaroucid specializes in wall-free 8×8 under most-disc rules.")
        detail = (t("定石を参照します。", "Uses its opening book.") if profile.book_enabled
                  else t("標準盤向けの専用評価を使います。", "Uses an evaluation tuned for standard boards."))
    budget = f"{profile.budget_ms / 1000:g}"
    return f"{scope} {detail} " + t(f"思考上限 {budget}秒。", f"Time limit {budget}s.")


def draw_ex_experiment(
    surface: pygame.Surface, skin: Skin, area: pygame.Rect, profile: EngineProfile,
    change: Callable[[bool], None], *, key_prefix: str = "", choose_native: Callable[[], None] | None = None,
) -> None:
    if not supports_ex_experiment(profile):
        return
    t = skin.language
    version = profile.engine_version
    settings = [
        ("ex-standard", t("EX v3 参照", "EX v3 reference"), lambda: change(False),
         version not in (EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION), None),
        ("ex-experiment", t("EX v5 実験", "EX v5 trial"), lambda: change(True), version == EX_EXPERIMENTAL_VERSION,
         t("学習評価と新しい探索を試す", "Try learned evaluation and new search")),
    ]
    if choose_native is not None:
        settings.append(("ex-native", t("EX v6 ネイティブ", "Native EX v6"), choose_native,
                         version == EX_NATIVE_VERSION,
                         t("中盤からC++で探索します。", "Searches from the midgame in C++.")))
    for (key, label, action, selected, tooltip), bounds in zip(settings, distribute(area, len(settings))):
        skin.button(surface, key_prefix + key, label, bounds, action, selected=selected, text_size=15, tooltip=tooltip)
