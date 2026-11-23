"""The 1280×800 match and study screens."""

from collections.abc import Callable
from typing import TYPE_CHECKING

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import MODE_DEFINITIONS, Cell, Color, Mode, Victory

from . import palette
from .board_view import board_preview, draw_board, square_name
from .table_view import (
    DIFFICULTY_LABELS, ENGINE_LABELS, SIDE, SIDE_LEFT, SIDE_RIGHT,
    color_label, draw_recent, draw_scores, evaluation_label, profile_label,
)
from .widgets import CANVAS_SIZE, panel

if TYPE_CHECKING:
    from .game import GameUI


def _shade(surface: pygame.Surface) -> None:
    shade = pygame.Surface(CANVAS_SIZE, pygame.SRCALPHA)
    shade.fill((5, 11, 21, 179))
    surface.blit(shade, (0, 0))


_MODE_LABELS = {
    Mode.NORMAL: ("通常", "Normal"),
    Mode.CORNER_WALLS: ("四隅壁", "Corner walls"),
    Mode.LEAST: ("少ない方が勝ち", "Least discs"),
    Mode.RIVER64: ("リバー", "River"),
    Mode.SANDBOX: ("サンドボックス", "Sandbox"),
    Mode.DUNGEON: ("ダンジョン", "Dungeon"),
}


def _victory_label(s, victory: Victory) -> str:
    if victory is Victory.LEAST:
        return s.language("石が少ない側の勝ち", "Fewest discs wins")
    return s.language("石が多い側の勝ち", "Most discs wins")


def draw_game(surface: pygame.Surface, game: "GameUI", pointer: tuple[int, int], now: int) -> None:
    skin = game.skin
    skin.begin(pointer)
    if game.in_editor:
        game.editor.draw(surface, pointer)
        if game.settings is not None:
            _draw_setup(surface, game)
        if game.picker is not None:
            _draw_picker(surface, game)
        return
    t = skin.language
    in_study = game.in_study
    view = game.display
    surface.fill(palette.BACKGROUND)
    pygame.draw.line(surface, palette.SEPARATOR, (0, 79), (1280, 79))
    pygame.draw.rect(surface, palette.ACCENT, (51, 26, 4, 30), border_radius=2)
    skin.text(surface, t("リバーシEX", "Reversi EX"), (66, 19), size=31, bold=True)
    topology = view.position.topology
    label = f"{topology.width}×{topology.height}"
    if not in_study:
        label = f"{t(*_MODE_LABELS[game.session.mode])} · {label}"
    skin.text(surface, label, (249, 34), size=16, color=palette.TEXT_MUTED, width=184)
    skin.button(surface, "match-tab", t("対局", "Match"), (440, 23, 110, 39), game.show_match, selected=not in_study)
    skin.button(surface, "study-tab", t("研究", "Study"), (560, 23, 110, 39), game.show_study, selected=in_study)
    skin.button(surface, "editor-tab", t("盤面を作る", "Create board"), (680, 23, 151, 39), game.open_editor)
    skin.button(surface, "load", t("読込", "Load"), (842, 23, 108, 39), game.load)
    skin.button(surface, "save", t("保存", "Save"), (959, 23, 108, 39), game.save)
    skin.button(surface, "new", t("新しい対局", "New match"), (1076, 23, 152, 39), game.open_setup, primary=True)

    draw_board(
        surface, skin, game.geometry, view.position, legal=game.markers,
        last=view.last, focus=game.board_focus if skin.focus == "board" else None,
        animation=game.animation if not in_study else None, now_ms=now,
    )
    panel(surface, SIDE)
    skin.text(surface, game.heading, (SIDE_LEFT, 112), size=25, bold=True, width=322)
    if not in_study:
        label = t("再開", "Resume") if game.paused else t("ポーズ", "Pause")
        skin.button(surface, "pause", label, (1091, 109, 115, 36), game.toggle_pause, enabled=view.result is None)
    draw_scores(surface, skin, view.position, active=game.active_color, black=game.owner(Cell.BLACK), white=game.owner(Cell.WHITE))
    if in_study:
        _draw_study(surface, game)
    else:
        _draw_match(surface, game)
    _draw_history(surface, game)

    if game.settings is not None:
        _draw_setup(surface, game)
    if game.picker is not None:
        _draw_picker(surface, game)


def _draw_match(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    view = game.display
    rule = _victory_label(s, view.position.victory)
    last = square_name(view.last) if view.last else "–"
    s.text(surface, rule, (SIDE_LEFT, 259), size=16, color=palette.TEXT_MUTED)
    s.text(surface, t(f"最終着手  {last}", f"Last move  {last}"), (SIDE_RIGHT, 259), size=16,
           color=palette.TEXT_MUTED, align="topright")
    s.paragraph(surface, game.match_status, pygame.Rect(SIDE_LEFT, 290, 462, 53), color=game.match_status_color)
    if game.session.can_retry_from_displayed:
        s.button(surface, "retry-trial", t("ここから試す", "Retry from here"), (SIDE_LEFT, 351, 228, 40),
                 game.retry_trial, primary=True)
    elif view.result is not None:
        s.button(surface, "rematch", t("同じ盤面で再戦", "Rematch"), (SIDE_LEFT, 351, 228, 40), game.rematch, primary=True)
    elif game.can_change_seats:
        s.button(surface, "edit-seats", t("対戦AIを変更", "Match AI settings"), (SIDE_LEFT, 351, 228, 40), game.open_seats)
    s.button(surface, "review", t("棋譜を研究で開く", "Open in study"), (978, 351, 229, 40), game.study_from_match)
    label = t("解析を閉じる", "Hide analysis") if game.analysis_config.visible else t("評価を見る", "Show analysis")
    s.button(surface, "analysis-visibility", label, (SIDE_LEFT, 398, 228, 37), game.toggle_analysis)
    if game.can_switch_failed_seat:
        s.button(surface, "seat-use-ex", t("EXへ変更して続ける", "Continue with EX"), (978, 398, 229, 37),
                 game.switch_failed_seat)
    if game.analysis_config.visible:
        _draw_analysis(surface, game, 448)
    else:
        moves = tuple(event for event in game.session.events if isinstance(event, MoveApplied))
        numbered = enumerate(moves, 1)
        draw_recent(surface, s, tuple((i, event.color, event.move.coordinate) for i, event in numbered)[-5:][::-1])
    s.button(surface, "edit-position", t("表示局面を編集", "Edit shown board"), (SIDE_LEFT, 674, 152, 33),
             game.edit_match_position)
    s.button(surface, "copy-position", t("表示局面をコピー", "Copy shown board"), (901, 674, 150, 33),
             game.copy_match_position)
    if game.can_restore_draft:
        s.button(surface, "restore-draft", t("原稿へ戻る", "Return to draft"), (1056, 674, 151, 33),
                 game.open_editor)
    elif game.session.mode is Mode.DUNGEON:
        s.button(surface, "regenerate", t("別seedで生成", "Generate new map"), (1056, 674, 151, 33),
                 game.regenerate_dungeon)


def _draw_study(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    s.text(surface, game.study_status, (SIDE_LEFT, 257), size=17, color=palette.TEXT_MUTED, width=462)
    game.research.draw(surface, s, pygame.Rect(SIDE_LEFT, 286, 462, 419))

def _draw_analysis(surface: pygame.Surface, game: "GameUI", y: int) -> None:
    s = game.skin
    t = s.language
    profile = game.analysis_config.profile
    s.button(surface, "analysis-profile", profile_label(profile), (SIDE_LEFT, y, 213, 36), game.open_analysis_profile)
    label = t("解析を停止", "Stop analysis") if game.analysis_pending else t("局面を解析", "Analyze position")
    s.button(surface, "analyze", label, (967, y, 143, 36), game.analyze_or_stop, primary=not game.analysis_pending)
    if profile.engine_id is EngineId.EGAROUCID:
        s.button(surface, "analysis-use-ex", t("EXに変更", "Use EX"), (1119, y, 88, 36), game.switch_analysis_to_ex)
    pygame.draw.line(surface, palette.SEPARATOR, (SIDE_LEFT, y + 48), (SIDE_RIGHT, y + 48))

    reply = game.analysis_reply
    result = reply.result if reply is not None else None
    if result is None or result.value_kind == "uncomputed":
        s.paragraph(surface, game.analysis_status, pygame.Rect(SIDE_LEFT, y + 56, 462, 70),
                    color=palette.NOTICE if reply is not None else palette.TEXT_MUTED)
        return

    perspective = color_label(s, result.perspective)
    score = evaluation_label(s, result, result.score)
    s.text(surface, t(f"{perspective}視点  {score}", f"{perspective} view  {score}"), (SIDE_LEFT, y + 55),
           size=19, bold=True, width=462)
    s.text(surface, game.analysis_status, (SIDE_LEFT, y + 83), size=15, color=palette.TEXT_MUTED, width=462)
    for index, candidate in enumerate(result.candidates[:3]):
        x = SIDE_LEFT + index * 155
        selected = game.preview == candidate.move
        coordinate = square_name(candidate.move)
        points = f"{coordinate}   {candidate.score:+d}"
        s.button(surface, f"candidate-{index}", points, (x, y + 110, 146, 38),
                 lambda move=candidate.move: game.choose_candidate(move), enabled=game.in_study, selected=selected)
        if candidate.pv:
            pv = "  ".join(square_name(move) for move in candidate.pv[:3])
            s.text(surface, pv, (x + 5, y + 154), size=14, color=palette.TEXT_MUTED, width=140)
    if not game.in_study and result.candidates:
        s.text(surface, t("研究で候補を試せます", "Try these candidates in study"), (SIDE_LEFT, y + 184),
               size=15, color=palette.TEXT_MUTED)


def _draw_history(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    panel(surface, (51, 729, 1177, 51))
    s.text(surface, t("棋譜", "HISTORY"), (67, 742), size=18, bold=True)
    s.text(surface, game.history_position, (129, 741), size=18, color=palette.TEXT_MUTED, width=145)
    for index, (label, action, enabled) in enumerate((
        (t("最初", "First"), game.history_first, game.can_history_back),
        (t("前", "Previous"), game.history_previous, game.can_history_back),
        (t("次", "Next"), game.history_next, game.can_history_forward),
        (t("最新", "Latest"), game.history_latest, game.can_history_forward),
    )):
        s.button(surface, f"history-{index}", label, (278 + 101 * index, 736, 92, 37), action, enabled=enabled)
    hint = game.notice or t("矢印キーと Enter で着手  ·  Esc でポーズ", "Arrows and Enter to play  ·  Esc to pause")
    s.text(surface, hint, (SIDE_RIGHT, 742), align="topright", size=16,
           color=palette.NOTICE if game.notice else palette.TEXT_DIM, width=507)


def _draw_setup(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    dialog = game.settings
    _shade(surface)
    s.buttons.clear()
    panel(surface, (212, 89, 856, 622))
    title = t("対戦AIを変更", "Match AI settings") if dialog.live else t("新しい対局", "New match")
    s.text(surface, title, (241, 111), size=30, bold=True)
    s.button(surface, "close-setup", t("閉じる", "Close"), (934, 111, 104, 39), game.close_dialog)
    derived = dialog.trial or dialog.study_origin
    if derived is not None:
        position = derived.position
        size = position.topology.width, position.topology.height
        s.text(surface, f"{size[0]}×{size[1]} · {_victory_label(s, position.victory)}",
               (241, 179), size=20, color=palette.TEXT_MUTED)
        surface.blit(board_preview(position, (344, 194)), (694, 218))
    elif not dialog.live:
        _draw_board_setup(surface, game)
    for index, color in enumerate((Cell.BLACK, Cell.WHITE)):
        x = 240 + index * 408
        seat = dialog.choices.seat(color)
        panel(surface, (x, 430, 390, 109), color=palette.BACKGROUND)
        s.text(surface, color_label(s, color), (x + 15, 443), size=21, bold=True)
        if not dialog.live:
            s.button(surface, f"human-{color}", t("人間", "Human"), (x + 192, 442, 89, 35),
                     lambda color=color: game.choose_owner(color, ai=False), selected=seat is None)
            s.button(surface, f"ai-{color}", "AI", (x + 288, 442, 85, 35),
                     lambda color=color: game.choose_owner(color, ai=True), selected=seat is not None)
        if seat is not None:
            s.button(surface, f"profile-{color}", profile_label(seat.profile), (x + 14, 486, 217, 38),
                     lambda color=color: game.open_seat_profile(color))
            s.text(surface, f"{seat.profile.budget_ms} ms", (x + 244, 495), size=17, color=palette.TEXT_MUTED)
        elif dialog.live:
            s.text(surface, t("人間", "Human"), (x + 16, 495), size=18, color=palette.TEXT_MUTED)
    if not dialog.live and derived is None:
        s.button(surface, "defaults", t("初期値に戻す", "Reset defaults"), (240, 643, 164, 42), game.reset_setup)
    for index, (color, reason) in enumerate((dialog.issues or {}).items()):
        s.text(surface, f"{color_label(s, color)} · {reason}", (240, 554 + 24 * index),
               size=17, color=palette.NOTICE, width=795)
    if game.notice and not dialog.issues:
        s.paragraph(surface, game.notice, pygame.Rect(240, 554, 798, 68), color=palette.NOTICE)
    if dialog.issues:
        s.button(surface, "setup-use-ex", t("EXに変更して開始", "Start with EX"), (595, 643, 214, 42),
                 game.switch_setup_to_ex, primary=True)
    if dialog.live:
        label = t("適用", "Apply")
    elif game.generating:
        label = t("ダンジョンを生成中…", "Generating dungeon…")
    elif derived is None and game.setup_mode is Mode.SANDBOX:
        label = t("盤面を作る", "Create board")
    else:
        label = t("対局を始める", "Start match")
    s.button(surface, "confirm-setup", label, (824, 643, 214, 42), game.confirm_setup,
             primary=not dialog.issues, enabled=not game.generating)


def _draw_board_setup(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    setup = game.setup
    definition = MODE_DEFINITIONS[setup.mode]
    for index, mode in enumerate(Mode):
        s.button(surface, f"mode-{mode.value}", t(*_MODE_LABELS[mode]), (240 + index * 134, 168, 128, 41),
                 lambda mode=mode: game.select_mode(mode), selected=setup.mode is mode)
    for index, (key, name, value, minimum, maximum) in enumerate(zip(
        ("width", "height"), (t("幅", "Width"), t("高さ", "Height")),
        (setup.width, setup.height), definition.min_size, definition.max_size,
    )):
        y = 229 + 51 * index
        s.text(surface, f"{name}   {value}", (253, y + 7), size=19, bold=True)
        if minimum == maximum:
            s.text(surface, t("固定", "Fixed"), (392, y + 8), size=16, color=palette.TEXT_MUTED)
            continue
        for offset, suffix, label in ((-1, "dec", "−"), (1, "inc", "+")):
            size = (setup.width + offset, setup.height) if index == 0 else (setup.width, setup.height + offset)
            s.button(surface, f"{key}-{suffix}", label, (379 + (offset + 1) * 25, y, 45, 36),
                     lambda size=size: game.change_dimensions(*size), enabled=minimum <= value + offset <= maximum)
        s.text(surface, f"{minimum}–{maximum}", (490, y + 8), size=16, color=palette.TEXT_MUTED)
    for index, victory in enumerate(definition.victory_conditions):
        label = _victory_label(s, victory)
        if len(definition.victory_conditions) == 1:
            s.text(surface, label, (253, 346), size=18, color=palette.TEXT_MUTED)
        else:
            s.button(surface, f"victory-{victory.value}", label, (250 + 211 * index, 334, 202, 39),
                     lambda victory=victory: game.select_victory(victory), selected=setup.victory is victory)
    preview_area = pygame.Rect(694, 218, 344, 194)
    if (position := game.setup_position) is not None:
        surface.blit(board_preview(position, preview_area.size), preview_area)
    else:
        panel(surface, preview_area, color=palette.BACKGROUND)
        s.text(surface, t("開始時に新しい地形を生成", "New terrain is generated at start"),
               preview_area.center, align="center", size=17, color=palette.TEXT_MUTED)


def _draw_picker(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    profile, apply = game.picker
    _shade(surface)
    s.buttons.clear()
    panel(surface, (356, 185, 568, 430))
    s.text(surface, t("エンジンと難易度", "Engine and difficulty"), (385, 211), size=27, bold=True)
    s.button(surface, "close-picker", t("戻る", "Back"), (805, 207, 88, 37), game.close_dialog)
    for index, engine in enumerate(EngineId):
        s.button(surface, f"engine-{engine.value}", ENGINE_LABELS[engine], (385 + index * 254, 273, 245, 43),
                 lambda engine=engine: game.pick_engine(engine), selected=profile.engine_id is engine)
    for index, difficulty in enumerate(DifficultyId):
        x, y = 385 + index % 3 * 172, 337 + index // 3 * 48
        s.button(surface, f"difficulty-{difficulty.value}", DIFFICULTY_LABELS[difficulty], (x, y, 158, 40),
                 lambda difficulty=difficulty: game.pick_difficulty(difficulty), selected=profile.difficulty_id is difficulty)
    warning = game.profile_warning(profile)
    if warning:
        s.paragraph(surface, warning, pygame.Rect(385, 438, 510, 64), color=palette.NOTICE)
    label = t("この設定を選ぶ", "Use this profile")
    s.button(surface, "choose-profile", label, (683, 551, 211, 41), lambda: game.apply_profile(profile, apply), primary=True)
