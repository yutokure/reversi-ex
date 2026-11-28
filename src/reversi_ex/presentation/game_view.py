"""Match and study workspaces with a board view and an information panel."""

from typing import TYPE_CHECKING

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, master_ms_options, supports_ex_experiment
from reversi_ex.analysis.series import candidate_evaluation, score_for
from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import MODE_DEFINITIONS, Cell, Color, Mode, Victory
from reversi_ex.storage.view_preferences import MotionMode

from . import palette
from .board_view import board_preview, draw_board, draw_minimap, square_name
from .editor import legacy_board_format_note
from .profile_controls import draw_ex_experiment, draw_profile_choices, ex_edition_label, profile_description
from .table_view import color_label, draw_compact_scores, draw_recent, draw_scores, evaluation_label, outcome_label, profile_label
from .widgets import dialog_panel, distribute, panel, split_layout
from .workspace_layout import toolbar_controls

if TYPE_CHECKING:
    from .game import GameUI


_MODE_LABELS = {
    Mode.NORMAL: ("通常", "Normal"),
    Mode.CORNER_WALLS: ("四隅壁", "Corner walls"),
    Mode.LEAST: ("少数勝利", "Fewest discs"),
    Mode.RIVER64: ("リバー", "River"),
    Mode.SANDBOX: ("サンドボックス", "Sandbox"),
    Mode.DUNGEON: ("ダンジョン", "Dungeon"),
}

_MODE_DESCRIPTIONS = {
    Mode.NORMAL: ("壁のない盤面で、黒から対局を始めます。", "Play without walls. Black moves first."),
    Mode.CORNER_WALLS: ("四隅が壁です。壁には打てず、壁を越えて石を返せません。",
                        "The corner walls block moves onto them and flips across them."),
    Mode.LEAST: ("終局時に石が少ない側が勝ちます。", "The player with fewer discs at the end wins."),
    Mode.RIVER64: ("64×32固定。中央の8行だけで対局し、石が多い側が勝ちます。",
                   "Fixed at 64×32. Play in the middle eight rows. Most discs wins."),
    Mode.SANDBOX: ("石と壁を配置し、開始手番を選んで試遊できます。",
                   "Place discs and walls, then choose who moves first in the play test."),
    Mode.DUNGEON: ("対局を始めると、壁のある盤面と石の初期配置を生成します。",
                   "The game generates walls and an opening when the match starts."),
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
    in_study = game.in_study
    view = game.display
    layout = game.workspace
    surface.fill(palette.BACKGROUND)
    _draw_navigation(surface, game)
    animation = game.animation_for_display(now)
    if not layout.panel_page:
        modal_open = any((game.settings, game.picker, game.match_study_dialog, game.legacy_export,
                          game.dungeon_details_open, game.preferences_open,
                          in_study and game.research.modal_open))
        geometry = game.geometry
        draw_board(
            surface, skin, geometry, view.position, legal=game.markers,
            last=view.last, focus=game.board_focus if skin.focus == "board" and not modal_open else None,
            animation=animation if animation is not None and not animation.reduced else None, now_ms=now,
            pointer=(-1, -1) if modal_open else pointer,
        )
        if in_study:
            game.research.draw_candidate_overlay(surface, skin, geometry)
        _draw_camera_controls(surface, game)
    if game.info_open:
        _draw_info_panel(surface, game)
    else:
        _draw_compact_info(surface, game)
    _draw_history(surface, game)
    if in_study:
        game.research.draw_modal(surface, skin)
    _draw_workspace_dialogs(surface, game)


def _draw_navigation(surface: pygame.Surface, game: "GameUI") -> None:
    skin = game.skin
    t = skin.language
    width = surface.get_width()
    in_study = game.in_study
    pygame.draw.line(surface, palette.SEPARATOR, (0, 79), (width, 79))
    *toolbar, new_match = toolbar_controls(width)
    nav_left = toolbar[0].left
    pygame.draw.rect(surface, palette.ACCENT, (51, 19, 4, 42), border_radius=2)
    skin.text(surface, t("リバーシEX", "Reversi EX"), (64, 13), size=23, bold=True, width=nav_left - 72)
    topology = game.display.position.topology
    label = f"{topology.width}×{topology.height}"
    if not in_study:
        label = f"{t(*_MODE_LABELS[game.session.mode])} · {label}"
    skin.text(surface, label, (64, 54), size=13, color=palette.TEXT_MUTED, width=nav_left - 72)
    keys = (
        ("home", t("ホーム", "Home"), game.show_home),
        ("match-tab", t("対局", "Match"), game.show_match),
        ("study-tab", t("研究", "Study"), game.show_study),
        ("editor-tab", t("編集" if game.compact else "盤面作成", "Editor"), game.open_editor),
        ("load", t("読込", "Load"), game.load),
        ("save", t("保存", "Save"), game.save),
        ("preferences", t("設定", "Settings"), game.open_preferences),
    )
    for (key, text, action), bounds in zip(keys, toolbar):
        if key in ("match-tab", "study-tab"):
            skin.tab(surface, key, text, bounds, action, selected=in_study == (key == "study-tab"), text_size=14)
        else:
            skin.button(surface, key, text, bounds, action, text_size=15)
    skin.button(surface, "new", t("新しい対局", "New match"), new_match, game.open_setup,
                primary=True, text_size=14)


def _draw_info_panel(surface: pygame.Surface, game: "GameUI") -> None:
    skin = game.skin
    t = skin.language
    view = game.display
    layout = game.workspace
    panel(surface, layout.info)
    area = layout.info.inflate(-42, 0)
    if game.in_study:
        heading = t("局面研究", "Study")
    elif not game.session.at_latest:
        heading = t("棋譜を閲覧中", "Move history")
    elif game.can_restore_draft and view.result is None:
        heading = t("試遊", "Play test")
    else:
        heading = game.heading
    actions = pygame.Rect(area.right - 227, area.y + 9, 226, 36)
    back, pause = split_layout(actions, 104, gap=7)
    if game.in_study:
        back.right = area.right - 1
    skin.text(surface, heading, (area.x, area.y + 11), size=18, bold=True, width=back.left - area.left - 12)
    label = t("盤面へ", "Board") if layout.panel_page else t("隠す", "Hide")
    skin.button(surface, "show-info", label, back, game.toggle_info,
                text_size=15, tooltip=t("情報パネルを閉じる", "Close the info panel"))
    if not game.in_study:
        _draw_pause(surface, game, pause)
    draw_scores(surface, skin, view.position, active=game.active_color, area=pygame.Rect(area.x, area.y + 55, area.width, 89),
                black=game.owner(Cell.BLACK), white=game.owner(Cell.WHITE))
    if game.in_study:
        _draw_study(surface, game, area)
    else:
        _draw_match(surface, game, area)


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
    workspace = game.workspace
    draw_minimap(surface, camera, view.position, game.minimap_area, last=view.last)
    for index, (key, label, action, enabled, detail) in enumerate((
        ("board-fit", t("全体", "Fit"), camera.fit, True, t("盤面全体を表示", "Fit the board")),
        ("board-center", t("中央", "Center"), camera.center, True, None),
        ("board-last", t("最終手", "Last"), lambda: camera.show_last(view.last), view.last is not None,
         t("最終着手を表示", "Show the last move")),
    )):
        s.button(surface, key, label, (133 + index * 116, workspace.camera_top, 108, 34), action,
                 enabled=enabled, text_size=14, tooltip=detail)
    if game.in_study and game.compact and not game.info_open:
        area = pygame.Rect(480, workspace.camera_top - 2, workspace.history.right - 480, 40)
        game.research.draw_compact_candidates(surface, s, area)
        return
    key = pygame.key.name(game.key_for("legal_move")).upper()
    hint = (t(f"ホイールで拡大 · {key} 合法手", f"Zoom · {key}: legal")
            if game.info_open else t(f"ホイールで拡大 · {key}で合法手", f"Wheel to zoom · {key}: legal moves"))
    right = workspace.info.left - 11 if game.info_open else workspace.history.right - 18
    s.text(surface, hint, (483, workspace.camera_top + 11), size=13, color=palette.TEXT_MUTED, width=right - 483)


def _draw_pause(surface: pygame.Surface, game: "GameUI", bounds: tuple[int, int, int, int]) -> None:
    s = game.skin
    t = s.language
    label = t("再開", "Resume") if game.paused else t("ポーズ", "Pause")
    s.button(surface, "pause", label, bounds, game.toggle_pause, enabled=game.display.result is None, text_size=15)


def _draw_compact_info(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    view = game.display
    outer = game.workspace.summary
    panel(surface, outer)
    row = outer.inflate(-32, -16)
    controls_width = 383 if row.width >= 1120 else 327
    status, controls = split_layout(
        row, row.width - (controls_width if not game.in_study else 151), gap=10,
    )
    heading_bounds, status = split_layout(status, min(253, status.width * 3 // 10), gap=8)
    scores, rules = split_layout(status, min(293, status.width - 157), gap=8)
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
        if game.can_switch_failed_seat or game.can_retry_ex:
            heading = t("対戦AIを確認", "AI unavailable")
        elif game.session.ex_preparing or (game.session.ai_reply is not None
                                          and game.session.ai_reply.status == "native_preparing"):
            heading = t("AIを準備中", "Preparing AI")
        elif seat is not None and game.animation is None:
            heading = t(f"{color}が思考中", f"{color} thinking")
        else:
            heading = t(f"{color}の手番", f"{color} turn")
        if seat is not None:
            detail = game.owner(view.position.side_to_move)
        elif game.can_restore_draft:
            detail = t("試遊", "Play test")
    s.text(surface, heading, (heading_bounds.x, outer.y + (19 if detail else 29)), size=16, bold=True,
           align="midleft", width=heading_bounds.width)
    if detail:
        s.text(surface, detail, (heading_bounds.x, outer.y + 42), size=12,
               color=palette.TEXT_MUTED, align="midleft", width=heading_bounds.width)
    draw_compact_scores(surface, s, view.position, game.active_color, scores)
    last = square_name(view.last) if view.last is not None else "–"
    rule = t("少数勝利", "Fewest discs") if view.position.victory is Victory.LEAST else t("多数勝利", "Most discs")
    s.text(surface, t(f"最終手 {last}", f"Last: {last}"), (rules.x, outer.y + 6),
           size=13, color=palette.TEXT_MUTED, width=rules.width)
    s.text(surface, rule, (rules.x, outer.y + 30), size=13, color=palette.TEXT_MUTED, width=rules.width)
    commands = distribute(controls.move(0, 1), 1 if game.in_study else 3)
    if not game.in_study:
        review, pause, _ = commands
        if game.can_retry_ex:
            s.button(surface, "seat-retry-ex", t("EXで再試行", "Retry EX"), review, game.session.retry_ai, text_size=14)
        elif game.paused and view.result is None:
            s.button(surface, "pause-preferences", t("設定", "Settings"), review, game.open_preferences, text_size=14)
        else:
            s.button(surface, "review", t("棋譜を研究", "Study"), review, game.study_from_match, text_size=15)
        if view.result is None:
            _draw_pause(surface, game, pause)
        else:
            s.button(surface, "rematch", t("再戦", "Rematch"), pause, game.rematch, primary=True, text_size=13)
    s.button(surface, "show-info", t("詳細", "Details") if game.compact else t("情報を表示", "Show info"),
             commands[-1], game.toggle_info, text_size=14)


def _draw_match(surface: pygame.Surface, game: "GameUI", area: pygame.Rect) -> None:
    s = game.skin
    t = s.language
    view = game.display
    rule = _victory_label(s, view.position.victory)
    last = square_name(view.last) if view.last is not None else "–"
    s.text(surface, rule, (area.x, area.y + 159), size=16, color=palette.TEXT_MUTED)
    s.text(surface, t(f"最終着手  {last}", f"Last move  {last}"), (area.right, area.y + 159), size=16,
           color=palette.TEXT_MUTED, align="topright")
    last_event = game.session.displayed.last_move
    trace = last_event.search if last_event is not None else None
    status = game.match_status
    if trace is not None:
        status += "\n" + t(f"最終手の探索 · {trace.backend}", f"Last move · {trace.backend}")
        if trace.preliminary:
            status += t(f" · 深さ{trace.depth}の予備比較", f" · Preliminary depth {trace.depth}")
    s.paragraph(surface, status, pygame.Rect(area.x, area.y + 190, area.width - (148 if game.paused else 0), 57),
                size=15, color=game.match_status_color)
    if game.paused:
        s.button(surface, "pause-preferences", t("設定", "Settings"), (area.right - 136, area.y + 188, 136, 38),
                 game.open_preferences)
    resume, review = distribute((area.x, area.y + 251, area.width, 40), 2, gap=6)
    if game.session.can_retry_from_displayed:
        s.button(surface, "retry-trial", t("ここから試す", "Retry from here"), resume, game.retry_trial, primary=True)
    elif view.result is not None:
        s.button(surface, "rematch", t("同じ盤面で再戦", "Rematch"), resume, game.rematch, primary=True)
    elif game.can_change_seats:
        s.button(surface, "edit-seats", t("対戦AIを変更", "Match AI"), resume, game.open_seats)
    s.button(surface, "review", t("棋譜を研究で開く", "Open in study"), review, game.study_from_match)
    label = t("解析を閉じる", "Hide analysis") if game.analysis_config.visible else t("評価を見る", "Show analysis")
    controls = distribute((area.x, area.y + 298, area.width, 40), 3)
    s.tab(surface, "match-record", t("棋譜", "Moves"), controls[0],
          lambda: _show_match_record(game), selected=not game.match_tools_open and not game.analysis_config.visible)
    s.tab(surface, "analysis-visibility", t("解析", "Analysis"), controls[1],
          lambda: _show_match_analysis(game), selected=not game.match_tools_open and game.analysis_config.visible,
          tooltip=label)
    s.tab(surface, "match-tools", t("操作", "Tools"), controls[2],
          lambda: setattr(game, "match_tools_open", True), selected=game.match_tools_open)
    if game.match_tools_open:
        _draw_match_tools(surface, game, area)
    elif game.analysis_config.visible:
        _draw_analysis(surface, game, pygame.Rect(area.x, area.y + 359, area.width, area.height - 359))
    else:
        moves = tuple(event for event in game.session.events if isinstance(event, MoveApplied))
        numbered = enumerate(moves, 1)
        draw_recent(surface, s, tuple((i, event.color, event.move.coordinate) for i, event in numbered)[-5:][::-1],
                    pygame.Rect(area.x, area.y + 369, area.width, 191))
    if game.can_switch_failed_seat:
        s.button(surface, "seat-use-ex", t("EXへ変更して続ける", "Continue with EX"), (area.x, area.bottom - 47, 220, 40),
                 game.switch_failed_seat)
    elif game.can_retry_ex:
        s.button(surface, "seat-retry-ex", t("EXで再試行", "Retry EX"), (area.x, area.bottom - 47, 220, 40),
                 game.session.retry_ai)
    if view.result is not None:
        s.button(surface, "result-setup", t("条件を変える", "Match settings"),
                 (area.right - 227, area.bottom - 47, 227, 40), game.open_setup)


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


def _draw_match_tools(surface: pygame.Surface, game: "GameUI", area: pygame.Rect) -> None:
    s = game.skin
    t = s.language
    controls = [
        ("edit-position", t("局面を編集", "Edit board"), game.edit_match_position,
         t("いま表示している局面を盤面作成で開きます。", "Open the displayed position in the board editor.")),
        ("copy-position", t("盤面をコピー", "Copy board"), game.copy_match_position, None),
        ("export-position", t("旧EX書出", "Export EX text"), game.open_legacy_export, None),
    ]
    if game.can_restore_draft:
        controls.append(("restore-draft", t("原稿へ戻る", "Back to draft"), game.open_editor,
                         t("試遊を始める前の盤面と編集履歴に戻ります。", "Restore the pre-trial board and its edit history.")))
    elif game.session.mode is Mode.DUNGEON:
        controls.append(("regenerate", t("別seedで生成", "New map"), game.regenerate_dungeon, None))
        if game.dungeon_trace is not None:
            controls.append(("dungeon-match-details", t("生成の詳細", "Map details"), game.open_dungeon_details, None))
    rows = distribute((area.x, area.y + 361, area.width, 160), 3, vertical=True)
    for (key, label, action, tip), bounds in zip(controls, (column for row in rows for column in distribute(row, 2))):
        s.button(surface, key, label, bounds, action, tooltip=tip)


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


def _draw_study(surface: pygame.Surface, game: "GameUI", area: pygame.Rect) -> None:
    s = game.skin
    t = s.language
    status = game.study_status
    if preview_status := game.study_preview_status:
        last = square_name(game.display.last)
        status = f"{status} · {preview_status} · " + t(f"最終着手 {last}", f"Last {last}")
    can_return = game.can_return_to_unedited_study
    source_width = 185 if can_return else 0
    s.text(surface, status, (area.x, area.y + 157), size=16, color=palette.TEXT_MUTED,
           width=area.width - source_width)
    if can_return:
        s.button(surface, "return-edited-study", t("元の研究へ戻る", "Source study"),
                 (area.right - 180, area.y + 148, 180, 34),
                 game.return_to_unedited_study)
    game.research.draw(surface, s, pygame.Rect(area.x, area.y + 186, area.width, area.height - 199), modal=False)


def _bound_prefix(bound: str | None, flipped: bool) -> str:
    if bound == "lower":
        return "≤ " if flipped else "≥ "
    if bound == "upper":
        return "≥ " if flipped else "≤ "
    return ""


def _draw_analysis(surface: pygame.Surface, game: "GameUI", area: pygame.Rect) -> None:
    s = game.skin
    t = s.language
    x, y = area.topleft
    profile = game.analysis_config.profile
    label = profile_label(profile)
    seconds = f"{profile.budget_ms / 1000:g}"
    budget = t(f"上限 {seconds}秒", f"Limit {seconds}s")
    engine_width = area.width - (222 if profile.engine_id is EngineId.EGAROUCID else 160)
    control_height = s.control_height(15, min_height=36)
    engine_bounds, controls = split_layout((x, y, area.width, control_height), engine_width)
    s.button(surface, "analysis-profile", label, engine_bounds, game.open_analysis_profile,
             text_size=15, tooltip=f"{label} · {budget}")
    label = t("停止", "Stop") if game.analysis_pending else t("解析する", "Analyze")
    if profile.engine_id is EngineId.EGAROUCID:
        analyze, switch = split_layout(controls, controls.width - 92, gap=7)
    else:
        analyze = controls
    s.button(surface, "analyze", label, analyze, game.analyze_or_stop, primary=not game.analysis_pending, text_size=15)
    if profile.engine_id is EngineId.EGAROUCID:
        s.button(surface, "analysis-use-ex", t("EXに変更", "Use EX"), switch, game.switch_analysis_to_ex, text_size=14)
    divider = y + control_height + 10
    pygame.draw.line(surface, palette.SEPARATOR, (x, divider), (area.right, divider))

    reply = game.analysis_reply
    result = reply.result if reply is not None else None
    if result is None or (result.value_kind == "uncomputed" and (
        not result.candidates or result.source == "fallback"
    )):
        s.paragraph(surface, f"{game.analysis_status}\n{budget}",
                    pygame.Rect(x, divider + 8, area.width, area.bottom - divider - 58), size=15,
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
    score_label = t(f"{perspective}視点  {score}", f"{perspective} view  {score}")
    score_font = s.font(17, True)
    score_rows = 1 if score_font.size(score_label)[0] <= area.width else 2
    score_height = (score_font.get_linesize() + 1) * score_rows
    score_top = divider + 6
    s.paragraph(surface, score_label, pygame.Rect(x, score_top, area.width, score_height),
                size=17, color=palette.LIGHT_STONE)
    status_top = score_top + score_height + 3
    s.text(surface, f"{game.analysis_status} · {budget}", (x, status_top), size=14,
           color=palette.TEXT_MUTED, width=area.width)
    candidates = result.candidates[:3]
    candidate_top = status_top + s.font(14, False).get_linesize() + 7
    boxes = distribute((x, candidate_top, area.width, 43), len(candidates))
    for index, (candidate, box) in enumerate(zip(candidates, boxes)):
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
        s.button(surface, f"candidate-{index}", points, box, lambda move=candidate.move: game.choose_candidate(move),
                 enabled=game.in_study, selected=selected, text_size=14)
        if candidate.pv:
            pv = "  ".join(square_name(move) for move in candidate.pv[:3])
            if len(candidate.pv) > 3 or evaluation.pv_complete is False:
                pv += " …"
            s.text(surface, pv, (box.x + 5, box.bottom + 4), size=14, color=palette.TEXT_MUTED, width=box.width - 10)


def _draw_history(surface: pygame.Surface, game: "GameUI") -> None:
    s = game.skin
    t = s.language
    area = game.workspace.history
    panel(surface, area)
    y = area.centery + 1
    s.text(surface, t("棋譜", "Moves"), (area.left + 15, y), size=16, bold=True, align="midleft")
    s.text(surface, game.history_position, (area.left + 121, y), size=16, color=palette.TEXT_MUTED,
           width=179, align="midleft")
    controls = (
        (t("最初", "First"), game.history_first, game.can_history_back),
        (t("前", "Back"), game.history_previous, game.can_history_back),
        (t("次", "Next"), game.history_next, game.can_history_forward),
        (t("最新", "Last"), game.history_latest, game.can_history_forward),
    )
    buttons = distribute((area.left + 309, area.top + 7, 380, 37), 4)
    for index, ((label, action, enabled), bounds) in enumerate(zip(controls, buttons)):
        s.button(surface, f"history-{index}", label, bounds, action, enabled=enabled, text_size=14)
    if game.in_study:
        hint = game.research.notice or game.notice or t("PgUp / PgDn で棋譜移動 · Esc でPV解除",
                                                        "PgUp / PgDn: move history · Esc: clear PV")
    else:
        hint = game.notice or t("矢印＋Enterで着手 · Escでポーズ", "Arrows + Enter: Play · Esc: Pause")
    hint_bounds = pygame.Rect(buttons[-1].right + 15, area.top + 2, area.width - 725, area.height - 4)
    s.paragraph(surface, hint, hint_bounds, size=13, color=palette.NOTICE if game.notice else palette.TEXT_DIM)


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
    edit = dialog.dimension_edit
    status = pygame.Rect(240, 554, 798, 79)
    if edit is not None and edit.invalid:
        definition = MODE_DEFINITIONS[game.setup.mode]
        index = 0 if edit.axis == "width" else 1
        low, high = definition.min_size[index], definition.max_size[index]
        name = t("幅", "Width") if index == 0 else t("高さ", "Height")
        message = t(f"{name}は{low}〜{high}の整数で入力してください。",
                    f"Enter a whole number from {low} to {high} for {name.lower()}.")
        s.paragraph(surface, message, status, size=16, color=palette.NOTICE)
    elif dialog.issues:
        for color, reason in dialog.issues.items():
            message = f"{color_label(s, color)} · {game.capability_text(reason)}"
            height = min(status.height, s.paragraph_height(message, status.width, size=16))
            s.paragraph(surface, message, pygame.Rect(status.x, status.y, status.width, height),
                        size=16, color=palette.NOTICE)
            advance = min(status.height, height + 4)
            status.y += advance
            status.height -= advance
    elif edit is not None:
        s.paragraph(surface, t("Enterで確定、Escで取り消し", "Enter to apply, Esc to cancel"), status, size=16)
    elif game.notice:
        s.paragraph(surface, game.notice, status, color=palette.NOTICE)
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
    s.paragraph(surface, t(*_MODE_DESCRIPTIONS[setup.mode]), pygame.Rect(253, 215, 431, 56), size=15)
    edit = game.settings.dimension_edit
    for index, (key, name, value, minimum, maximum) in enumerate(zip(
        ("width", "height"), (t("幅", "Width"), t("高さ", "Height")),
        (setup.width, setup.height), definition.min_size, definition.max_size,
    )):
        y = 271 + 43 * index
        s.text(surface, name, (250, y + 18), size=16, align="midleft", width=90)
        if minimum == maximum:
            s.text(surface, str(value), (365, y + 18), size=18, bold=True, align="midleft")
            s.text(surface, t("固定", "Fixed"), (432, y + 18), size=15,
                   color=palette.TEXT_MUTED, align="midleft")
            continue
        field_bounds = pygame.Rect(344, y, 59, 36)
        s.button(surface, f"dimension-{key}", str(value), field_bounds,
                 lambda key=key: game.edit_dimension(key), text_size=17,
                 tooltip=t(f"{name}を入力（Enterで確定、Escで取り消し）",
                           f"Edit {name.lower()} (Enter to apply, Esc to cancel)"))
        if edit is not None and edit.axis == key:
            edit.field.draw(surface, s, field_bounds, focused=True)
        for offset, suffix, label in ((-1, "dec", "−"), (1, "inc", "+")):
            s.button(surface, f"{key}-{suffix}", label, (409 + (offset + 1) * 20, y, 34, 36),
                     lambda key=key, offset=offset: game.step_dimension(key, offset),
                     enabled=minimum <= value + offset <= maximum,
                     text_size=15)
        s.text(surface, f"{minimum}–{maximum}", (488, y + 18), size=12,
               color=palette.TEXT_MUTED, align="midleft", width=54)
    presets = tuple(size for size in (8, 12, 16) if definition.min_size != definition.max_size
                    and all(low <= size <= high for low, high in zip(definition.min_size, definition.max_size)))
    if presets:
        s.text(surface, t("正方形", "Square sizes"), (620, 276), size=13, align="midtop")
        for size, bounds in zip(presets, distribute((550, 314, 140, 34), len(presets), gap=4)):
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
    master = profile.difficulty_id is DifficultyId.MASTER
    has_versions = supports_ex_experiment(profile)
    description = profile_description(s, profile)
    warning = game.profile_warning(profile)
    note = t("難易度の基準はエンジンごとに異なります。",
             "Difficulty scales differ by engine.")
    body_width = 598
    x = (surface.get_width() - body_width) // 2
    time_heading = s.font(16, False).get_linesize() + 5
    heights = {
        "budget": time_heading + 40 if master else 0,
        "description": s.paragraph_height(description, body_width, size=16),
        "warning": s.paragraph_height(warning, body_width, size=16),
        "versions": 36 if has_versions else 0,
        "advanced": 40 if has_versions and game.picker_details_open else 0,
        "note": s.paragraph_height(note, body_width, size=15),
    }
    rows = {}
    y = 351
    for key, height in heights.items():
        if height:
            rows[key] = pygame.Rect(x, y, body_width, height)
            y += height + 7
    footer = max(y, 629)
    dialog_panel(surface, s, (x - 31, 107, 658, footer + 64 - 107), identifier="profile")
    s.text(surface, t("エンジンと難易度", "AI profile"), (x, 136), size=27, bold=True, width=476)
    s.button(surface, "close-picker", t("戻る", "Back"), (x + 492, 132, 105, 44), game.close_dialog)
    draw_profile_choices(surface, s, pygame.Rect(x, 197, body_width, 142), profile,
                         game.pick_engine, game.pick_difficulty, default_engine=EngineId.EX)
    if master:
        budget_row = rows["budget"]
        s.text(surface, t("探索時間の上限", "Search time limit"), budget_row.topleft, size=16)
        buttons = pygame.Rect(x, budget_row.y + time_heading, body_width, 40)
        for budget, name, bounds in zip(master_ms_options(profile.engine_id), (
            t("短め", "Short"), t("標準", "Standard"), t("長め", "Long"),
        ), distribute(buttons, 3)):
            seconds = f"{budget / 1000:g}"
            label = t(f"{name} {seconds}秒", f"{name} {seconds}s")
            s.button(surface, f"master-budget-{budget}", label, bounds,
                     lambda budget=budget: game.pick_master_budget(budget), selected=profile.budget_ms == budget)
    s.paragraph(surface, description, rows["description"], size=16)
    if warning:
        s.paragraph(surface, warning, rows["warning"], size=16, color=palette.NOTICE)
    if has_versions:
        control, current = split_layout(rows["versions"], 205)
        s.button(surface, "picker-details", t("EXの版を選ぶ", "EX versions"), control, game.toggle_picker_details,
                 selected=game.picker_details_open, text_size=15)
        s.text(surface, ex_edition_label(s, profile), current.midleft, align="midleft", size=15, width=current.width)
        if game.picker_details_open:
            draw_ex_experiment(surface, s, rows["advanced"], profile, game.pick_ex_experiment,
                               choose_native=game.pick_ex_native)
    s.paragraph(surface, note, rows["note"], size=15)
    incompatible = bool(game.profile_incompatibility(profile))
    if profile.engine_id is EngineId.EGAROUCID and warning:
        s.button(surface, "picker-use-ex", t("EXに変更", "Use EX"), (x, footer, 178, 43),
                 lambda: game.pick_engine(EngineId.EX))
    label = t("この設定を選ぶ", "Use profile")
    s.button(surface, "choose-profile", label, (x + 362, footer, 236, 43),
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
