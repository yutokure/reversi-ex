"""The 1280×800 match and study screens."""

from typing import TYPE_CHECKING

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, master_ms_options
from reversi_ex.analysis.series import candidate_evaluation, score_for
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import MODE_DEFINITIONS, Cell, Color, Mode, Victory
from reversi_ex.storage.view_preferences import MotionMode

from . import palette
from .board_view import board_preview, draw_board, draw_minimap, square_name
from .editor import legacy_board_format_note
from .profile_controls import draw_ex_experiment, draw_profile_choices, profile_description
from .table_view import (
    SIDE, SIDE_LEFT, SIDE_RIGHT,
    color_label, draw_compact_scores, draw_recent, draw_scores, evaluation_label, outcome_label, profile_label,
)
from .widgets import dialog_panel, distribute, panel, split_layout

if TYPE_CHECKING:
    from .game import GameUI


_MODE_LABELS = {
    Mode.NORMAL: ("通常", "Normal"),
    Mode.CORNER_WALLS: ("四隅壁", "Corner walls"),
    Mode.LEAST: ("少ない方が勝ち", "Least discs"),
    Mode.RIVER64: ("リバー", "River"),
    Mode.SANDBOX: ("サンドボックス", "Sandbox"),
    Mode.DUNGEON: ("ダンジョン", "Dungeon"),
}

_MODE_DESCRIPTIONS = {
    Mode.NORMAL: ("壁のない盤面で対局します。", "Play on a board with no walls."),
    Mode.CORNER_WALLS: ("四隅が壁になり、着手や反転の列を遮ります。", "Corner walls block moves and flips."),
    Mode.LEAST: ("終局時に石が少ない側が勝ちます。", "The player with fewer discs at the end wins."),
    Mode.RIVER64: ("中央8行だけが打てます。", "Play in the middle eight rows."),
    Mode.SANDBOX: ("石や壁を自由に配置して作った盤面を試せます。", "Design a board, then test it."),
    Mode.DUNGEON: ("壁のある地形を対局開始時に生成します。", "Generate terrain at match start."),
}

_MODE_TAB_LABELS = _MODE_LABELS | {
    Mode.CORNER_WALLS: ("四隅壁", "Walls"),
    Mode.LEAST: ("少数勝利", "Fewest"),
    Mode.SANDBOX: ("自由盤面", "Sandbox"),
}


def _victory_label(s, victory: Victory) -> str:
    if victory is Victory.LEAST:
        return s.language("石が少ない側の勝ち", "Fewest discs wins")
    return s.language("石が多い側の勝ち", "Most discs wins")


def draw_game(surface: pygame.Surface, game: "GameUI", pointer: tuple[int, int], now: int) -> None:
    skin = game.skin
    if game.in_home:
        _draw_workspace_dialogs(surface, game)
        return
    skin.begin(pointer)
    if game.in_editor:
        game.editor.draw(surface, pointer, finish=False)
        _draw_workspace_dialogs(surface, game)
        return
    t = skin.language
    in_study = game.in_study
    view = game.display
    surface.fill(palette.BACKGROUND)
    pygame.draw.line(surface, palette.SEPARATOR, (0, 79), (1280, 79))
    pygame.draw.rect(surface, palette.ACCENT, (51, 19, 4, 42), border_radius=2)
    skin.text(surface, t("リバーシEX", "Reversi EX"), (64, 13), size=23, bold=True, width=238)
    topology = view.position.topology
    label = f"{topology.width}×{topology.height}"
    if not in_study:
        label = f"{t(*_MODE_LABELS[game.session.mode])} · {label}"
    skin.text(surface, label, (64, 54), size=13, color=palette.TEXT_MUTED, width=238)
    keys = (
        ("home", t("ホーム", "Home"), game.show_home),
        ("match-tab", t("対局", "Match"), game.show_match),
        ("study-tab", t("研究", "Study"), game.show_study),
        ("editor-tab", t("盤面作成", "Editor"), game.open_editor),
        ("load", t("読込", "Load"), game.load),
        ("save", t("保存", "Save"), game.save),
        ("preferences", t("設定", "Settings"), game.open_preferences),
    )
    navigation, settings_button = split_layout((310, 20, 747, 44), 604, gap=7)
    toolbar = (*distribute(navigation, len(keys) - 1, gap=7), settings_button)
    for (key, text, action), bounds in zip(keys, toolbar):
        if key in ("match-tab", "study-tab"):
            skin.tab(surface, key, text, bounds, action, selected=in_study == (key == "study-tab"), text_size=14)
        else:
            skin.button(surface, key, text, bounds, action, text_size=15)
    skin.button(surface, "new", t("新しい対局", "New match"), (1066, 20, 162, 44), game.open_setup,
                primary=True, text_size=14)

    animation = game.animation_for_display(now)
    draw_board(
        surface, skin, game.geometry, view.position, legal=game.markers,
        last=view.last, focus=game.board_focus if skin.focus == "board" else None,
        animation=animation if animation is not None and not animation.reduced else None, now_ms=now,
        pointer=(-1, -1) if any((game.settings, game.picker, game.match_study_dialog, game.legacy_export,
                                 game.dungeon_details_open, game.preferences_open)) else pointer,
    )
    if in_study:
        game.research.draw_candidate_overlay(surface, skin, game.geometry)
    _draw_camera_controls(surface, game)
    if game.info_open:
        panel(surface, SIDE)
        if in_study:
            heading = t("局面研究", "Study")
        elif not game.session.at_latest:
            heading = t("棋譜を閲覧中", "Move history")
        elif game.can_restore_draft and view.result is None:
            heading = t("試遊", "Play test")
        else:
            heading = game.heading
        skin.text(surface, heading, (SIDE_LEFT, 111), size=18, bold=True, width=224)
        skin.button(surface, "show-info", t("隠す", "Hide"), (980, 109, 104, 36), game.toggle_info,
                    text_size=15, tooltip=t("情報パネルを隠す", "Hide the info panel"))
        if not in_study:
            _draw_pause(surface, game, (1091, 109, 115, 36))
        draw_scores(surface, skin, view.position, active=game.active_color,
                    black=game.owner(Cell.BLACK), white=game.owner(Cell.WHITE))
        if in_study:
            _draw_study(surface, game)
        else:
            _draw_match(surface, game)
    else:
        _draw_compact_info(surface, game)
    _draw_history(surface, game)
    _draw_workspace_dialogs(surface, game)


def _draw_workspace_dialogs(surface: pygame.Surface, game: "GameUI") -> None:
    if game.settings is not None:
        _draw_setup(surface, game)
    if game.picker is not None:
        _draw_picker(surface, game)
    if game.legacy_export is not None:
        _draw_legacy_export(surface, game)
    if game.dungeon_details_open and game.dungeon_trace is not None:
        _draw_dungeon_details(surface, game)
    if game.preferences_open:
        _draw_preferences(surface, game)


def _draw_camera_controls(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    view = game.display
    camera = game.camera
    draw_minimap(surface, camera, view.position, game.minimap_area, last=view.last)
    for index, (key, label, action, enabled, detail) in enumerate((
        ("board-fit", t("全体", "Fit"), camera.fit, True, t("盤面全体を表示", "Fit the board")),
        ("board-center", t("中央", "Center"), camera.center, True, None),
        ("board-last", t("最終手", "Last"), lambda: camera.show_last(view.last), view.last is not None,
         t("最終着手を表示", "Show the last move")),
    )):
        s.button(surface, key, label, (133 + index * 116, 688, 108, 34), action,
                 enabled=enabled, text_size=14, tooltip=detail)
    key = pygame.key.name(game.key_for("legal_move")).upper()
    hint = (t(f"ホイールで拡大 · {key} 合法手", f"Zoom · {key}: legal")
            if game.info_open else t(f"ホイールで拡大 · {key}で合法手", f"Wheel to zoom · {key}: legal moves"))
    s.text(surface, hint, (483, 699), size=13, color=palette.TEXT_MUTED, width=229 if game.info_open else 460)


def _draw_pause(surface: pygame.Surface, game: "GameUI", bounds: tuple[int, int, int, int]) -> None:
    s = game.skin
    t = s.language
    label = t("再開", "Resume") if game.paused else t("ポーズ", "Pause")
    s.button(surface, "pause", label, bounds, game.toggle_pause, enabled=game.display.result is None, text_size=15)


def _draw_compact_info(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    view = game.display
    panel(surface, (51, 91, 1177, 59))
    detail = ""
    if view.result is not None:
        winner = view.result.winner
        color = color_label(s, winner) if winner is not None else ""
        heading = t(f"{color}の勝ち", f"{color} wins") if winner is not None else t("引き分け", "Draw")
        if not game.in_study and game.session.reward is not None:
            detail = f"EXP +{game.session.reward.exp}"
    elif game.in_study:
        heading = t("PVプレビュー", "PV preview") if game.preview is not None else t("局面研究", "Study")
    elif game.paused:
        heading = t("一時停止中", "Paused")
    elif not game.session.at_latest:
        heading = t("棋譜を閲覧中", "Move history")
    else:
        color = color_label(s, view.position.side_to_move)
        seat = game.session.settings.seat(view.position.side_to_move)
        if game.can_switch_failed_seat:
            heading = t("対戦AIを確認", "AI unavailable")
        elif seat is not None and game.animation is None:
            heading = t(f"{color}が思考中", f"{color} thinking")
        else:
            heading = t(f"{color}の手番", f"{color} turn")
        if seat is not None:
            detail = game.owner(view.position.side_to_move)
        elif game.can_restore_draft:
            detail = t("試遊", "Play test")
    s.text(surface, heading, (68, 110 if detail else 120), size=16, bold=True, align="midleft", width=246)
    if detail:
        s.text(surface, detail, (68, 133), size=12, color=palette.TEXT_MUTED, align="midleft", width=246)
    draw_compact_scores(surface, s, view.position, game.active_color)
    last = square_name(view.last) if view.last is not None else "–"
    rule = t("少数勝利", "Fewest discs") if view.position.victory is Victory.LEAST else t("多数勝利", "Most discs")
    s.text(surface, t(f"最終手 {last}", f"Last: {last}"), (635, 98), size=13, color=palette.TEXT_MUTED, width=163)
    s.text(surface, rule, (635, 122), size=13, color=palette.TEXT_MUTED, width=163)
    if not game.in_study:
        if game.paused and view.result is None:
            s.button(surface, "pause-preferences", t("設定", "Settings"), (807, 102, 131, 36), game.open_preferences,
                     text_size=14)
        else:
            s.button(surface, "review", t("棋譜を研究", "Study"), (807, 102, 131, 36), game.study_from_match, text_size=15)
        if view.result is None:
            _draw_pause(surface, game, (946, 102, 118, 36))
        else:
            s.button(surface, "rematch", t("再戦", "Rematch"), (946, 102, 118, 36), game.rematch,
                     primary=True, text_size=13)
    s.button(surface, "show-info", t("情報を表示", "Show info"), (1073, 102, 139, 36), game.toggle_info,
             text_size=14)


def _draw_match(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    view = game.display
    rule = _victory_label(s, view.position.victory)
    last = square_name(view.last) if view.last is not None else "–"
    s.text(surface, rule, (SIDE_LEFT, 259), size=16, color=palette.TEXT_MUTED)
    s.text(surface, t(f"最終着手  {last}", f"Last move  {last}"), (SIDE_RIGHT, 259), size=16,
           color=palette.TEXT_MUTED, align="topright")
    s.paragraph(surface, game.match_status, pygame.Rect(SIDE_LEFT, 290, 315 if game.paused else 462, 53),
                size=15, color=game.match_status_color)
    if game.paused:
        s.button(surface, "pause-preferences", t("設定", "Settings"), (1071, 288, 136, 38), game.open_preferences)
    if game.session.can_retry_from_displayed:
        s.button(surface, "retry-trial", t("ここから試す", "Retry from here"), (SIDE_LEFT, 351, 228, 40),
                 game.retry_trial, primary=True)
    elif view.result is not None:
        s.button(surface, "rematch", t("同じ盤面で再戦", "Rematch"), (SIDE_LEFT, 351, 228, 40), game.rematch, primary=True)
    elif game.can_change_seats:
        s.button(surface, "edit-seats", t("対戦AIを変更", "Match AI"), (SIDE_LEFT, 351, 228, 40), game.open_seats)
    s.button(surface, "review", t("棋譜を研究で開く", "Open in study"), (978, 351, 229, 40), game.study_from_match)
    label = t("解析を閉じる", "Hide analysis") if game.analysis_config.visible else t("評価を見る", "Show analysis")
    controls = distribute((SIDE_LEFT, 398, 463, 40), 3)
    s.tab(surface, "match-record", t("棋譜", "Moves"), controls[0],
          lambda: _show_match_record(game), selected=not game.match_tools_open and not game.analysis_config.visible)
    s.tab(surface, "analysis-visibility", t("解析", "Analysis"), controls[1],
          lambda: _show_match_analysis(game), selected=not game.match_tools_open and game.analysis_config.visible,
          tooltip=label)
    s.tab(surface, "match-tools", t("操作", "Tools"), controls[2],
          lambda: setattr(game, "match_tools_open", True), selected=game.match_tools_open)
    if game.match_tools_open:
        _draw_match_tools(surface, game)
    elif game.analysis_config.visible:
        _draw_analysis(surface, game, 459)
    else:
        moves = tuple(event for event in game.session.events if isinstance(event, MoveApplied))
        numbered = enumerate(moves, 1)
        draw_recent(surface, s, tuple((i, event.color, event.move.coordinate) for i, event in numbered)[-5:][::-1])
    if game.can_switch_failed_seat:
        s.button(surface, "seat-use-ex", t("EXへ変更して続ける", "Continue with EX"), (SIDE_LEFT, 671, 220, 40),
                 game.switch_failed_seat)
    if view.result is not None:
        s.button(surface, "result-setup", t("条件を変える", "Match settings"), (980, 671, 227, 40), game.open_setup)


def _show_match_record(game: "GameUI") -> None:
    if game.analysis_config.visible:
        game.toggle_analysis()
    game.match_tools_open = False


def _show_match_analysis(game: "GameUI") -> None:
    if game.match_tools_open:
        game.match_tools_open = False
        if game.analysis_config.visible:
            return
    game.toggle_analysis()


def _draw_match_tools(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    controls = [
        ("edit-position", t("局面を編集", "Edit board"), game.edit_match_position),
        ("copy-position", t("盤面をコピー", "Copy board"), game.copy_match_position),
        ("export-position", t("旧EX書出", "Export EX text"), game.open_legacy_export),
    ]
    if game.can_restore_draft:
        controls.append(("restore-draft", t("原稿へ戻る", "Back to draft"), game.open_editor))
    elif game.session.mode is Mode.DUNGEON:
        controls.append(("regenerate", t("別seedで生成", "New map"), game.regenerate_dungeon))
        if game.dungeon_trace is not None:
            controls.append(("dungeon-match-details", t("生成の詳細", "Map details"), game.open_dungeon_details))
    rows = distribute((SIDE_LEFT, 461, 463, 160), 3, vertical=True)
    for (key, label, action), bounds in zip(controls, (column for row in rows for column in distribute(row, 2))):
        s.button(surface, key, label, bounds, action)


def _draw_dungeon_details(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    trace = game.dungeon_trace
    dialog_panel(surface, s, (219, 100, 842, 584))
    s.text(surface, t("ダンジョンの生成記録", "Dungeon generation"), (249, 127), size=26, bold=True, width=649)
    s.button(surface, "dungeon-details-close", t("閉じる", "Close"), (916, 123, 113, 42), game.close_dungeon_details)
    s.text(surface, f"Seed {trace.seed}  ·  {trace.generator_id or '–'}", (249, 182), size=20, width=780)
    if trace.failure_reason is not None:
        reason = trace.failure_reason.value
        text = t("着手できる初期局面を生成できませんでした。", "No attempt produced a playable opening.") if (
            reason == "no_playable_opening"
        ) else t("生成に失敗しました。", "Generation failed.")
        s.paragraph(surface, f"{text} ({reason})", pygame.Rect(249, 222, 780, 51), size=15, color=palette.NOTICE)
    if not trace.attempts:
        return
    index = game.dungeon_details_attempt
    attempt = trace.attempts[index]
    status = {True: t("着手可能", "Playable"), False: t("着手不能", "Unplayable"),
              None: t("未確認", "Unvalidated")}[attempt.playable]
    actual = attempt.actual_generator_id
    if attempt.used_fallback:
        actual = t(f"代替生成器 {actual}", f"Fallback generator {actual}")
    s.text(surface, t(f"試行 {index + 1}/{len(trace.attempts)}", f"Attempt {index + 1}/{len(trace.attempts)}"),
           (249, 276), size=18, bold=True)
    s.text(surface, status, (1029, 280), size=16, align="topright")
    generator = attempt.generator_id
    if actual != generator:
        generator = f"{generator} → {actual}"
    s.paragraph(surface, f"Seed {attempt.seed}  ·  {generator}", pygame.Rect(249, 313, 780, 59), size=15)
    s.paragraph(surface, "\n".join(attempt.diagnostics), pygame.Rect(249, 381, 774, 159), size=15)
    versions = f"{trace.generator_version or '–'}\n{trace.rng_version or '–'}"
    s.paragraph(surface, versions, pygame.Rect(249, 546, 780, 60), size=14)
    s.button(surface, "dungeon-details-prev", t("前の試行", "Previous"), (249, 610, 170, 40),
             lambda: setattr(game, "dungeon_details_attempt", index - 1), enabled=index > 0, text_size=15)
    s.button(surface, "dungeon-details-next", t("次の試行", "Next"), (858, 610, 170, 40),
             lambda: setattr(game, "dungeon_details_attempt", index + 1),
             enabled=index + 1 < len(trace.attempts), text_size=15)


def _draw_legacy_export(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    export = game.legacy_export
    dialog_panel(surface, s, (280, 225, 720, 350))
    s.text(surface, t("旧EXテキストを書出", "Export EX text"), (310, 248), size=27, bold=True)
    turn = export.move_number
    target = t("初期局面", "Initial position") if turn == 0 else t(f"第{turn}手の盤面", f"Board after move {turn}")
    s.text(surface, target, (310, 296), size=19, bold=True)
    s.paragraph(surface, legacy_board_format_note(s), pygame.Rect(310, 333, 660, 97), size=15)
    if export.path is None:
        s.button(surface, "export-text-confirm", t("テキストを保存", "Save text file"), (740, 506, 230, 43),
                 game.export_match_position, primary=True)
    if export.path is not None or game.notice:
        message = str(export.path) if export.path is not None else game.notice
        s.paragraph(surface, message, pygame.Rect(310, 438, 660, 61), size=15, color=palette.NOTICE)
    s.button(surface, "export-text-close", t("閉じる", "Close"), (310, 506, 115, 43), game.close_legacy_export)


def _draw_study(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    status = game.study_status
    if preview_status := game.study_preview_status:
        last = square_name(game.display.last)
        status = f"{status} · {preview_status} · " + t(f"最終着手 {last}", f"Last {last}")
    can_return = game.can_return_to_unedited_study
    s.text(surface, status, (SIDE_LEFT, 257), size=17, color=palette.TEXT_MUTED, width=282 if can_return else 462)
    if can_return:
        s.button(surface, "return-edited-study", t("元の研究へ戻る", "Back to source study"), (1027, 248, 180, 34),
                 game.return_to_unedited_study)
    game.research.draw(surface, s, pygame.Rect(SIDE_LEFT, 286, 462, 419))


def _bound_prefix(bound: str | None, flipped: bool) -> str:
    if bound == "lower":
        return "≤ " if flipped else "≥ "
    if bound == "upper":
        return "≥ " if flipped else "≤ "
    return ""


def _draw_analysis(surface: pygame.Surface, game: "GameUI", y: int) -> None:
    s = game.skin
    t = s.language
    profile = game.analysis_config.profile
    label = profile_label(profile)
    if profile.difficulty_id is DifficultyId.MASTER:
        seconds = f"{profile.budget_ms / 1000:g}"
        label += t(f" · {seconds}秒", f" · {seconds}s")
    s.button(surface, "analysis-profile", label, (SIDE_LEFT, y, 213, 36), game.open_analysis_profile)
    label = t("解析を停止", "Stop analysis") if game.analysis_pending else t("局面を解析", "Analyze position")
    s.button(surface, "analyze", label, (967, y, 143, 36), game.analyze_or_stop, primary=not game.analysis_pending)
    if profile.engine_id is EngineId.EGAROUCID:
        s.button(surface, "analysis-use-ex", t("EXに変更", "Use EX"), (1119, y, 88, 36), game.switch_analysis_to_ex)
    pygame.draw.line(surface, palette.SEPARATOR, (SIDE_LEFT, y + 48), (SIDE_RIGHT, y + 48))

    reply = game.analysis_reply
    result = reply.result if reply is not None else None
    if result is None or (result.value_kind == "uncomputed" and (
        not result.candidates or result.source == "fallback"
    )):
        s.paragraph(surface, game.analysis_status, pygame.Rect(SIDE_LEFT, y + 56, 462, 70),
                    color=palette.NOTICE if reply is not None else palette.TEXT_MUTED)
        return

    view = game.match_analysis_view
    flipped = view is not result.perspective
    perspective = color_label(s, view)
    value = None if result.score is None else score_for(result.score, result.perspective, view)
    if value is not None and result.value_kind == "terminal_line_disc_difference":
        score = f"{value:+d} " + t("実石差・読み切った手順", "actual discs · resolved line")
    else:
        score = evaluation_label(s, result, value)
        if result.value_kind == "ex_points":
            score += t(" · 推定", " · Estimate")
    if value is not None:
        score = _bound_prefix(result.bound, flipped) + score
    s.text(surface, t(f"{perspective}視点  {score}", f"{perspective} view  {score}"), (SIDE_LEFT, y + 55),
           size=19, bold=True, width=462)
    s.text(surface, game.analysis_status, (SIDE_LEFT, y + 83), size=15, color=palette.TEXT_MUTED, width=462)
    for index, candidate in enumerate(result.candidates[:3]):
        x = SIDE_LEFT + index * 155
        selected = game.preview == candidate.move
        coordinate = square_name(candidate.move)
        evaluation = candidate_evaluation(result, candidate)
        value = score_for(evaluation.score, evaluation.perspective, view)
        bound = _bound_prefix(evaluation.bound, view is not evaluation.perspective)
        if evaluation.value_kind == "terminal_line_disc_difference":
            unit = t("手順の石差", "line discs")
        elif evaluation.value_kind in ("exact_disc_difference", "terminal_disc_difference"):
            unit = t("確定石差", "exact discs")
        else:
            unit = t("石", "discs") if evaluation.unit == "discs" else evaluation.unit
        points = (f"{coordinate}  {outcome_label(s, value)}" if evaluation.unit == "wdl"
                  else f"{coordinate}  {bound}{value:+d} {unit}")
        s.button(surface, f"candidate-{index}", points, (x, y + 110, 146, 38),
                 lambda move=candidate.move: game.choose_candidate(move), enabled=game.in_study, selected=selected)
        if candidate.pv:
            pv = "  ".join(square_name(move) for move in candidate.pv[:3])
            if len(candidate.pv) > 3 or evaluation.pv_complete is False:
                pv += " …"
            s.text(surface, pv, (x + 5, y + 154), size=14, color=palette.TEXT_MUTED, width=140)
    if not game.in_study and result.candidates:
        s.text(surface, t("研究で候補を試せます", "Try these candidates in study"), (SIDE_LEFT, y + 184),
               size=15, color=palette.TEXT_MUTED)


def _draw_history(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    panel(surface, (51, 729, 1177, 51))
    s.text(surface, t("棋譜", "Moves"), (66, 755), size=16, bold=True, align="midleft")
    s.text(surface, game.history_position, (172, 755), size=16, color=palette.TEXT_MUTED,
           width=179, align="midleft")
    controls = (
        (t("最初", "First"), game.history_first, game.can_history_back),
        (t("前", "Back"), game.history_previous, game.can_history_back),
        (t("次", "Next"), game.history_next, game.can_history_forward),
        (t("最新", "Last"), game.history_latest, game.can_history_forward),
    )
    for index, ((label, action, enabled), bounds) in enumerate(zip(controls, distribute((360, 736, 380, 37), 4))):
        s.button(surface, f"history-{index}", label, bounds, action, enabled=enabled, text_size=14)
    hint = game.notice or t("矢印＋Enterで着手 · Escでポーズ", "Arrows + Enter: Play · Esc: Pause")
    s.text(surface, hint, (SIDE_RIGHT, 755), align="midright", size=13,
           color=palette.NOTICE if game.notice else palette.TEXT_DIM, width=450)


def _draw_setup(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    dialog = game.settings
    dialog_panel(surface, s, (212, 89, 856, 622))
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
    elif dialog.live:
        position = game.display.position
        s.paragraph(surface, t("変更は選んだ色の次のAI着手から適用され、棋譜に記録されます。",
                               "Changes apply from that color’s next AI move and are recorded in the match history."),
                    pygame.Rect(241, 218, 410, 130), size=19)
        surface.blit(board_preview(position, (344, 194)), (694, 218))
    else:
        _draw_board_setup(surface, game)
    for index, color in enumerate((Cell.BLACK, Cell.WHITE)):
        x = 240 + index * 408
        seat = dialog.choices.seat(color)
        panel(surface, (x, 430, 390, 109), color=palette.BACKGROUND)
        s.text(surface, color_label(s, color), (x + 15, 443), size=21, bold=True)
        if not dialog.live:
            s.button(surface, f"human-{color}", t("人間", "Human"), (x + 165, 442, 116, 35),
                     lambda color=color: game.choose_owner(color, ai=False), selected=seat is None, text_size=15)
            s.button(surface, f"ai-{color}", "AI", (x + 288, 442, 85, 35),
                     lambda color=color: game.choose_owner(color, ai=True), selected=seat is not None)
        if seat is not None:
            profile = profile_label(seat.profile)
            s.button(surface, f"profile-{color}", profile, (x + 14, 486, 264, 38),
                     lambda color=color: game.open_seat_profile(color), text_size=14, tooltip=profile)
            seconds = f"{seat.profile.budget_ms / 1000:g}"
            s.text(surface, t(f"{seconds} 秒", f"{seconds} s"), (x + 293, 496), size=16, color=palette.TEXT_MUTED)
        elif dialog.live:
            s.text(surface, t("人間", "Human"), (x + 16, 495), size=18, color=palette.TEXT_MUTED)
    if not dialog.live and derived is None:
        s.button(surface, "defaults", t("初期値に戻す", "Reset"), (240, 643, 164, 42), game.reset_setup,
                 text_size=15, tooltip=t("初期値に戻す", "Restore default settings"))
        if game.dungeon_trace is not None:
            s.button(surface, "dungeon-setup-details", t("生成の詳細", "Map details"), (414, 643, 167, 42),
                     game.open_dungeon_details)
    for index, (color, reason) in enumerate((dialog.issues or {}).items()):
        s.text(surface, f"{color_label(s, color)} · {game.capability_text(reason)}", (240, 554 + 24 * index),
               size=17, color=palette.NOTICE, width=795)
    if game.notice and not dialog.issues:
        s.paragraph(surface, game.notice, pygame.Rect(240, 554, 798, 68), color=palette.NOTICE)
    if dialog.issues:
        s.button(surface, "setup-use-ex", t("EXに変更して開始", "Start with EX"), (595, 643, 214, 42),
                 game.switch_setup_to_ex, primary=True)
    if dialog.live:
        label = t("適用", "Apply")
    elif game.generating:
        label = t("生成中…", "Generating…")
    elif derived is None and game.setup_mode is Mode.SANDBOX:
        label = t("盤面を作る", "Create board")
    else:
        label = t("対局を始める", "Start match")
    s.button(surface, "confirm-setup", label, (824, 643, 214, 42), game.confirm_setup,
             primary=not dialog.issues, enabled=not game.generating, text_size=16)


def _draw_board_setup(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    setup = game.setup
    definition = MODE_DEFINITIONS[setup.mode]
    for mode, bounds in zip(Mode, distribute((240, 167, 798, 43), len(Mode), gap=7)):
        label = t(*_MODE_TAB_LABELS[mode])
        s.tab(surface, f"mode-{mode.value}", label, bounds, lambda mode=mode: game.select_mode(mode),
              selected=setup.mode is mode, text_size=14, tooltip=t(*_MODE_DESCRIPTIONS[mode]))
    s.paragraph(surface, t(*_MODE_DESCRIPTIONS[setup.mode]), pygame.Rect(253, 215, 423, 51), size=15)
    for index, (key, name, value, minimum, maximum) in enumerate(zip(
        ("width", "height"), (t("幅", "Width"), t("高さ", "Height")),
        (setup.width, setup.height), definition.min_size, definition.max_size,
    )):
        y = 271 + 43 * index
        s.text(surface, name, (253, y + 18), size=16, align="midleft", width=108)
        s.text(surface, str(value), (365, y + 18), size=18, bold=True, align="midleft")
        if minimum == maximum:
            s.text(surface, t("固定", "Fixed"), (432, y + 18), size=15,
                   color=palette.TEXT_MUTED, align="midleft")
            continue
        for offset, suffix, label in ((-1, "dec", "−"), (1, "inc", "+")):
            size = (setup.width + offset, setup.height) if index == 0 else (setup.width, setup.height + offset)
            s.button(surface, f"{key}-{suffix}", label, (414 + (offset + 1) * 22, y, 38, 36),
                     lambda size=size: game.change_dimensions(*size), enabled=minimum <= value + offset <= maximum,
                     text_size=15)
        s.text(surface, f"{minimum}–{maximum}", (502, y + 18), size=12,
               color=palette.TEXT_MUTED, align="midleft", width=47)
    presets = tuple(size for size in (8, 12, 16) if definition.min_size != definition.max_size
                    and all(low <= size <= high for low, high in zip(definition.min_size, definition.max_size)))
    if presets:
        s.text(surface, t("正方形", "Square sizes"), (618, 276), size=13, align="midtop")
        for size, bounds in zip(presets, distribute((552, 314, 132, 34), len(presets), gap=4)):
            s.button(surface, f"size-preset-{size}", str(size), bounds,
                     lambda size=size: game.change_dimensions(size, size), selected=setup.width == setup.height == size,
                     text_size=14)
    for index, victory in enumerate(definition.victory_conditions):
        label = _victory_label(s, victory)
        if len(definition.victory_conditions) == 1:
            s.text(surface, label, (253, 360), size=16, color=palette.TEXT_MUTED)
        else:
            caption = t("多数勝利", "Most discs") if victory is Victory.MOST else t("少数勝利", "Fewest discs")
            s.button(surface, f"victory-{victory.value}", caption, (250 + 211 * index, 352, 202, 36),
                     lambda victory=victory: game.select_victory(victory), selected=setup.victory is victory,
                     text_size=14, tooltip=label)
    seats = game.settings.choices
    ai_count = sum(seats.seat(color) is not None for color in (Cell.BLACK, Cell.WHITE))
    choices = (t("2人対戦", "Two players"), t("人間対AI", "Human vs AI"), t("AI観戦", "Watch AIs"))
    for index, (label, bounds) in enumerate(zip(choices, distribute((240, 392, 798, 34), 3, gap=7))):
        s.button(surface, f"match-type-{index}", label, bounds,
                 lambda index=index: game.choose_match_type(index), selected=ai_count == index, text_size=15)
    preview_area = pygame.Rect(694, 218, 344, 165)
    if (position := game.setup_position) is not None:
        surface.blit(board_preview(position, preview_area.size), preview_area)
    else:
        panel(surface, preview_area, color=palette.BACKGROUND)
        s.text(surface, t("開始時に生成", "Generated at start"), preview_area.center,
               align="center", size=15, color=palette.TEXT_MUTED, width=preview_area.width - 16)


def _draw_picker(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    profile, apply = game.picker
    dialog_panel(surface, s, (311, 107, 658, 586), identifier="profile")
    s.text(surface, t("エンジンと難易度", "AI profile"), (342, 136), size=27, bold=True, width=476)
    s.button(surface, "close-picker", t("戻る", "Back"), (834, 132, 105, 44), game.close_dialog)
    draw_profile_choices(surface, s, pygame.Rect(342, 197, 598, 142), profile, game.pick_engine, game.pick_difficulty)
    description_y = 364
    if profile.difficulty_id is DifficultyId.MASTER:
        s.text(surface, t("探索時間", "Search time"), (342, 354), size=16)
        for budget, name, bounds in zip(master_ms_options(profile.engine_id), (
            t("快適", "Quick"), t("標準", "Standard"), t("じっくり", "Long"),
        ), distribute((342, 384, 598, 40), 3)):
            seconds = f"{budget / 1000:g}"
            label = t(f"{name} {seconds}秒", f"{name} {seconds}s")
            s.button(surface, f"master-budget-{budget}", label, bounds,
                     lambda budget=budget: game.pick_master_budget(budget), selected=profile.budget_ms == budget)
        description_y = 437
    s.paragraph(surface, profile_description(s, profile), pygame.Rect(342, description_y, 598, 88), size=16)
    warning = game.profile_warning(profile)
    if warning:
        s.paragraph(surface, warning, pygame.Rect(342, 529, 598, 48), size=16, color=palette.NOTICE)
    draw_ex_experiment(surface, s, pygame.Rect(342, 529, 598, 40), profile, game.pick_ex_experiment)
    s.paragraph(surface, t("同じ難易度名でも棋力はエンジンごとに異なります。",
                           "Difficulty scales differ by engine."),
                pygame.Rect(342, 585, 598, 35), size=15)
    incompatible = bool(game.profile_incompatibility(profile))
    if incompatible:
        s.button(surface, "picker-use-ex", t("EXに変更", "Use EX"), (342, 629, 178, 43),
                 lambda: game.pick_engine(EngineId.EX))
    label = t("この設定を選ぶ", "Use profile")
    s.button(surface, "choose-profile", label, (704, 629, 236, 43),
             lambda: game.apply_profile(profile, apply), primary=True, enabled=not incompatible)


def _draw_preferences(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    dialog = pygame.Rect(184, 103, 912, 594)
    content = dialog.inflate(-72, -48)
    dialog_panel(surface, s, dialog, identifier="preferences")
    s.text(surface, t("設定", "Settings"), content.topleft, size=29, bold=True)
    close = pygame.Rect(content.right - 146, content.top, 146, s.control_height(min_height=42))
    s.button(surface, "preferences-close", t("閉じる", "Close"), close, game.close_preferences, shortcut="Esc")
    tabs = pygame.Rect(content.left, dialog.top + 82, content.width, s.control_height(min_height=40))
    display_tab, controls_tab = distribute(tabs, 2)
    s.tab(surface, "preferences-display", t("画面と音", "Display and sound"), display_tab,
          lambda: setattr(game, "preferences_controls", False), selected=not game.preferences_controls)
    s.tab(surface, "preferences-controls", t("評価表示とキー", "Analysis and keys"), controls_tab,
          lambda: setattr(game, "preferences_controls", True), selected=game.preferences_controls)
    form = pygame.Rect(content.left, tabs.bottom + 26, content.width, 318)
    rows = distribute(form, 5, gap=22, vertical=True)
    if game.preferences_controls:
        _draw_control_preferences(surface, game, rows)
    else:
        _draw_display_preferences(surface, game, rows)
    if game.preferences_error:
        message = t(f"設定ファイルのエラー。 {game.preferences_error}", f"Settings file error. {game.preferences_error}")
        s.status(surface, message, pygame.Rect(content.left, 614, content.width, 60))


def _draw_display_preferences(surface: pygame.Surface, game: "GameUI", rows: tuple[pygame.Rect, ...]) -> None:
    s = game.skin
    t = s.language
    prefs = game.preferences

    fields = (
        ("language", t("言語", "Language"), prefs.language, (("ja", "日本語"), ("en", "English"))),
        ("text_scale", t("文字サイズ", "Text size"), prefs.text_scale,
         tuple((scale / 100, f"{scale}%") for scale in (100, 115, 130, 150))),
        ("motion", t("演出", "Animation"), prefs.motion, (
            (MotionMode.NORMAL, t("通常", "Normal")), (MotionMode.FAST, t("高速", "Fast")),
            (MotionMode.REDUCED, t("軽減", "Reduced")), (MotionMode.NONE, t("なし", "Off")),
        )),
    )
    for row, (field, label, value, choices) in zip(rows, fields):
        heading, options = split_layout(row, 240)
        s.text(surface, label, heading.midleft, size=19, align="midleft", width=heading.width)
        for (choice, caption), bounds in zip(choices, distribute(options, 4)):
            suffix = round(choice * 100) if field == "text_scale" else choice
            s.button(surface, f"pref-{field}-{suffix}", caption, bounds,
                     lambda field=field, choice=choice: game.change_preferences(**{field: choice}),
                     selected=choice == value)

    heading, options = split_layout(rows[3], 240)
    s.text(surface, t("動きを減らす", "Reduce motion"), heading.midleft, size=19, align="midleft", width=heading.width)
    for index, bounds in enumerate(distribute(options, 4)[:2]):
        value = bool(index)
        label = t("オン", "On") if value else t("オフ", "Off")
        s.button(surface, f"pref-reduce-{index}", label, bounds,
                 lambda value=value: game.change_preferences(reduce_motion=value), selected=prefs.reduce_motion is value)

    volume = round(prefs.volume * 100)
    heading, options = split_layout(rows[4], 240)
    down, amount, up = distribute(options, 4)[:3]
    s.text(surface, t("音量", "Volume"), heading.midleft, size=19, align="midleft", width=heading.width)
    s.button(surface, "pref-volume-down", "−", down,
             lambda: game.change_preferences(volume=max(0, volume - 10) / 100), enabled=volume > 0,
             tooltip=t("音量を下げる", "Lower volume"))
    s.text(surface, f"{volume}%", amount.center, size=20, align="center")
    s.button(surface, "pref-volume-up", "+", up,
             lambda: game.change_preferences(volume=min(100, volume + 10) / 100), enabled=volume < 100,
             tooltip=t("音量を上げる", "Raise volume"))


def _draw_control_preferences(surface: pygame.Surface, game: "GameUI", rows: tuple[pygame.Rect, ...]) -> None:
    s = game.skin
    t = s.language
    fields = (
        ("show_match_analysis", t("新しい対局の評価表示", "Analysis in new matches")),
        ("show_study_analysis", t("新しい研究の自動評価", "Auto-analyze new studies")),
    )
    for row, (field, label) in zip(rows, fields):
        heading, options = split_layout(row, 420)
        s.text(surface, label, heading.midleft, size=19, align="midleft", width=heading.width)
        for option, bounds in enumerate(distribute(options, 2)):
            value = bool(option)
            caption = t("オン", "On") if value else t("オフ", "Off")
            s.button(surface, f"pref-{field}-{option}", caption, bounds,
                     lambda field=field, value=value: game.change_preferences(**{field: value}),
                     selected=getattr(game.preferences, field) is value)

    legal = game.key_for("legal_move")
    heading, options = split_layout(rows[2], 420)
    s.text(surface, t("次の合法手へ", "Cycle legal moves"), heading.midleft, size=19, align="midleft", width=heading.width)
    for key, bounds in zip((pygame.K_l, pygame.K_n), distribute(options, 2)):
        caption = pygame.key.name(key).upper()
        s.button(surface, f"pref-legal-{caption}", caption, bounds,
                 lambda key=key: game.bind_key("legal_move", key), selected=key == legal)

    history = game.key_for("history_first"), game.key_for("history_latest")
    heading, options = split_layout(rows[3], 420)
    s.text(surface, t("棋譜の最初・最新", "First and latest in history"),
           heading.midleft, size=19, align="midleft", width=heading.width)
    bindings = (
        ((pygame.K_HOME, pygame.K_END), "Home / End"),
        ((pygame.K_PAGEUP, pygame.K_PAGEDOWN), "PgUp / PgDn"),
    )
    for index, ((pair, caption), bounds) in enumerate(zip(bindings, distribute(options, 2))):
        s.button(surface, f"pref-history-{index}", caption, bounds,
                 lambda pair=pair: game.bind_history(*pair), selected=pair == history)
