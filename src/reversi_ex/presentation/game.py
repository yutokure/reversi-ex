"""Pygame entry point for the standard game and its study workspace."""

import os
import sys
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from logging import getLogger
from pathlib import Path
from secrets import randbits
from typing import Literal

import pygame

from reversi_ex.ai.native import check_native_installation
from reversi_ex.ai.profiles import (
    EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile, master_ms_options, resolve_profile, set_ex_experiment,
    set_native_ex,
)
from reversi_ex.ai.runtime import SearchReply, SearchRequest, SearchRuntime, capability_reason
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings, ModeSetup
from reversi_ex.application.dungeon import DungeonReply, DungeonRequest, DungeonRuntime
from reversi_ex.application.game import AnimationToken, DungeonSource, GameSession, MatchPhase, StudySource
from reversi_ex.application.match import MatchEnded, MatchEvent, MoveApplied, TurnPassed
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Color, Coordinate, MatchResult, Mode, Position, Victory,
    initial_position, legal_moves, move_at, opponent,
)
from reversi_ex.editor import BoardDraft, DraftState, GenerationSource, TrialStart
from reversi_ex.generation import DungeonProvenance
from reversi_ex.storage.board_records import BoardLibrary, BoardRecord
from reversi_ex.storage.match_records import (
    ExpLedger, TerminalMatchConflict, hide_match_archive, load_match, load_match_by_id, load_mode_setups, match_record_path,
    save_match_by_id, save_mode_setups, settle_match_by_id,
)
from reversi_ex.storage.study_records import StudyLibrary, StudySummary, load_study
from reversi_ex.storage.view_preferences import ViewPreferences, load_view_preferences, save_view_preferences
from reversi_ex.study import StudyDocument, StudyNode, StudyOrigin

from . import palette
from .audio import FeedbackController
from .board_view import square_name
from .camera import BoardCamera, BoardGeometry
from .editor import EditorScreen, copy_board_text, export_board_text, legacy_board_format_note
from .editor_fields import EditorField, position_text_input
from .game_view import draw_game as draw_workspace
from .home_view import draw_home
from .library_view import HomeLibrary
from .motion import MoveAnimation, make_move_animation
from .research import ResearchPanel
from .table_view import BOARD_AREA, color_label, profile_label
from .widgets import CANVAS_SIZE, Skin, Viewport, dialog_panel
from .workspace_layout import WorkspaceLayout, workspace_layout


@dataclass(slots=True)
class Display:
    position: Position
    last: Coordinate | None
    result: MatchResult | None


@dataclass(slots=True)
class LegacyBoardExport:
    position: Position
    move_number: int
    path: Path | None = None


@dataclass(slots=True)
class DimensionEdit:
    axis: Literal["width", "height"]
    field: EditorField
    invalid: bool = False


@dataclass(slots=True)
class SettingsDialog:
    choices: MatchSettings
    live: bool
    resume_on_close: bool
    issues: dict[Color, str] | None = None
    trial: TrialStart | None = None
    study_origin: StudyOrigin | None = None
    dimension_edit: DimensionEdit | None = None


@dataclass(slots=True)
class MatchStudyDialog:
    match_id: str
    choices: tuple[StudySummary | StudyDocument, ...]
    latest_saved: StudyDocument | None
    analysis: AnalysisConfig | None
    match_has_advanced: bool
    error: str = ""
    page: int = 0


def data_directory() -> Path:
    if root := os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME"):
        return Path(root) / "ReversiEX"
    return Path.home() / ".local" / "share" / "ReversiEX"


_ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0), pygame.K_UP: (0, -1), pygame.K_DOWN: (0, 1)}
_DIMENSION_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_RESULT_STATUSES = {"ok", "complete", "partial", "timeout"}
_STUDIES_PER_PAGE = 4
_DEFAULT_KEYS = {"legal_move": "l", "history_first": "home", "history_latest": "end"}
_CAPABILITY_STATUSES = {
    "Egaroucid requires an 8×8 board.": "unsupported_board_size",
    "Egaroucid requires a board without walls.": "unsupported_walls",
    "Egaroucid requires the most-discs victory rule.": "unsupported_victory",
    "Egaroucid requires at least four discs for a nonterminal search.": "outside_eval_domain",
    "Egaroucid does not support the requested scoring policy.": "unsupported_scoring",
}


@lru_cache(maxsize=24)
def _preset(mode: Mode, width: int, height: int, victory: Victory) -> Position:
    return initial_position(mode, width, height, victory=victory)


@lru_cache(maxsize=24)
def _legal_squares(position: Position) -> frozenset[Coordinate]:
    return frozenset(move.coordinate for move in legal_moves(position))


class GameUI:
    """Translate drawing and input into public game, study and storage operations."""

    def __init__(
        self, runtime: SearchRuntime, save_dir: Path, *,
        session: GameSession | None = None, dungeon: DungeonRuntime | None = None, start_home: bool = False,
    ) -> None:
        self.runtime = runtime
        self.save_dir = save_dir
        self.ledger = ExpLedger(save_dir / "exp.json")
        self.preferences_path = save_dir / "view-preferences.json"
        self.preferences_open = False
        self.preferences_controls = False
        self._resume_after_preferences = False
        self.preferences_error = ""
        try:
            self.preferences = load_view_preferences(self.preferences_path)
        except (OSError, ValueError) as error:
            self.preferences = ViewPreferences()
            self.preferences_error = str(error)
        self.session = session if session is not None else GameSession.start(settings=self._next_match_settings(MatchSettings()))
        self.in_home = start_home
        self.has_match = session is not None or not start_home
        self.home_about = False
        self.home_help_topic: str | None = None
        self.home_records: HomeLibrary | None = None
        self.setup_mode = Mode.NORMAL
        self.mode_setups = {mode: ModeSetup.defaults(mode) for mode in Mode}
        self.dungeon = dungeon
        self._generation_request: DungeonRequest | None = None
        self._prepared_dungeon: DungeonReply | None = None
        self._generation_trace: DungeonProvenance | None = None
        self.dungeon_details_open = False
        self.dungeon_details_attempt = 0
        self.research: ResearchPanel | None = None
        self.in_study = False
        self._study_library = StudyLibrary(save_dir)
        self._match_studies: dict[str, ResearchPanel] = {}
        self._edited_study_parents: dict[str, ResearchPanel] = {}
        self._suspended_matches: dict[str, GameSession] = {}
        self.match_study_dialog: MatchStudyDialog | None = None
        self.editor: EditorScreen | None = None
        self.in_editor = False
        self._editor_from_home = False
        self._editor_from_study = False
        self._draft_trial_id: str | None = None
        self._trial_drafts: dict[str, BoardDraft] = {}
        self.settings: SettingsDialog | None = None
        self.picker: tuple[EngineProfile, Color | None] | None = None
        self.picker_details_open = False
        self._picker_profiles: dict[tuple[EngineId, DifficultyId], EngineProfile] = {}
        self.legacy_export: LegacyBoardExport | None = None
        self.skin = Skin(language=self.preferences.language, text_scale=self.preferences.text_scale)
        self.feedback = FeedbackController(self.preferences.volume)
        topology = self.session.displayed.position.topology
        self._match_board_focus: Coordinate = (topology.width // 2 - 1, topology.height // 2 - 1)
        self._study_board_focus: Coordinate = (3, 3)
        self._viewport = Viewport.fit(CANVAS_SIZE)
        self._info_open: bool | None = None
        self.match_tools_open = False
        self._match_camera = BoardCamera(BOARD_AREA, topology)
        self._study_camera: BoardCamera | None = None
        self._study_cursor: StudyNode | None = None
        self._study_animation: MoveAnimation | None = None
        self._pan_button: int | None = None
        self._pan_point: Coordinate | None = None
        self._space_held = False
        self.notice = ""
        self.animation: MoveAnimation | None = None
        self._animation_token: AnimationToken | None = None
        self._match_request: SearchRequest | None = None
        self._match_analysis_stopped = False
        self._reward_error: str | None = None
        self._reload_match_id: str | None = None
        self._now = 0
        analysis = self.session.settings.analysis
        try:
            self.setup_mode, setups = load_mode_setups(self.save_dir / "mode-setups.json")
            self.mode_setups.update(setups)
            analysis = self.setup.settings.analysis
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(
                f"対局設定を読み込めませんでした。 {error}", f"Could not load match setup. {error}",
            )
        self._remember_analysis_selection(analysis)

    @property
    def setup(self) -> ModeSetup:
        return self.mode_setups[self.setup_mode]

    @property
    def setup_position(self) -> Position | None:
        setup = self.setup
        if setup.mode is Mode.DUNGEON:
            return self._prepared_dungeon.position if self._prepared_dungeon is not None else None
        return _preset(setup.mode, setup.width, setup.height, setup.victory)

    @property
    def generating(self) -> bool:
        return self._generation_request is not None

    @property
    def dungeon_trace(self) -> DungeonProvenance | None:
        if self.settings is not None:
            return self._generation_trace if self.setup_mode is Mode.DUNGEON else None
        source = self.session.dungeon_source
        return source.provenance if not self.in_study and source is not None else None

    def open_dungeon_details(self) -> None:
        self.dungeon_details_attempt = 0
        self.dungeon_details_open = True

    def close_dungeon_details(self) -> None:
        self.dungeon_details_open = False
        self.skin.focus = None

    @property
    def can_restore_draft(self) -> bool:
        return self.session.match_id in self._trial_drafts

    @property
    def study(self) -> StudyDocument | None:
        return self.research.document if self.research is not None else None

    @property
    def preview(self) -> Coordinate | None:
        return self.study.origin().preview_move if self.in_study else None

    @property
    def display(self) -> Display:
        if self.in_study:
            study = self.study
            node = study.displayed_node
            return Display(node.position, study.displayed_last_move, node.result)
        entry = self.session.displayed
        return Display(entry.position, entry.last_move.move.coordinate if entry.last_move else None, entry.result)

    @property
    def camera(self) -> BoardCamera:
        camera = self._study_camera if self.in_study else self._match_camera
        camera.configure(self.workspace.board, self.display.position.topology)
        return camera

    @property
    def geometry(self) -> BoardGeometry:
        return self.camera.geometry

    @property
    def board_focus(self) -> Coordinate:
        return self._study_board_focus if self.in_study else self._match_board_focus

    @board_focus.setter
    def board_focus(self, square: Coordinate) -> None:
        if self.in_study:
            self._study_board_focus = square
        else:
            self._match_board_focus = square

    @property
    def minimap_area(self) -> pygame.Rect:
        return self.workspace.overview

    @property
    def compact(self) -> bool:
        bounds = self._viewport.window_rect
        return bounds.width < 1120 or (
            self._viewport.adaptive and (bounds.width * 100 < bounds.height * 136
                                         or (bounds.width < 1200 and self.skin.text_scale >= 1.3))
        )

    @property
    def info_open(self) -> bool:
        return self._info_open if self._info_open is not None else not self.compact

    @property
    def workspace(self) -> WorkspaceLayout:
        return workspace_layout(
            self._viewport.canvas_size, compact=self.compact, info_open=self.info_open, adaptive=self._viewport.adaptive,
        )

    def update_layout(self, viewport: Viewport) -> None:
        if self._viewport != viewport:
            self.skin.cancel_press()
            self._pan_button = self._pan_point = None
            self._viewport = viewport

    def toggle_info(self) -> None:
        self._info_open = not self.info_open
        if self.workspace.panel_page and self.skin.focus == "board":
            self.skin.focus = "show-info"

    def animation_for_display(self, now_ms: int) -> MoveAnimation | None:
        if not self.in_study:
            return self.animation
        study = self.study
        previous, node = self._study_cursor, study.selected_node
        self._study_cursor = node
        if study.preview_position is not None:
            self._study_animation = None
        elif previous is not node:
            self._study_animation = None
            if previous is not None and node.parent_id == previous.node_id and node.move is not None:
                position = previous.position
                if move := move_at(position.topology, position.stones, node.move, position.side_to_move):
                    event = MoveApplied(study.document_id, node.node_id, position.side_to_move, move)
                    self._study_animation = make_move_animation(
                        event, now_ms, self.preferences.motion, reduce_motion=self.preferences.reduce_motion, research=True,
                    )
        if self._study_animation is not None and self._study_animation.finished(now_ms, node.position.topology):
            self._study_animation = None
        return self._study_animation

    def open_preferences(self) -> None:
        self._resume_after_preferences = not (self.in_home or self.in_study) and self.session.phase is MatchPhase.ACTIVE
        if self._resume_after_preferences:
            self.toggle_pause()
        self.preferences_open = True
        self.preferences_controls = False
        self.skin.focus = None

    def close_preferences(self) -> None:
        self.preferences_open = False
        if self._resume_after_preferences:
            self.toggle_pause()
        self._resume_after_preferences = False
        self.skin.focus = None

    def change_preferences(self, **changes: object) -> None:
        preferences = replace(self.preferences, **changes)
        try:
            save_view_preferences(self.preferences_path, preferences)
        except (OSError, ValueError) as error:
            self.preferences_error = str(error)
            return
        self.preferences = preferences
        self.preferences_error = ""
        self.skin.language_id = preferences.language
        self.skin.text_scale = preferences.text_scale
        self.feedback.set_volume(preferences.volume)

    def key_for(self, action: str) -> int:
        name = self.preferences.key_bindings.get(action, _DEFAULT_KEYS[action])
        try:
            return pygame.key.key_code(name)
        except ValueError:
            return pygame.key.key_code(_DEFAULT_KEYS[action])

    def bind_key(self, action: str, key: int) -> None:
        self.change_preferences(key_bindings={**self.preferences.key_bindings, action: pygame.key.name(key)})

    def bind_history(self, first: int, latest: int) -> None:
        self.change_preferences(key_bindings={
            **self.preferences.key_bindings, "history_first": pygame.key.name(first), "history_latest": pygame.key.name(latest),
        })

    def _next_match_settings(self, choices: MatchSettings) -> MatchSettings:
        return replace(choices, analysis=replace(choices.analysis, visible=self.preferences.show_match_analysis))

    def _new_study(self, document: StudyDocument) -> StudyDocument:
        document.set_analysis_config(replace(document.analysis_config, visible=self.preferences.show_study_analysis))
        return document

    @property
    def markers(self) -> frozenset[Coordinate]:
        view = self.display
        if view.result is not None or self.preview is not None:
            return frozenset()
        if not self.in_study and (self.animation or self.paused or not self.session.at_latest):
            return frozenset()
        return _legal_squares(view.position)

    @property
    def active_color(self) -> Color | None:
        return self.display.position.side_to_move if self.display.result is None else None

    @property
    def paused(self) -> bool:
        return self.session.phase is MatchPhase.PAUSED or self.match_study_dialog is not None

    @property
    def heading(self) -> str:
        t = self.skin.language
        if self.in_study:
            return t("局面研究", "Study")
        if self.display.result is not None:
            return t("対局結果", "Match result")
        if not self.session.at_latest:
            return t("棋譜を閲覧中", "Move history")
        color = color_label(self.skin, self.display.position.side_to_move)
        return t(f"{color}の手番", f"{color} turn")

    def owner(self, color: Color) -> str:
        t = self.skin.language
        if self.in_study:
            return t("実石数", "Actual discs")
        seat = self.session.settings.seat(color)
        return profile_label(seat.profile) if seat is not None else t("人間", "Human")

    @property
    def can_change_seats(self) -> bool:
        return self.session.at_latest and self.session.phase in (MatchPhase.ACTIVE, MatchPhase.PAUSED) and (
            self.session.settings.black is not None or self.session.settings.white is not None
        )

    @property
    def _seat_failure(self) -> SearchReply | None:
        reply = self.session.ai_reply
        if reply is not None and reply.status == "native_preparing":
            return None
        if reply is not None and (reply.status not in _RESULT_STATUSES or not reply.result or not reply.result.candidates):
            return reply
        return None

    @property
    def can_retry_ex(self) -> bool:
        failure = self._seat_failure
        return bool(self.can_change_seats and failure is not None and failure.request.profile.engine_id is EngineId.EX)

    @property
    def can_switch_failed_seat(self) -> bool:
        failure = self._seat_failure
        return self.can_change_seats and (
            bool(self.session.latest.last_move is None and self.session.start_issue())
            or (failure is not None and failure.request.profile.engine_id is EngineId.EGAROUCID)
        )

    @property
    def match_status(self) -> str:
        t = self.skin.language
        view = self.display
        if view.result is not None:
            winner = view.result.winner
            color = color_label(self.skin, winner) if winner is not None else ""
            summary = t(f"{color}の勝ち", f"{color} wins") if winner is not None else t("引き分け", "Draw")
            if self.session.reward is not None:
                summary += f"   ·   EXP +{self.session.reward.exp}"
            if self._reward_error is not None:
                summary += "   ·   " + self._reward_error
            return summary
        event = self.session.displayed.event
        passed = ""
        if isinstance(event, TurnPassed):
            color = color_label(self.skin, event.color)
            passed = t(f"{color}は合法手がなくパス。", f"{color} passed with no legal move. ")
        if not self.session.at_latest:
            return passed + t("最新へ戻ると対局を再開できます。", "Go to the latest position to continue the match.")
        if self._seat_failure is not None:
            return passed + self._reply_status(self._seat_failure)
        if self.session.latest.last_move is None and (issue := self.session.start_issue()):
            return passed + self.capability_text(issue)
        if self.session.phase is MatchPhase.STOPPED:
            return passed + t("対局は終了しました。", "The match has stopped.")
        if self.paused:
            return passed + t("対局は一時停止中です。", "The match is paused.")
        if self.session.ai_reply is not None and self.session.ai_reply.status == "native_preparing":
            return passed + self._reply_status(self.session.ai_reply)
        if self.session.ex_preparing:
            return passed + t("EXを準備中…", "Preparing EX…")
        if self.animation is not None:
            if self.animation.reduced:
                return passed + t("着手を表示中", "Showing the move")
            return passed + t("石を反転中  ·  Space で省略", "Flipping discs  ·  Space to skip")
        if (seat := self.session.settings.seat(view.position.side_to_move)) is not None:
            profile = profile_label(seat.profile)
            return passed + t(f"{profile} が思考中…", f"{profile} is thinking…")
        return passed + t("目印のあるマスに着手できます。", "Place a disc on a marked square.")

    @property
    def match_status_color(self) -> str:
        return palette.NOTICE if self.can_switch_failed_seat or self._seat_failure or self._reward_error else palette.TEXT_MUTED

    @property
    def analysis_config(self) -> AnalysisConfig:
        return self.study.analysis_config if self.in_study else self.session.settings.analysis

    @property
    def match_analysis_view(self) -> Color:
        settings = self.session.settings
        if settings.black is not None and settings.white is None:
            return Cell.WHITE
        return Cell.BLACK

    @property
    def analysis_reply(self) -> SearchReply | None:
        return self.research.analysis.current_reply if self.in_study else self.session.analysis_reply

    @property
    def analysis_pending(self) -> bool:
        if self.in_study:
            return self.research.analysis.current_pending
        reply = self.analysis_reply
        if reply is not None:
            return reply.status == "native_preparing"
        return self.session.analysis_request is not None

    @property
    def analysis_status(self) -> str:
        if self.analysis_reply is not None:
            return self._reply_status(self.analysis_reply)
        if self.analysis_pending:
            return self.skin.language("この局面を解析中…", "Analyzing this position…")
        return self.skin.language("現在の局面を解析できます。", "Analyze the displayed position.")

    def _engine_status_text(self, status: str) -> str:
        t = self.skin.language
        reasons = {
            "unsupported_level": ("この難易度はネイティブ版で未実装です。", "This native level is not implemented."),
            "unsupported_search_mode": ("このネイティブ探索方式は未実装です。", "This native search mode is not implemented."),
            "unsupported_board_size": ("Egaroucidには8×8の盤面が必要です。", "Egaroucid requires an 8×8 board."),
            "unsupported_walls": ("Egaroucidは壁のある盤面に対応していません。", "Egaroucid requires a board without walls."),
            "unsupported_victory": ("Egaroucidには多数勝利が必要です。", "Egaroucid requires the most-discs victory rule."),
            "unsupported_book_policy": ("この定石設定には対応していません。", "The native engine does not support this book policy."),
            "unsupported_scoring": ("この採点法には対応していません。", "The native engine does not support this scoring policy."),
            "bridge_missing": ("ネイティブ実行ファイルが見つかりません。", "The native executable is missing."),
            "eval_initialization_failed": ("ネイティブ評価資産を読み込めません。", "Native evaluation assets could not be loaded."),
            "book_initialization_failed": ("ネイティブ定石資産を読み込めません。", "The native book could not be loaded."),
            "launch_failed": ("ネイティブの起動に失敗しました。", "The native engine could not start."),
            "native_preparing": ("Egaroucidを準備中です。", "Preparing Egaroucid."),
            "startup_timeout": ("ネイティブの起動が時間切れになりました。", "The native engine timed out during startup."),
            "cpu_unsupported": ("このCPUはネイティブエンジンに非対応です。", "The native engine does not support this CPU."),
            "outside_eval_domain": ("この局面はネイティブ評価の対象外です。", "Position is outside the native evaluation domain."),
            "preempted": ("対局探索を優先しました。", "Match search took priority."),
            "timeout": ("制限時間内に評価を得られませんでした。", "No evaluation was completed within the time limit."),
        }
        return t(*reasons[status]) if status in reasons else status.replace("_", " ")

    def capability_text(self, reason: str) -> str:
        status = _CAPABILITY_STATUSES.get(reason)
        return self._engine_status_text(status) if status is not None else reason

    def _reply_status(self, reply: SearchReply) -> str:
        t = self.skin.language
        profile = profile_label(reply.request.profile)
        result = reply.result
        status = reply.status
        if result is None or result.value_kind == "uncomputed":
            detail = self.capability_text(reply.error) if reply.error else self._engine_status_text(status)
            return f"{profile} · {detail}"

        source = {"rules": t("共通ルール", "Rules"), "book": t("定石", "Book"), "search": t("探索", "Search")}
        details = [source.get(result.source, result.source)]
        if result.depth is not None and result.source != "rules":
            details.append(t(f"深さ {result.depth}", f"Depth {result.depth}"))
        if status in {"partial", "timeout"}:
            details.append(t("完了した範囲の評価", "Last completed evaluation"))
        if getattr(result, "preliminary", False):
            details.append(t("予備比較", "Preliminary comparison"))
        elif result.completeness and result.completeness.startswith("level_"):
            details.append(f"Lv{result.completeness.removeprefix('level_')}")
        if result.passed is not None:
            color = color_label(self.skin, result.passed)
            details.append(t(f"{color}がパス", f"{color} passed"))
        return "  ·  ".join(details)

    def update(self, now_ms: int) -> None:
        self._now = now_ms
        if self.generating:
            self._poll_generation()
        if self.in_editor or self.in_home:
            return
        if self.in_study:
            if self.settings is None:
                self.research.update()
            return
        if self.preferences_open:
            return
        self.feedback.update(now_ms)
        if self.animation is not None:
            if self._animation_token != self.session.animation_token:
                self._clear_animation()
            elif self.animation.finished(now_ms, self.session.latest.position.topology):
                self.skip_animation()
        self._animate_events(self.session.update(self.runtime))
        self._match_request = self.session.analysis_request
        if (self._match_request is None and not self._match_analysis_stopped and self.analysis_config.visible
                and self.session.phase in (MatchPhase.ACTIVE, MatchPhase.FINISHED)):
            self._match_request = self.session.request_analysis(self.runtime)

    def _animate_events(self, events: tuple[MatchEvent, ...]) -> None:
        skip_token = None
        for event in events:
            if isinstance(event, MoveApplied):
                self.notice = ""
                token = self.session.animation_token
                if token is not None and (token.match_id, token.move_sequence) == (event.match_id, event.sequence):
                    self.animation = make_move_animation(
                        event, self._now, self.preferences.motion, reduce_motion=self.preferences.reduce_motion,
                    )
                    if self.animation is None:
                        skip_token = token
                    else:
                        self._animation_token = token
                self.feedback.start_move(event, self._now, flip_delay_ms=self.animation.placement_ms if self.animation else 0)
                self._reset_match_analysis_control()
        if events:
            self._persist_terminal_match()
        if skip_token is not None:
            self._animate_events(self.session.finish_animation(skip_token))

    def _clear_animation(self, *, reset_move: bool = False) -> None:
        self.animation = None
        self._animation_token = None
        self.feedback.clear(reset_move=reset_move)

    def _reset_match_analysis_control(self) -> None:
        self._match_request = None
        self._match_analysis_stopped = False

    def skip_animation(self) -> None:
        if self.in_study:
            self._study_animation = None
            return
        token = self._animation_token
        self._clear_animation()
        if token is not None:
            self._animate_events(self.session.finish_animation(token))

    def play_square(self, square: Coordinate) -> None:
        if self.in_study:
            self.research.preview_move(square)
        elif self.session.can_move:
            if square in self.markers:
                self._animate_events(self.session.submit_move(square))
            else:
                self.notice = self.skin.language("そこには着手できません。", "That square is not a legal move.")

    def toggle_pause(self) -> None:
        if self.paused:
            self.session.resume()
        else:
            self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()

    def _prepare_match_switch(
        self, *, preserve: bool = False, incoming: GameSession | None = None,
    ) -> bool | None:
        if not self.has_match:
            return False
        outgoing = self.session
        if (incoming is not None and incoming is not outgoing and incoming.match_id == outgoing.match_id
                and incoming.phase is MatchPhase.FINISHED):
            return False
        preserve = preserve or outgoing.study_source is not None or outgoing.mode is Mode.SANDBOX or any(
            panel.document.source_match_id == outgoing.match_id for panel in self._match_studies.values()
        )
        if outgoing.phase is MatchPhase.FINISHED:
            if not self._persist_terminal_match():
                return None
        elif preserve and not self._archive_match():
            return None
        return preserve

    def _replace_match(self, game: GameSession, *, preserve_previous: bool) -> None:
        self._cancel_generation()
        self._finish_dimension_edit(commit=False)
        self.picker = None
        self.match_study_dialog = None
        self.settings = None
        if self.research is not None:
            self.research.stop()
        if self.session is not game:
            if preserve_previous and self.session.match_id != game.match_id:
                self.session.suspend()
                self._suspended_matches[self.session.match_id] = self.session
            else:
                self.session.end()
        self.session = game
        self.skin.begin(self.skin.pointer)
        self.match_tools_open = False
        self._suspended_matches.pop(game.match_id, None)
        game.activate()
        self.in_home = self.in_study = self.in_editor = False
        self.has_match = True
        topology = game.displayed.position.topology
        self._match_camera = BoardCamera(BOARD_AREA, topology)
        self.board_focus = (topology.width // 2 - 1, topology.height // 2 - 1)
        self._clear_animation(reset_move=True)
        self._reset_match_analysis_control()
        self._reward_error = None
        self._reload_match_id = None

    def rematch(self) -> None:
        self._restart_match(from_history=False)

    def regenerate_dungeon(self) -> None:
        self.open_setup()
        if self.setup_mode is not Mode.DUNGEON:
            self.select_mode(Mode.DUNGEON)
        position = self.session.initial_position
        self.change_dimensions(position.topology.width, position.topology.height)
        self.select_victory(position.victory)
        self.settings.choices = self.session.settings
        self.confirm_setup()

    def open_setup(self) -> None:
        self._open_settings(live=False)

    def start_standard_match(self) -> None:
        """Start the standard opening without overwriting the saved setup."""
        candidate = GameSession.start(initial_position(), settings=self._next_match_settings(MatchSettings()))
        if (preserve := self._prepare_match_switch(preserve=False)) is not None:
            self._replace_match(candidate, preserve_previous=preserve)

    def open_seats(self) -> None:
        self._open_settings(live=True)

    def _open_settings(self, *, live: bool) -> None:
        self._finish_dimension_edit(commit=False)
        active = not (self.in_study or self.in_home) and self.session.phase is MatchPhase.ACTIVE
        if active:
            self.session.suspend()
            self._clear_animation()
            self._reset_match_analysis_control()
        if self.in_study:
            self.research.stop()
        choices = self.session.settings if live else self._next_match_settings(self.setup.settings)
        self.settings = SettingsDialog(choices, live, active)
        self.notice = ""

    def close_dialog(self) -> None:
        if self.picker is not None:
            self.picker = None
        elif self.settings is not None:
            self._finish_dimension_edit(commit=False)
            if self.settings.trial is not None:
                self.editor.draft.return_to_draft()
            elif not self.settings.live and self.settings.study_origin is None:
                self._cancel_generation()
                self._remember_setup()
                self._persist_setups()
            if self.settings.resume_on_close:
                self.session.activate()
            self.settings = None

    def reset_setup(self) -> None:
        self._cancel_generation()
        self.mode_setups = {mode: ModeSetup.defaults(mode) for mode in Mode}
        self.setup_mode = Mode.NORMAL
        self.settings.choices = self._next_match_settings(MatchSettings())
        self._clear_setup_issue()

    def _remember_setup(self) -> None:
        choices = replace(self.settings.choices, analysis=self.setup.settings.analysis)
        self.mode_setups[self.setup_mode] = replace(self.setup, settings=choices)

    def _remember_analysis_selection(self, config: AnalysisConfig) -> None:
        """Use one match analysis selection for all modes and keep the save format."""
        for mode, setup in self.mode_setups.items():
            self.mode_setups[mode] = replace(setup, settings=replace(setup.settings, analysis=config))

    def _persist_setups(self) -> None:
        try:
            save_mode_setups(self.save_dir / "mode-setups.json", self.setup_mode, self.mode_setups)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(
                f"対局設定を保存できませんでした。 {error}", f"Could not save match setup. {error}",
            )

    def select_mode(self, mode: Mode) -> None:
        if mode is self.setup_mode:
            return
        self._remember_setup()
        self._cancel_generation()
        self.setup_mode = mode
        self.settings.choices = self._next_match_settings(self.setup.settings)
        self._clear_setup_issue()

    def change_dimensions(self, width: int, height: int) -> None:
        self._change_board_setup(width=width, height=height)

    def step_dimension(self, axis: Literal["width", "height"], delta: int) -> None:
        definition = MODE_DEFINITIONS[self.setup_mode]
        index = 0 if axis == "width" else 1
        value = getattr(self.setup, axis) + delta
        if definition.min_size[index] <= value <= definition.max_size[index]:
            self._change_board_setup(**{axis: value})

    def edit_dimension(self, axis: Literal["width", "height"]) -> None:
        dialog = self.settings
        key = f"dimension-{axis}"
        self.skin.focus = key
        if dialog.dimension_edit is None:
            field = EditorField("", 16, str(getattr(self.setup, axis)), multiline=True)
            dialog.dimension_edit = DimensionEdit(axis, field)
            pygame.key.start_text_input()
        self._position_dimension_input(self._viewport)

    def _position_dimension_input(self, viewport: Viewport) -> None:
        if self.settings is not None and (edit := self.settings.dimension_edit) is not None:
            key = f"dimension-{edit.axis}"
            if bounds := next((button.rect for button in self.skin.buttons if button.key == key), None):
                position_text_input(bounds, viewport)

    def _finish_dimension_edit(self, *, commit: bool) -> bool:
        dialog = self.settings
        if dialog is None or (edit := dialog.dimension_edit) is None:
            return True
        if commit:
            value = edit.field.text.translate(_DIMENSION_DIGITS)
            definition = MODE_DEFINITIONS[self.setup_mode]
            index = 0 if edit.axis == "width" else 1
            if (len(value) > 2 or not value.isascii() or not value.isdecimal()
                    or not definition.min_size[index] <= int(value) <= definition.max_size[index]):
                edit.invalid = True
                return False
            self._change_board_setup(**{edit.axis: int(value)})
        dialog.dimension_edit = None
        pygame.key.stop_text_input()
        return True

    def select_victory(self, victory: Victory) -> None:
        self._change_board_setup(victory=victory)

    def _change_board_setup(self, **changes) -> None:
        try:
            setup = replace(self.setup, **changes)
        except ValueError as error:
            self.notice = str(error)
            return
        if setup != self.setup:
            self._cancel_generation()
            self.mode_setups[self.setup_mode] = setup
            self._clear_setup_issue()

    def _clear_setup_issue(self) -> None:
        self.settings.issues = None
        self.notice = ""

    def choose_owner(self, color: Color, *, ai: bool) -> None:
        choices = self.settings.choices
        previous = choices.seat(color)
        seat = (previous or AiSeatConfig.choose(EngineId.EX, DifficultyId.NORMAL)) if ai else None
        if self.generating and seat != previous:
            self._cancel_generation()
        self.settings.choices = replace(choices, **{color.name.lower(): seat})
        self._clear_setup_issue()

    def choose_match_type(self, ai_count: int) -> None:
        settings = self.settings.choices
        human_is_white = ai_count == 1 and settings.black is not None and settings.white is None
        self.choose_owner(Cell.BLACK, ai=ai_count == 2 or human_is_white)
        self.choose_owner(Cell.WHITE, ai=ai_count != 0 and not human_is_white)

    def open_seat_profile(self, color: Color) -> None:
        if self.generating:
            self._cancel_generation()
        self._open_profile(self.settings.choices.seat(color).profile, color)

    def open_analysis_profile(self) -> None:
        self._open_profile(self.analysis_config.profile, None)

    def _open_profile(self, profile: EngineProfile, target: Color | None) -> None:
        self._picker_profiles.clear()
        self.picker_details_open = False
        self.picker = profile, target

    def toggle_picker_details(self) -> None:
        self.picker_details_open = not self.picker_details_open

    def _pick_profile(self, engine: EngineId, difficulty: DifficultyId) -> None:
        profile, target = self.picker
        self._picker_profiles[profile.engine_id, profile.difficulty_id] = profile
        selected = self._picker_profiles.get((engine, difficulty))
        self.picker = (selected if selected is not None else resolve_profile(engine, difficulty)), target

    def pick_engine(self, engine: EngineId) -> None:
        profile, _ = self.picker
        if engine is not profile.engine_id:
            self._pick_profile(engine, profile.difficulty_id)

    def pick_difficulty(self, difficulty: DifficultyId) -> None:
        profile, _ = self.picker
        if difficulty is not profile.difficulty_id:
            self._pick_profile(profile.engine_id, difficulty)

    def pick_master_budget(self, budget_ms: int) -> None:
        profile, target = self.picker
        if profile.difficulty_id is DifficultyId.MASTER and budget_ms in master_ms_options(profile.engine_id):
            self.picker = replace(profile, budget_ms=budget_ms), target

    def pick_ex_experiment(self, enabled: bool) -> None:
        if self.picker is not None:
            profile, target = self.picker
            self.picker = set_ex_experiment(profile, enabled), target

    def pick_ex_native(self) -> None:
        if self.picker is not None:
            profile, target = self.picker
            self.picker = set_native_ex(profile), target

    def _profile_position(self) -> Position | None:
        dialog = self.settings
        if dialog is not None and not dialog.live:
            origin = dialog.trial or dialog.study_origin
            return origin.position if origin is not None else self.setup_position
        return self.display.position

    def profile_incompatibility(self, profile: EngineProfile) -> str:
        if profile.engine_id is EngineId.EX:
            return ""
        position = self._profile_position()
        reason = (capability_reason(position, profile) if position is not None
                  else "Egaroucid requires a board without walls.")
        return self.capability_text(reason) if reason else ""

    def profile_warning(self, profile: EngineProfile) -> str:
        if reason := self.profile_incompatibility(profile):
            return reason
        if profile.engine_version == EX_NATIVE_VERSION and self.runtime.ex_fallback_only():
            return self.skin.language(
                "EXのネイティブ版を利用できないため、Python版で探索します。",
                "The EX native backend is unavailable. EX will search with its Python backend.",
            )
        if (position := self._profile_position()) is None:
            return ""
        status = self.runtime.native_profile_status(position, profile)
        return "" if status is None else self._engine_status_text(status)

    def apply_profile(self, profile: EngineProfile, target: Color | None) -> None:
        if self.profile_incompatibility(profile):
            return
        self.picker = None
        if target is None:
            config = self.analysis_config
            scoring_id = config.scoring_id
            if profile.engine_id is not config.profile.engine_id and (
                profile.engine_id is not EngineId.EX or scoring_id != "actual_discs"
            ):
                scoring_id = None
            self._change_analysis(replace(config, profile=profile, scoring_id=scoring_id))
        else:
            self.settings.choices = replace(self.settings.choices, **{target.name.lower(): AiSeatConfig(profile)})
            self._clear_setup_issue()

    def confirm_setup(self) -> None:
        if not self._finish_dimension_edit(commit=True):
            return
        dialog = self.settings
        if dialog.live:
            for color in (Cell.BLACK, Cell.WHITE):
                if (seat := dialog.choices.seat(color)) is not None:
                    self.session.change_ai(color, seat)
            self.close_dialog()
            self.notice = ""
            return
        if self.generating:
            return
        if dialog.trial is not None:
            self._accept_setup_candidate(self._trial_candidate(dialog.trial, dialog.choices))
            return
        if dialog.study_origin is not None:
            if not self.in_study or dialog.study_origin != self.study.origin():
                self.close_dialog()
                return
            self._accept_setup_candidate(self._study_candidate(dialog.study_origin, dialog.choices))
            return
        if self.setup_mode is Mode.SANDBOX:
            self.open_editor_from_setup()
            return
        position = self.setup_position
        if position is None:
            self._start_generation()
            return
        source = self._prepared_dungeon.source if self._prepared_dungeon is not None else None
        self._start_from_setup(position, source=source)

    def _start_from_setup(self, position: Position, *, source: DungeonSource | None = None) -> bool:
        try:
            candidate = GameSession.start(
                position, settings=self.settings.choices, mode=self.setup_mode, dungeon_source=source,
            )
        except ValueError as error:
            self.notice = str(error)
            return False
        return self._accept_setup_candidate(candidate)

    def _accept_setup_candidate(self, candidate: GameSession) -> bool:
        if issues := candidate.start_issues():
            self.settings.issues = issues
            self.notice = ""
            return False
        self.notice = ""
        dialog = self.settings
        preserve = self._prepare_match_switch(preserve=dialog.study_origin is not None)
        if preserve is None:
            return False
        if dialog.study_origin is not None and not self._preserve_inactive_study_source():
            return False
        if dialog.trial is not None:
            self._remember_editor_setup(candidate.settings)
            self._draft_trial_id = candidate.match_id
            self._trial_drafts[candidate.match_id] = deepcopy(self.editor.draft)
        elif dialog.study_origin is None:
            self._remember_setup()
            self._persist_setups()
        self._replace_match(candidate, preserve_previous=preserve)
        return True

    def switch_setup_to_ex(self) -> None:
        dialog = self.settings
        for color in dialog.issues or ():
            selected = dialog.choices.seat(color).profile
            seat = AiSeatConfig.choose(EngineId.EX, selected.difficulty_id)
            dialog.choices = replace(dialog.choices, **{color.name.lower(): seat})
        self._clear_setup_issue()
        self.confirm_setup()

    def _start_generation(self) -> None:
        if self.dungeon is None:
            self.notice = self.skin.language("ダンジョン生成を利用できません。", "Dungeon generation is unavailable.")
            return
        setup = self.setup
        seed = randbits(32)
        if self.session.dungeon_source is not None and seed == self.session.dungeon_source.seed:
            seed ^= 1
        request = DungeonRequest(setup.width, setup.height, seed, setup.victory)
        self.dungeon.submit(request)
        self._generation_request = request
        self._generation_trace = None
        self.notice = ""

    def _cancel_generation(self) -> None:
        if self.generating:
            self.dungeon.cancel()
        self._generation_request = self._prepared_dungeon = None
        self._generation_trace = None
        self.dungeon_details_open = False

    def _poll_generation(self) -> None:
        request = self._generation_request
        reply = self.dungeon.poll(request)
        if reply is None or reply.request != request:
            return
        self._generation_request = None
        self._generation_trace = reply.provenance
        if reply.error is not None:
            self.notice = reply.error
            return
        position = reply.position
        if (position is None or reply.source is None or reply.source.seed != request.seed
                or (position.topology.width, position.topology.height, position.victory) != (
                    request.width, request.height, request.victory
                ) or position.side_to_move is not Cell.BLACK):
            self.notice = self.skin.language("生成された盤面が設定と一致しません。", "The generated board does not match the setup.")
            return
        try:
            self._prepared_dungeon = replace(reply, source=replace(reply.source, provenance=reply.provenance))
        except ValueError as error:
            self.notice = str(error)
            return
        self.confirm_setup()

    def open_editor_from_setup(self) -> None:
        if not self._checkpoint_foreground_match():
            return
        choices = self.settings.choices
        position = self.setup_position
        player = Cell.WHITE if choices.black is not None and choices.white is None else Cell.BLACK
        if self.editor is None:
            self._create_editor(BoardDraft(position, player_color=player))
        else:
            draft = self.editor.draft
            draft.return_to_draft()
            draft.set_player_color(player)
            self.editor.request_resize(self.setup.width, self.setup.height)
            draft.set_victory(self.setup.victory)
        self._remember_setup()
        self._persist_setups()
        self.settings = None
        self._show_editor()

    def _create_editor(self, draft: BoardDraft) -> None:
        self.editor = EditorScreen(
            draft, BoardLibrary(self.save_dir / "boards"), on_trial=self.play_editor_trial, on_exit=self.exit_editor,
            skin=self.skin, on_study=self.study_edited_position,
        )

    def _show_editor(self) -> None:
        self._editor_from_study = self.in_study
        self._editor_from_home = self.in_home
        self.in_home = False
        if self.in_study:
            self.research.stop()
        self.session.suspend()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.in_editor = True

    def open_editor(self) -> None:
        if not self._checkpoint_foreground_match():
            return
        self._select_trial_draft()
        if self.editor is None:
            setup = self.mode_setups[Mode.SANDBOX]
            choices = setup.settings
            player = Cell.WHITE if choices.black is not None and choices.white is None else Cell.BLACK
            self._create_editor(BoardDraft(_preset(setup.mode, setup.width, setup.height, setup.victory),
                                           player_color=player))
        self.editor.draft.return_to_draft()
        self._show_editor()

    def _select_trial_draft(self) -> None:
        identity = self.session.match_id
        if (draft := self._trial_drafts.get(identity)) is not None and (
            self.editor is None or identity != self._draft_trial_id or not self.editor.draft.in_trial
        ):
            self._create_editor(deepcopy(draft))
            self._draft_trial_id = identity

    def exit_editor(self) -> None:
        self._remember_editor_setup(self._trial_settings(self.editor.draft.state.player_color))
        self.in_editor = False
        self.in_home = self._editor_from_home
        self.in_study = self._editor_from_study
        if self.in_study:
            self.research.update()
        elif not self.in_home and self.has_match:
            self.session.activate()

    def _remember_editor_setup(self, settings: MatchSettings) -> None:
        position = self.editor.draft.position
        topology = position.topology
        self.mode_setups[Mode.SANDBOX] = ModeSetup(
            Mode.SANDBOX, topology.width, topology.height, position.victory,
            replace(settings, analysis=self.setup.settings.analysis),
        )
        self._persist_setups()

    def edit_match_position(self) -> None:
        if not self._checkpoint_foreground_match():
            return
        if self.session.match_id != self._draft_trial_id:
            self._select_trial_draft()
        position = self.session.displayed.position
        source = self.session.dungeon_source
        generation = None
        if source is not None and source.generator_version is not None:
            generation = GenerationSource(source.generator_id, source.generator_version, source.seed)
        elif self.editor is not None and self.session.match_id == self._draft_trial_id:
            generation = self.editor.draft.state.generation
        self._edit_position(position, generation=generation)

    def edit_study_position(self, origin: StudyOrigin) -> None:
        self._edit_position(origin.position)

    def study_edited_position(self, draft: DraftState) -> None:
        parent = self.research if self._editor_from_study else None
        position = draft.position.with_turn(draft.starting_color or draft.player_color)
        document = StudyDocument(position, mode=Mode.SANDBOX,
                                 metadata=parent.document.metadata if parent is not None else None)
        if parent is not None:
            self._edited_study_parents[document.document_id] = parent
        self.in_editor = False
        self._open_study(self._new_study(document))

    @property
    def can_return_to_unedited_study(self) -> bool:
        return self.in_study and self.study.document_id in self._edited_study_parents

    def return_to_unedited_study(self) -> None:
        if self.can_return_to_unedited_study:
            self._activate_study(self._edited_study_parents[self.study.document_id])

    def _edit_position(self, position: Position, *, generation: GenerationSource | None = None) -> None:
        if self.editor is None:
            self._create_editor(BoardDraft(position, starting_color=position.side_to_move, generation=generation))
        else:
            self.editor.draft.return_to_draft()
            self.editor.draft.edit_displayed(position, generation=generation)
        self.editor.board.fit()
        self._show_editor()

    def copy_match_position(self) -> None:
        t = self.skin.language
        try:
            copy_board_text(self.session.displayed.position)
        except pygame.error as error:
            self.notice = t(f"盤面をコピーできませんでした。 {error}", f"Could not copy the board. {error}")
        else:
            turn = self._displayed_move_number()
            self.notice = t(f"第{turn}手の盤面をコピーしました。", f"Copied the board after move {turn}.") + " " + (
                legacy_board_format_note(self.skin)
            )

    def _displayed_move_number(self) -> int:
        return sum(isinstance(event, MoveApplied) for event in self.session.events[:self.session.displayed.sequence])

    def open_legacy_export(self) -> None:
        self.legacy_export = LegacyBoardExport(self.session.displayed.position, self._displayed_move_number())
        self.skin.focus = None
        self.notice = ""

    def close_legacy_export(self) -> None:
        self.legacy_export = None
        self.skin.focus = None
        self.notice = ""

    def export_match_position(self) -> None:
        export = self.legacy_export
        try:
            export.path = export_board_text(export.position, self.save_dir / "exports",
                                            name=f"ex-move-{export.move_number}")
        except OSError as error:
            self.notice = self.skin.language(
                f"旧EXテキストを保存できませんでした。 {error}", f"Could not save the legacy EX text. {error}",
            )
        else:
            self.notice = ""

    @staticmethod
    def _trial_candidate(trial: TrialStart, choices: MatchSettings) -> GameSession:
        return GameSession.start_trial(trial.position, settings=choices, starting_color=trial.starting_color)

    def _trial_settings(self, player: Color) -> MatchSettings:
        choices = self.mode_setups[Mode.SANDBOX].settings
        if (choices.black is None) != (choices.white is None):
            ai = choices.black or choices.white
            seats = {player: None, opponent(player): ai}
            choices = replace(choices, black=seats[Cell.BLACK], white=seats[Cell.WHITE])
        return choices

    def play_editor_trial(self, trial: TrialStart) -> None:
        choices = self._next_match_settings(self._trial_settings(trial.player_color))
        self._begin_derived(self._trial_candidate(trial, choices), trial=trial)

    @staticmethod
    def _study_match_mode(origin: StudyOrigin) -> Mode:
        if origin.mode is not None:
            return origin.mode
        topology = origin.position.topology
        return Mode.NORMAL if max(topology.width, topology.height) <= 32 else Mode.SANDBOX

    def _study_candidate(self, origin: StudyOrigin, choices: MatchSettings) -> GameSession:
        return GameSession.start(
            origin.position, settings=choices, mode=self._study_match_mode(origin),
            study_source=StudySource(origin.document_id, origin.node_id, origin.preview_move),
        )

    def play_study_position(self, origin: StudyOrigin) -> None:
        if not self.in_study or origin != self.study.origin() or not origin.can_start_match:
            return
        source_id = self.study.source_match_id
        try:
            source = self._resolve_match(source_id) if source_id is not None else None
        except (OSError, ValueError):
            source = None
        if source is None:
            setup = self.mode_setups[self._study_match_mode(origin)]
            self.settings = SettingsDialog(self._next_match_settings(setup.settings), False, False, study_origin=origin)
            self.notice = self.skin.language(
                "この局面から始める対局の担当とAIを確認してください。" if source_id is None else
                "元の対局を読み込めません。新しい対局の担当とAIを確認してください。",
                "Confirm the seats and AI for this position." if source_id is None else
                "The source match is unavailable. Confirm the seats and AI for the new match.",
            )
            return
        choices = self._next_match_settings(source.settings)
        self._begin_derived(self._study_candidate(origin, choices), origin=origin)

    def _begin_derived(
        self, candidate: GameSession, *, trial: TrialStart | None = None, origin: StudyOrigin | None = None,
    ) -> None:
        self.settings = SettingsDialog(candidate.settings, False, False, trial=trial, study_origin=origin)
        self._accept_setup_candidate(candidate)

    def _resolve_match(self, match_id: str, *, checkpoint: GameSession | None = None) -> GameSession:
        held = (self.session if self.has_match and self.session.match_id == match_id
                else self._suspended_matches.get(match_id))
        return load_match_by_id(self.save_dir, match_id, ledger=self.ledger, checkpoint=checkpoint, held=held)

    def _save_owned_match(self, game: GameSession, *, checkpoint: bool = False, settle: bool = False) -> None:
        try:
            save_match_by_id(self.save_dir, game, ledger=self.ledger, checkpoint=checkpoint, settle=settle)
        except TerminalMatchConflict as error:
            if game is self.session:
                self._reload_match_id = game.match_id
                raise ValueError(self.skin.language(
                    "この対局には別の終局棋譜が保存されています。「読込」でその棋譜を開けます。",
                    f"{error} Use Load to reopen the saved match.",
                )) from error
            raise

    def _archive_match(self) -> bool:
        try:
            self._save_owned_match(self.session)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"対局を保存できませんでした。 {error}", f"Could not save the match. {error}")
            return False
        return True

    def _checkpoint_foreground_match(self) -> bool:
        if not self.has_match or self.in_home or self.in_study or self.in_editor:
            return True
        if self.session.phase is MatchPhase.FINISHED:
            return self._persist_terminal_match()
        if self.session.mode is Mode.SANDBOX:
            return self._archive_match()
        return True

    def _preserve_inactive_study_source(self) -> bool:
        source_id = self.study.source_match_id
        if source_id is None or (self.has_match and self.session.match_id == source_id):
            return True
        try:
            source = self._resolve_match(source_id)
        except FileNotFoundError:
            return True
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"元の対局を読み込めませんでした。 {error}", f"Could not load the source match. {error}")
            return False
        try:
            self._save_owned_match(source)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"元の対局を保存できませんでした。 {error}", f"Could not save the source match. {error}")
            return False
        return True

    def switch_failed_seat(self) -> None:
        if self.can_switch_failed_seat:
            failure = self._seat_failure
            colors = self.session.start_issues() if failure is None else (failure.request.color,)
            for color in colors:
                profile = self.session.settings.seat(color).profile
                self.session.change_ai(color, AiSeatConfig.choose(EngineId.EX, profile.difficulty_id))
            self._clear_animation()
            self._reset_match_analysis_control()

    def _change_analysis(self, config: AnalysisConfig) -> None:
        if config == self.analysis_config:
            return
        if self.in_study:
            self.research.stop()
            self.study.set_analysis_config(config)
            self.research.clear_preview()
            self.research.update()
        else:
            previous = self.session.settings.analysis
            self._reset_match_analysis_control()
            self.session.change_analysis(config)
            if (previous.profile, previous.scoring_id) != (config.profile, config.scoring_id):
                self._remember_analysis_selection(replace(config, visible=self.setup.settings.analysis.visible))
                self._persist_setups()
            if config.visible:
                self._match_request = self.session.request_analysis(self.runtime)

    def toggle_analysis(self) -> None:
        self.match_tools_open = False
        self._change_analysis(replace(self.analysis_config, visible=not self.analysis_config.visible))

    def switch_analysis_to_ex(self) -> None:
        profile = resolve_profile(EngineId.EX, self.analysis_config.profile.difficulty_id)
        self.apply_profile(profile, None)

    def analyze_or_stop(self) -> None:
        if self.in_study:
            if self.analysis_pending:
                self.research.analysis.stop_current()
            else:
                self.research.analysis.start_current()
        elif self.analysis_pending:
            self.session.cancel_analysis()
            self._match_request = None
            self._match_analysis_stopped = True
        else:
            if self.analysis_reply is not None:
                self.session.cancel_analysis()
            self._match_analysis_stopped = False
            self._match_request = self.session.request_analysis(self.runtime)

    def show_home(self) -> None:
        if not self._checkpoint_foreground_match():
            return
        if self.in_study:
            self.research.stop()
            self.research.clear_preview()
        else:
            self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.in_home = True
        self.in_study = False
        self.skin.focus = None
        self.notice = ""

    @property
    def has_saved_match(self) -> bool:
        return (self.save_dir / "match.json").is_file()

    def open_home_records(self) -> None:
        try:
            self.home_records = HomeLibrary(self.save_dir, self._study_library)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"ライブラリを開けませんでした。 {error}",
                                             f"Could not open the library. {error}")
        else:
            self.notice = ""

    def close_home_records(self) -> None:
        if self.home_records is not None:
            self.home_records.close()
            self.home_records = None

    def _library_match(self, path: Path, *, animate: bool = True) -> GameSession:
        record = load_match(path, animate=animate)
        if path != self.save_dir / "match.json" and path != match_record_path(self.save_dir, record.match_id):
            raise ValueError("Archived match ID does not match the requested match.")
        return load_match_by_id(self.save_dir, record.match_id, animate=animate, ledger=self.ledger, checkpoint=record)

    def preview_library_match(self, path: Path) -> Position:
        return self._library_match(path, animate=False).displayed.position

    def remove_library_match(self, match_id: str) -> None:
        if self.has_match and self.session.match_id == match_id:
            raise ValueError(self.skin.language("現在の対局は削除できません。", "The current match cannot be deleted."))
        hide_match_archive(self.save_dir, match_id)

    def open_saved_record(self, path: Path) -> None:
        try:
            match = self._library_match(path)
            study = self._new_study(StudyDocument.from_match(match))
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"棋譜を読み込めませんでした。 {error}",
                                             f"Could not load the match record. {error}")
        else:
            self.close_home_records()
            self._open_study(study)

    def open_home_study(self, document_id: str, *, files: bool = False) -> None:
        try:
            study = self._study_library.load(document_id)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"研究を読み込めませんでした。 {error}",
                                             f"Could not load the study. {error}")
        else:
            self.close_home_records()
            self._open_study(study)
            if files:
                self.research.show_file_tools()

    def resume_library_match(self) -> None:
        self.load()
        if not self.in_home:
            self.close_home_records()

    def rematch_library_match(self, path: Path) -> None:
        try:
            match = self._library_match(path).rematch(pause_source=False)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"再戦できませんでした。 {error}", f"Could not start a rematch. {error}")
            return
        if issues := match.start_issues():
            issue = next(iter(issues.values()))
            self.notice = self.skin.language(f"再戦設定を確認してください。 {issue}",
                                             f"Match settings need attention. {issue}")
            return
        preserve = self._prepare_match_switch(preserve=True)
        if preserve is not None:
            self.close_home_records()
            self._replace_match(match, preserve_previous=preserve)
            self.notice = ""

    def _read_library_board(self, record_id: str) -> BoardRecord | None:
        try:
            return BoardLibrary(self.save_dir / "boards").load(record_id)
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(f"保存盤面を開けませんでした。 {error}",
                                             f"Could not open the saved board. {error}")
            return None

    def open_home_board(self, record_id: str) -> None:
        record = self._read_library_board(record_id)
        if record is None:
            return
        self.open_editor()
        if self.in_editor:
            self.close_home_records()
            self.editor.open_saved_board(record)

    def study_library_board(self, record_id: str) -> None:
        record = self._read_library_board(record_id)
        if record is not None and self._checkpoint_foreground_match():
            state = record.state
            position = state.position.with_turn(state.starting_color or state.player_color)
            study = self._new_study(StudyDocument(position, mode=Mode.SANDBOX, name=record.name))
            self.close_home_records()
            self._open_study(study)

    def open_library_import(self, *, board: bool) -> None:
        if board:
            self.open_editor()
            if self.in_editor:
                self.close_home_records()
                self.editor.show_file_tools()
        else:
            self.show_study()
            if self.in_study:
                self.close_home_records()
                self.research.show_file_tools()

    def show_match(self) -> None:
        if self.in_study:
            source_id = self.study.source_match_id
            if source_id is not None:
                try:
                    source = self._resolve_match(source_id)
                    preserve = False
                    if source is not self.session:
                        preserve = self._prepare_match_switch(preserve=True, incoming=source)
                        if preserve is None:
                            return
                    if source.phase is MatchPhase.FINISHED:
                        settle_match_by_id(self.save_dir, source, ledger=self.ledger)
                        self._reward_error = None
                except (OSError, ValueError) as error:
                    self.notice = self.skin.language(f"元の対局を復帰できません。 {error}", f"The source match is unavailable. {error}")
                    return
                if source is not self.session:
                    self._replace_match(source, preserve_previous=preserve)
                    self.notice = ""
                    return
            self.research.stop()
            self.research.clear_preview()
            self.in_study = False
            self.notice = ""
        if self.has_match:
            self.in_home = False
            self.session.activate()
        else:
            self.show_home()

    def return_to_source_match(self, match_id: str) -> None:
        if self.in_study and self.study.source_match_id == match_id:
            self.show_match()

    def show_study(self) -> None:
        if self.in_study or not self._checkpoint_foreground_match():
            return
        if self.research is None:
            position = _preset(Mode.NORMAL, 8, 8, Victory.MOST) if self.in_home else self.session.initial_position
            self._open_study(self._new_study(StudyDocument(position)))
        else:
            self._activate_study(self.research)

    def study_from_match(self) -> None:
        if not self._checkpoint_foreground_match():
            return
        match_id = self.session.match_id
        reply = self.session.analysis_reply
        config = None
        if reply is not None and reply.result is not None and reply.result.value_kind != "uncomputed":
            config = replace(self.session.settings.analysis, visible=True)
        saved = ()
        latest = None
        error = ""
        try:
            saved = self._study_library.search(source_match_id=match_id)
            latest = self._study_library.open_for_match(match_id)
        except (OSError, ValueError) as exc:
            error = str(exc)
        working = {
            identity: panel.document for identity, panel in self._match_studies.items()
            if panel.document.source_match_id == match_id
        }
        choices = [working.pop(entry.document_id, entry) for entry in saved]
        if latest is not None and all(choice.document_id != latest.document_id for choice in choices):
            choices.insert(0, working.pop(latest.document_id, latest))
        choices.extend(working.values())
        self.session.suspend()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.match_study_dialog = MatchStudyDialog(
            match_id, tuple(choices), latest, config,
            latest is not None and self._has_moves_after(latest), error,
        )

    def _has_moves_after(self, study: StudyDocument) -> bool:
        saved_line = tuple(node.position for node in study.mainline)
        match_line = tuple(
            entry.position for entry in self.session.history if entry.event is None
            or isinstance(entry.event, (MoveApplied, TurnPassed, MatchEnded))
        )
        return len(match_line) > len(saved_line) and match_line[:len(saved_line)] == saved_line

    def new_study_from_match(self) -> None:
        dialog = self.match_study_dialog
        study = self._new_study(StudyDocument.from_match(self.session, analysis_config=dialog.analysis))
        self.match_study_dialog = None
        self._open_study(study)

    def open_match_study(self, document_id: str) -> None:
        dialog = self.match_study_dialog
        study = dialog.latest_saved
        working = self._match_studies.get(document_id)
        try:
            if working is not None:
                study = working.document
            elif study is None or study.document_id != document_id:
                study = self._study_library.load(document_id)
            if study.source_match_id != dialog.match_id:
                raise ValueError("Saved study does not match this source match.")
        except (OSError, ValueError) as error:
            dialog.error = str(error)
            return
        self.match_study_dialog = None
        self._open_study(study)

    def close_match_study_dialog(self) -> None:
        dialog = self.match_study_dialog
        self.match_study_dialog = None
        if self.session.match_id == dialog.match_id:
            self.session.activate()

    def _open_study(self, study: StudyDocument, *, reload: bool = False) -> None:
        existing = self._match_studies.get(study.document_id)
        if existing is not None and not reload:
            self._activate_study(existing)
            return
        research = ResearchPanel(
            study, self.runtime, save_dir=self.save_dir,
            on_edit=self.edit_study_position, on_play=self.play_study_position, on_open=self._open_study,
            can_return_to_source=lambda identity: self.in_study and self.study.source_match_id == identity,
            on_return_to_source=self.return_to_source_match,
        )
        if study.source_match_id is not None:
            self._match_studies[study.document_id] = research
        self._activate_study(research)

    def _activate_study(self, panel: ResearchPanel) -> None:
        if self.research is not None and self.research is not panel:
            self.research.stop()
        if self.research is not panel:
            topology = panel.document.displayed_position.topology
            self._study_camera = BoardCamera(BOARD_AREA, topology)
            self._study_board_focus = (topology.width // 2 - 1, topology.height // 2 - 1)
        self.session.suspend()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.research = panel
        self._study_cursor = panel.document.selected_node
        self._study_animation = None
        self.in_home = False
        self.in_study = True
        self.notice = ""
        panel.update()

    @property
    def study_status(self) -> str:
        t = self.skin.language
        if self.preview is not None:
            square = square_name(self.preview)
            return t(f"候補 {square} をプレビュー中", f"Previewing candidate {square}")
        node = self.study.selected_node
        if node.node_id < len(self.study.mainline):
            return t(f"本譜 · 局面 {node.node_id}", f"Main line · Position {node.node_id}")
        return t(f"枝 {node.node_id} · {square_name(node.move)}", f"Branch {node.node_id} · {square_name(node.move)}")

    @property
    def study_preview_status(self) -> str:
        node = self.study.preview_node
        if node is None:
            return ""
        t = self.skin.language
        if node.result is None:
            color = color_label(self.skin, node.position.side_to_move)
            return t(f"{color}の手番", f"{color} to move")
        if node.result.winner is None:
            return t("終局 · 引き分け", "Final · Draw")
        color = color_label(self.skin, node.result.winner)
        return t(f"終局 · {color}の勝ち", f"Final · {color} wins")

    @property
    def _history_bounds(self) -> tuple[int, int]:
        if self.in_study:
            return self.study.history_bounds
        return self.session.displayed.sequence, self.session.latest.sequence

    @property
    def history_position(self) -> str:
        current, last = self._history_bounds
        return f"{current} / {last}"

    @property
    def can_history_back(self) -> bool:
        return self._history_bounds[0] > 0

    @property
    def can_history_forward(self) -> bool:
        current, last = self._history_bounds
        return current < last

    def _navigate_history(self, direction: Literal["first", "previous", "next", "latest"]) -> None:
        self.notice = ""
        if self.in_study:
            self.research.navigate_history(direction)
            return
        current, last = self._history_bounds
        target = {"first": 0, "previous": max(0, current - 1),
                  "next": min(current + 1, last), "latest": last}[direction]
        if target != current:
            self.session.show_sequence(target)
            self._clear_animation()
            self._reset_match_analysis_control()

    def history_first(self) -> None:
        self._navigate_history("first")

    def history_previous(self) -> None:
        self._navigate_history("previous")

    def history_next(self) -> None:
        self._navigate_history("next")

    def history_latest(self) -> None:
        self._navigate_history("latest")

    def retry_trial(self) -> None:
        if self.session.can_retry_from_displayed:
            self._restart_match(from_history=True)

    def _restart_match(self, *, from_history: bool) -> None:
        preserve = self._prepare_match_switch()
        if preserve is None:
            return
        previous = self.session
        game = (previous.retry_from_displayed(pause_source=False) if from_history
                else previous.rematch(pause_source=False))
        if (draft := self._trial_drafts.get(previous.match_id)) is not None:
            self._trial_drafts[game.match_id] = draft
            if previous.match_id == self._draft_trial_id:
                self._draft_trial_id = game.match_id
        self._replace_match(game, preserve_previous=preserve)
        self.notice = ""

    def _persist_terminal_match(self) -> bool:
        if self.session.phase is not MatchPhase.FINISHED:
            return True
        try:
            self._save_owned_match(self.session, settle=True)
        except (OSError, ValueError) as error:
            self._reward_error = self.skin.language(
                f"終局棋譜を確定できませんでした。 {error}", f"Could not finalize the match. {error}",
            )
            self.notice = self._reward_error
            return False
        else:
            self._reward_error = None
            return True

    def save(self) -> None:
        t = self.skin.language
        try:
            if self.in_study:
                self.research.save()
            else:
                self._save_owned_match(self.session, checkpoint=True, settle=True)
                self._reward_error = None
        except (OSError, ValueError) as error:
            self.notice = t(f"保存できませんでした。 {error}", f"Could not save. {error}")
        else:
            self.notice = t("研究を保存しました。", "Study saved.") if self.in_study else t("対局を保存しました。", "Match saved.")

    def load(self) -> None:
        t = self.skin.language
        try:
            if self.in_study:
                try:
                    study = load_study(self.save_dir / "study.rexstudy.json")
                except FileNotFoundError:
                    study = load_study(self.save_dir / "study.json")
                self._open_study(study, reload=True)
            else:
                if self.has_match and not self.in_home and self._reload_match_id == self.session.match_id:
                    match = self._resolve_match(self.session.match_id)
                else:
                    checkpoint = load_match(self.save_dir / "match.json")
                    match = self._resolve_match(checkpoint.match_id, checkpoint=checkpoint)
                preserve = self._prepare_match_switch(incoming=match)
                if preserve is None:
                    return
                if match.phase is MatchPhase.FINISHED:
                    settle_match_by_id(self.save_dir, match, ledger=self.ledger)
                self._replace_match(match, preserve_previous=preserve)
        except FileNotFoundError:
            self.notice = t("まだ保存がありません。", "There is no saved file yet.")
        except (OSError, ValueError) as error:
            self.notice = t(f"読み込めませんでした。 {error}", f"Could not load. {error}")
        else:
            self.notice = t("研究を読み込みました。", "Study loaded.") if self.in_study else t("対局を読み込みました。", "Match loaded.")

    def handle(self, event: pygame.event.Event, viewport: Viewport) -> None:
        if event.type == pygame.WINDOWFOCUSLOST:
            self.skin.cancel_press()
            self._space_held = False
        elif event.type == pygame.KEYUP and event.key == pygame.K_SPACE:
            self._space_held = False
        if self.in_editor and self.settings is None and not self.preferences_open:
            self.editor.handle_event(event, viewport)
            return
        if self.settings is not None and self.settings.dimension_edit is not None:
            if self._handle_dimension_event(event, viewport):
                return
        modal = (self.settings is not None or self.picker is not None or self.match_study_dialog is not None
                 or self.dungeon_details_open
                 or self.preferences_open or self.legacy_export is not None)
        if self.in_home and not modal and self.home_records is not None and self.home_records.handle(event, viewport):
            return
        if self.in_study and not modal and self.research.handle(event, viewport):
            return
        board_visible = not (modal or self.in_home or self.workspace.panel_page)
        if event.type == pygame.MOUSEBUTTONUP and event.button == self._pan_button:
            self.skin.cancel_press()
            self._pan_button = self._pan_point = None
        elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            if not self.skin.press(viewport.logical(event.pos)) and board_visible:
                self._handle_camera_input(event, viewport)
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            point = viewport.logical(event.pos)
            if not self.skin.click(point) and board_visible:
                if self.camera.minimap_click(point, self.minimap_area):
                    return
                if (square := self.camera.square_at(point)) is not None:
                    self.board_focus = square
                    self.skin.focus = "board"
                    self._activate_square()
        elif event.type == pygame.KEYDOWN:
            self._handle_key(event.key, getattr(event, "mod", 0))
        elif event.type == pygame.WINDOWFOCUSLOST:
            self._pan_point = None
        elif board_visible:
            self._handle_camera_input(event, viewport)

    def _handle_dimension_event(self, event: pygame.event.Event, viewport: Viewport) -> bool:
        edit = self.settings.dimension_edit
        field = edit.field
        if event.type == pygame.TEXTEDITING:
            field.composition = event.text
        elif event.type == pygame.TEXTINPUT:
            field.composition = ""
            field.insert(event.text)
            edit.invalid = False
        elif event.type == pygame.KEYDOWN:
            if field.composition:
                return True
            if event.key == pygame.K_ESCAPE:
                self._finish_dimension_edit(commit=False)
            elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_TAB):
                if self._finish_dimension_edit(commit=True) and event.key == pygame.K_TAB:
                    self._handle_key(event.key, getattr(event, "mod", 0))
            else:
                previous = field.text
                try:
                    field.key(event)
                except pygame.error:
                    return True
                if field.text != previous:
                    edit.invalid = False
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            point = viewport.logical(event.pos)
            target = next((button.key for button in self.skin.buttons if button.rect.collidepoint(point)), None)
            if target in (f"dimension-{edit.axis}", "close-setup"):
                return False
            if not field.composition and self._finish_dimension_edit(commit=True):
                return False
            self.skin.cancel_press()
        elif event.type in (pygame.WINDOWRESIZED, pygame.WINDOWSIZECHANGED):
            self._position_dimension_input(viewport)
        elif event.type == pygame.WINDOWFOCUSLOST:
            field.composition = ""
            return False
        else:
            return False
        return True

    def _handle_camera_input(self, event: pygame.event.Event, viewport: Viewport) -> None:
        if event.type == pygame.MOUSEWHEEL:
            point = viewport.logical(getattr(event, "pos", pygame.mouse.get_pos()))
            self.camera.zoom(point, event.y)
        elif event.type == pygame.MOUSEBUTTONDOWN:
            self._pan_button = self._pan_point = None
            if event.button == 2 or (event.button == 1 and self._space_held):
                point = viewport.logical(event.pos)
                if self.camera.area.collidepoint(point):
                    self._pan_button, self._pan_point = event.button, point
        elif event.type == pygame.MOUSEMOTION and self._pan_point is not None:
            point = viewport.logical(event.pos)
            self.camera.pan((point[0] - self._pan_point[0], point[1] - self._pan_point[1]))
            self._pan_point = point

    def _activate_square(self) -> None:
        if self.camera.activate_at(self.board_focus):
            self.play_square(self.board_focus)

    def _cycle_legal(self, reverse: bool) -> None:
        squares = sorted(self.markers, key=lambda square: (square[1], square[0]))
        if not squares:
            return
        step = -1 if reverse else 1
        index = squares.index(self.board_focus) + step if self.board_focus in squares else (-1 if reverse else 0)
        self.board_focus = squares[index % len(squares)]
        self.skin.focus = "board"
        self.camera.reveal(self.board_focus)

    def _handle_key(self, key: int, mods: int) -> None:
        workspace = not (self.in_home or self.preferences_open or self.settings is not None or
                         self.picker is not None or self.match_study_dialog is not None or self.legacy_export is not None
                         or self.dungeon_details_open)
        board_visible = workspace and not self.workspace.panel_page
        if key == pygame.K_TAB:
            self.skin.cycle_focus(bool(mods & pygame.KMOD_SHIFT), board=board_visible)
            if self.skin.focus == "board":
                self.camera.reveal(self.board_focus)
            elif self.skin.focus in ("dimension-width", "dimension-height"):
                self.skin.activate_focused()
        elif key == pygame.K_ESCAPE:
            if self.dungeon_details_open:
                self.close_dungeon_details()
            elif self.preferences_open:
                self.close_preferences()
            elif self.match_study_dialog is not None:
                self.close_match_study_dialog()
            elif self.legacy_export is not None:
                self.close_legacy_export()
            elif self.settings is not None or self.picker is not None:
                self.close_dialog()
            elif self.in_home and self.home_about:
                self.home_about = False
            elif self.in_home:
                self.home_help_topic = None
                self.close_home_records()
            elif self.in_study:
                self.show_match()
            else:
                self.toggle_pause()
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.skin.activate_focused():
            return
        elif key in _ARROWS and self.skin.focus_direction(_ARROWS[key]):
            return
        elif workspace:
            if key in _ARROWS and board_visible:
                self._move_focus(_ARROWS[key])
            elif key == self.key_for("legal_move") and board_visible:
                self._cycle_legal(bool(mods & pygame.KMOD_SHIFT))
            elif key in (pygame.K_RETURN, pygame.K_KP_ENTER) and board_visible:
                self._activate_square()
            elif key == pygame.K_SPACE:
                self._space_held = True
                self.skip_animation()
            elif key == self.key_for("history_first"):
                self.history_first()
            elif key == self.key_for("history_latest"):
                self.history_latest()

    def _move_focus(self, delta: Coordinate) -> None:
        if self.skin.focus != "board" and self.markers:
            self.board_focus = min(self.markers, key=lambda square: (square[1], square[0]))
        else:
            x, y = self.board_focus
            dx, dy = delta
            topology = self.display.position.topology
            self.board_focus = max(0, min(x + dx, topology.width - 1)), max(0, min(y + dy, topology.height - 1))
        self.skin.focus = "board"
        self.camera.reveal(self.board_focus)


def draw_game(surface: pygame.Surface, game: GameUI, pointer: tuple[int, int], now: int) -> None:
    if game.in_home:
        draw_home(surface, game, pointer)
    draw_workspace(surface, game, pointer, now)
    if game.match_study_dialog is not None:
        _draw_match_study_dialog(surface, game)
    game.skin.finish(surface)


def _draw_match_study_dialog(surface: pygame.Surface, game: GameUI) -> None:
    assert (dialog := game.match_study_dialog) is not None
    skin = game.skin
    t = skin.language
    dialog_panel(surface, skin, (270, 145, 740, 510))
    skin.text(surface, t("この対局の研究", "Study this match"), (300, 169), size=28, bold=True)
    skin.button(surface, "study-cancel", t("閉じる", "Close"), (864, 167, 116, 38),
                game.close_match_study_dialog)

    if not dialog.choices:
        skin.text(surface, t("この対局の保存済み研究はありません。", "There are no saved studies for this match."),
                  (300, 238), size=17, color=palette.TEXT_MUTED)
    start = dialog.page * _STUDIES_PER_PAGE
    choices = dialog.choices[start:start + _STUDIES_PER_PAGE]
    for index, study in enumerate(choices):
        if isinstance(study, StudyDocument) and study.document_id in game._match_studies:
            label = t("作業中", "In progress")
        elif dialog.latest_saved is not None and study.document_id == dialog.latest_saved.document_id:
            label = t("最新の保存", "Last saved")
        else:
            label = t("保存済み", "Saved")
        name = study.name or t("無題", "Untitled")
        skin.button(surface, f"study-open-{study.document_id}", f"{label} · {name}",
                    (300, 232 + index * 49, 680, 42),
                    lambda identity=study.document_id: game.open_match_study(identity))
    if len(dialog.choices) > _STUDIES_PER_PAGE:
        skin.button(surface, "study-prev", t("前", "Previous"), (300, 438, 118, 35),
                    lambda: setattr(dialog, "page", dialog.page - 1), enabled=dialog.page > 0)
        skin.button(surface, "study-next", t("次", "Next"), (862, 438, 118, 35),
                    lambda: setattr(dialog, "page", dialog.page + 1),
                    enabled=start + _STUDIES_PER_PAGE < len(dialog.choices))
    if dialog.match_has_advanced:
        skin.paragraph(surface, t(
            "対局は保存時より進んでいます。続きの棋譜も含めるには新規研究を作成してください。",
            "The match has advanced since the last save. Create a new study to include the later moves.",
        ), pygame.Rect(300, 493, 680, 53))
    if dialog.error:
        skin.paragraph(surface, dialog.error, pygame.Rect(300, 545, 680, 34), color=palette.NOTICE)
    skin.button(surface, "study-new", t("現在の棋譜で新規研究", "New study from current record"),
                (650, 587, 330, 42), game.new_study_from_match, primary=True)


def run_game() -> int:
    if sys.platform == "win32":
        os.environ.setdefault("SDL_WINDOWS_DPI_AWARENESS", "permonitorv2")
    pygame.display.init()
    pygame.font.init()
    if status := check_native_installation():
        getLogger(__name__).warning("Egaroucid installation check failed (%s)", status)
    runtime = SearchRuntime()
    dungeon = DungeonRuntime()
    try:
        window = pygame.display.set_mode(CANVAS_SIZE, pygame.RESIZABLE)
        pygame.display.set_caption("リバーシEX")
        game = GameUI(runtime, data_directory(), dungeon=dungeon, start_home=True)
        clock = pygame.time.Clock()
        viewport = None
        canvas = scaled = None

        def fit_window() -> None:
            nonlocal window, viewport, canvas, scaled
            surface = pygame.display.get_surface()
            fitted = Viewport.responsive(surface.get_size(), window_size=pygame.display.get_window_size())
            if fitted != viewport or window is not surface:
                window = surface
                viewport = fitted
                game.update_layout(viewport)
                canvas = pygame.Surface(viewport.canvas_size).convert(window)
                scaled = None
                if viewport.rect.size != viewport.canvas_size:
                    scaled = (window if viewport.rect == window.get_rect()
                              else pygame.Surface(viewport.rect.size).convert(window))

        fit_window()
        draw_game(canvas, game, (-1, -1), 0)
        while True:
            fit_window()
            now = pygame.time.get_ticks()
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    if not game._checkpoint_foreground_match():
                        continue
                    if (game.settings is not None and not game.settings.live and game.settings.trial is None
                            and game.settings.study_origin is None):
                        game._remember_setup()
                        game._persist_setups()
                    return 0
                if event.type in (
                    pygame.KEYDOWN, pygame.KEYUP, pygame.TEXTINPUT, pygame.TEXTEDITING,
                    pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEMOTION, pygame.MOUSEWHEEL,
                    pygame.WINDOWFOCUSLOST, pygame.WINDOWLEAVE,
                    pygame.WINDOWRESIZED, pygame.WINDOWSIZECHANGED,
                ):
                    if event.type in (pygame.WINDOWRESIZED, pygame.WINDOWSIZECHANGED):
                        fit_window()
                        draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
                    game.handle(event, viewport)
                    if event.type in (pygame.KEYDOWN, pygame.MOUSEBUTTONUP, pygame.WINDOWRESIZED, pygame.WINDOWSIZECHANGED):
                        draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            game.update(now)
            draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            if viewport.rect != window.get_rect():
                window.fill(palette.BACKGROUND)
            if scaled is None:
                window.blit(canvas, viewport.rect)
            else:
                scale = pygame.transform.scale if viewport.integer_upscale else pygame.transform.smoothscale
                scale(canvas, viewport.rect.size, scaled)
                if scaled is not window:
                    window.blit(scaled, viewport.rect)
            pygame.display.flip()
            clock.tick(60)
    finally:
        dungeon.close()
        runtime.close()
        pygame.quit()
        runtime.wait_closed()
        dungeon.wait_closed()
