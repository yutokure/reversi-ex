"""The 1280×800 match and study screens."""

from collections.abc import Callable
from typing import TYPE_CHECKING

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import Cell, Color

from . import palette
from .board_view import draw_board, square_name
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


def draw_game(surface: pygame.Surface, game: "GameUI", pointer: tuple[int, int], now: int) -> None:
    skin = game.skin
    skin.begin(pointer)
    t = skin.language
    in_study = game.in_study
    view = game.display
    surface.fill(palette.BACKGROUND)
    pygame.draw.line(surface, palette.SEPARATOR, (0, 79), (1280, 79))
    pygame.draw.rect(surface, palette.ACCENT, (51, 26, 4, 30), border_radius=2)
    skin.text(surface, t("リバーシEX", "Reversi EX"), (66, 19), size=31, bold=True)
    skin.text(surface, t("標準 8×8", "STANDARD 8×8"), (280, 34), size=16, color=palette.TEXT_MUTED)
    skin.button(surface, "match-tab", t("対局", "Match"), (440, 23, 110, 39), game.show_match, selected=not in_study)
    skin.button(surface, "study-tab", t("研究", "Study"), (560, 23, 110, 39), game.show_study, selected=in_study)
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
    rule = t("石が多い側の勝ち", "Most discs wins")
    last = square_name(view.last) if view.last else "–"
    s.text(surface, rule, (SIDE_LEFT, 259), size=16, color=palette.TEXT_MUTED)
    s.text(surface, t(f"最終着手  {last}", f"Last move  {last}"), (SIDE_RIGHT, 259), size=16,
           color=palette.TEXT_MUTED, align="topright")
    s.paragraph(surface, game.match_status, pygame.Rect(SIDE_LEFT, 290, 462, 53), color=game.match_status_color)
    if view.result is not None:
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


def _draw_study(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    s.text(surface, game.study_status, (SIDE_LEFT, 257), size=17, color=palette.TEXT_MUTED, width=462)
    _draw_analysis(surface, game, 286)
    s.button(surface, "create-branch", t("この候補で枝を作る", "Keep as branch"), (SIDE_LEFT, 532, 228, 38),
             game.create_branch, primary=True, enabled=game.preview is not None)
    s.button(surface, "clear-preview", t("プレビューを解除", "Clear preview"), (978, 532, 229, 38),
             game.clear_preview, enabled=game.preview is not None)
    s.button(surface, "mainline", t("本譜へ戻る", "Return to main line"), (SIDE_LEFT, 581, 228, 38), game.return_to_mainline)
    s.text(surface, game.branch_summary, (SIDE_RIGHT, 591), size=17, align="topright", color=palette.TEXT_MUTED)
    for index, node in enumerate(game.branch_page):
        x = SIDE_LEFT + index * 93
        s.button(surface, f"branch-{node.node_id}", f"{node.node_id} · {square_name(node.move)}", (x, 635, 84, 37),
                 lambda node_id=node.node_id: game.select_study_node(node_id),
                 selected=node.node_id == game.study.selected_node.node_id)
    if game.has_more_branches:
        s.button(surface, "more-branches", t("次の枝", "More"), (1116, 635, 90, 37), game.next_branches)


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
    panel(surface, (329, 153, 622, 494))
    title = t("対戦AIを変更", "Match AI settings") if dialog.live else t("新しい対局", "New match")
    s.text(surface, title, (363, 179), size=30, bold=True)
    caption = t("標準 8×8  ·  多数勝利", "Standard 8×8  ·  Most discs wins")
    s.text(surface, caption, (365, 230), size=17, color=palette.TEXT_MUTED)
    s.button(surface, "close-setup", t("閉じる", "Close"), (816, 180, 99, 39), game.close_dialog)
    for index, color in enumerate((Cell.BLACK, Cell.WHITE)):
        y = 281 + index * 108
        seat = dialog.choices.seat(color)
        panel(surface, (361, y, 558, 94), color=palette.BACKGROUND)
        s.text(surface, color_label(s, color), (379, y + 14), size=21, bold=True)
        s.text(surface, t("担当", "Seat"), (379, y + 54), size=15, color=palette.TEXT_MUTED)
        if not dialog.live:
            s.button(surface, f"human-{color}", t("人間", "Human"), (455, y + 15, 88, 37),
                     lambda color=color: game.choose_owner(color, ai=False), selected=seat is None)
            s.button(surface, f"ai-{color}", "AI", (553, y + 15, 70, 37),
                     lambda color=color: game.choose_owner(color, ai=True), selected=seat is not None)
        if seat is not None:
            s.button(surface, f"profile-{color}", profile_label(seat.profile), (648, y + 15, 251, 40),
                     lambda color=color: game.open_seat_profile(color))
            s.text(surface, t(f"探索予算  {seat.profile.budget_ms} ms", f"Search budget  {seat.profile.budget_ms} ms"),
                   (652, y + 63), size=14, color=palette.TEXT_MUTED)
        elif dialog.live:
            s.text(surface, t("人間", "Human"), (455, y + 20), size=18, color=palette.TEXT_MUTED)
    if not dialog.live:
        s.button(surface, "defaults", t("初期値に戻す", "Reset defaults"), (362, 579, 164, 42), game.reset_setup)
    label = t("適用", "Apply") if dialog.live else t("対局を始める", "Start match")
    s.button(surface, "confirm-setup", label, (704, 579, 214, 42), game.confirm_setup, primary=True)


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
