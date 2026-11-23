"""Pygame entry point for the standard game and its study workspace."""

import os
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from secrets import randbits

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from reversi_ex.ai.runtime import SearchReply, SearchRequest, SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings, ModeSetup
from reversi_ex.application.dungeon import DungeonReply, DungeonRequest, DungeonRuntime
from reversi_ex.application.game import AnimationToken, DungeonSource, GameSession, MatchPhase, StudySource
from reversi_ex.application.match import MatchEnded, MatchEvent, MoveApplied, TurnPassed
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Color, Coordinate, MatchResult, Mode, Position, Victory, initial_position, legal_moves, opponent,
)
from reversi_ex.editor import BoardDraft, GenerationSource, TrialStart
from reversi_ex.storage.board_records import BoardLibrary
from reversi_ex.storage.match_records import ExpLedger, load_match, load_mode_setups, save_match, save_mode_setups
from reversi_ex.storage.study_records import StudyLibrary, StudySummary, load_study
from reversi_ex.study import StudyDocument, StudyOrigin

from . import palette
from .board_view import BoardGeometry, MoveAnimation, square_name
from .editor import EditorScreen, copy_board_text
from .game_view import draw_game as draw_workspace
from .research import ResearchPanel
from .table_view import BOARD_AREA, color_label, profile_label
from .widgets import CANVAS_SIZE, Skin, Viewport, panel


@dataclass(slots=True)
class Display:
    position: Position
    last: Coordinate | None
    result: MatchResult | None


@dataclass(slots=True)
class SettingsDialog:
    choices: MatchSettings
    live: bool
    resume_on_close: bool
    issues: dict[Color, str] | None = None
    trial: TrialStart | None = None
    study_origin: StudyOrigin | None = None


@dataclass(slots=True)
class MatchStudyDialog:
    match_id: str
    choices: tuple[StudySummary | StudyDocument, ...]
    latest_saved: StudyDocument | None
    analysis: AnalysisConfig | None
    resume_on_cancel: bool
    match_has_advanced: bool
    error: str = ""
    page: int = 0


def data_directory() -> Path:
    if root := os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME"):
        return Path(root) / "ReversiEX"
    return Path.home() / ".local" / "share" / "ReversiEX"


def _frozen_bridge() -> Path | None:
    root = getattr(sys, "_MEIPASS", None)
    if root is None:
        return None
    return Path(root) / "native" / "egaroucid_bridge" / "build" / "egaroucid-bridge-generic.exe"


_ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0), pygame.K_UP: (0, -1), pygame.K_DOWN: (0, 1)}
_RESULT_STATUSES = {"ok", "complete", "partial", "timeout"}
_STUDIES_PER_PAGE = 4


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
        session: GameSession | None = None, dungeon: DungeonRuntime | None = None,
    ) -> None:
        self.runtime = runtime
        self.save_dir = save_dir
        self.ledger = ExpLedger(save_dir / "exp.json")
        self.session = session if session is not None else GameSession.start()
        self.setup_mode = Mode.NORMAL
        self.mode_setups = {mode: ModeSetup.defaults(mode) for mode in Mode}
        self.dungeon = dungeon
        self._generation_request: DungeonRequest | None = None
        self._prepared_dungeon: DungeonReply | None = None
        self.research: ResearchPanel | None = None
        self.in_study = False
        self._study_library = StudyLibrary(save_dir)
        self._match_studies: dict[str, ResearchPanel] = {}
        self.match_study_dialog: MatchStudyDialog | None = None
        self.editor: EditorScreen | None = None
        self.in_editor = False
        self._editor_from_study = False
        self._draft_trial_id: str | None = None
        self.settings: SettingsDialog | None = None
        self.picker: tuple[EngineProfile, Color | None] | None = None
        self.skin = Skin()
        self.board_focus: Coordinate = (3, 3)
        self.notice = ""
        self.animation: MoveAnimation | None = None
        self._animation_token: AnimationToken | None = None
        self._match_request: SearchRequest | None = None
        self._match_analysis_stopped = False
        self._recorded_reward: str | None = None
        self._reward_error: str | None = None
        self._now = 0
        try:
            self.setup_mode, setups = load_mode_setups(self.save_dir / "mode-setups.json")
            self.mode_setups.update(setups)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            self.notice = self.skin.language(
                f"対局設定を読み込めませんでした。 {error}", f"Could not load match setup. {error}",
            )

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
    def can_restore_draft(self) -> bool:
        return self.editor is not None and self.session.match_id == self._draft_trial_id and self.editor.draft.in_trial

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
            selected = study.selected_node
            last = selected
            while last.move is None and last.parent_id is not None:
                last = study.nodes[last.parent_id]
            return Display(study.displayed_position, self.preview or last.move, selected.result)
        entry = self.session.displayed
        return Display(entry.position, entry.last_move.move.coordinate if entry.last_move else None, entry.result)

    @property
    def geometry(self) -> BoardGeometry:
        return BoardGeometry.fit(self.display.position.topology, BOARD_AREA)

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
        return self.session.phase is MatchPhase.PAUSED

    @property
    def heading(self) -> str:
        t = self.skin.language
        if self.in_study:
            return t("局面研究", "Position study")
        if self.display.result is not None:
            return t("対局結果", "Match result")
        if not self.session.at_latest:
            return t("棋譜を閲覧中", "Reviewing the record")
        color = color_label(self.skin, self.display.position.side_to_move)
        return t(f"{color}の手番", f"{color} to move")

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
        if reply is not None and (reply.status not in _RESULT_STATUSES or not reply.result or not reply.result.candidates):
            return reply
        return None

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
            return passed + issue
        if self.session.phase is MatchPhase.STOPPED:
            return passed + t("対局は終了しました。", "The match has stopped.")
        if self.paused:
            return passed + t("対局は一時停止中です。", "The match is paused.")
        if self.animation is not None:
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
    def analysis_reply(self) -> SearchReply | None:
        return self.research.analysis.current_reply if self.in_study else self.session.analysis_reply

    @property
    def analysis_pending(self) -> bool:
        if self.in_study:
            return self.research.analysis.current_pending
        return self._match_request is not None and self.analysis_reply is None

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
            "startup_timeout": ("ネイティブの起動が時間切れになりました。", "The native engine timed out during startup."),
            "cpu_unsupported": ("このCPUはネイティブエンジンに非対応です。", "The native engine does not support this CPU."),
            "outside_eval_domain": ("この局面はネイティブ評価の対象外です。", "Position is outside the native evaluation domain."),
            "preempted": ("対局探索を優先しました。", "Match search took priority."),
            "timeout": ("制限時間内に評価を得られませんでした。", "No evaluation was completed within the time limit."),
        }
        return t(*reasons[status]) if status in reasons else status.replace("_", " ")

    def _reply_status(self, reply: SearchReply) -> str:
        t = self.skin.language
        profile = profile_label(reply.request.profile)
        result = reply.result
        status = reply.status
        if result is None or result.value_kind == "uncomputed":
            detail = reply.error or self._engine_status_text(status)
            return f"{profile} · {detail}"

        source = {"rules": t("共通ルール", "Rules"), "book": t("定石", "Book"), "search": t("探索", "Search")}
        details = [source.get(result.source, result.source)]
        if result.depth is not None and result.source != "rules":
            details.append(t(f"深さ {result.depth}", f"Depth {result.depth}"))
        if status in {"partial", "timeout"}:
            details.append(t("完了した範囲の評価", "Last completed evaluation"))
        if result.completeness and result.completeness.startswith("level_"):
            details.append(f"Lv{result.completeness.removeprefix('level_')}")
        if result.passed is not None:
            color = color_label(self.skin, result.passed)
            details.append(t(f"{color}がパス", f"{color} passed"))
        return "  ·  ".join(details)

    def update(self, now_ms: int) -> None:
        self._now = now_ms
        if self.generating:
            self._poll_generation()
        if self.in_editor:
            return
        if self.in_study:
            if self.settings is None:
                self.research.update()
            return
        if self.animation is not None:
            if self._animation_token != self.session.animation_token:
                self._clear_animation()
            elif self.animation.finished(now_ms, self.session.latest.position.topology):
                self.skip_animation()
        self._animate_events(self.session.update(self.runtime))
        if (self._match_request is None and not self._match_analysis_stopped and self.analysis_config.visible
                and self.session.phase in (MatchPhase.ACTIVE, MatchPhase.FINISHED)):
            self._match_request = self.session.request_analysis(self.runtime)

    def _animate_events(self, events: tuple[MatchEvent, ...]) -> None:
        for event in events:
            if isinstance(event, MoveApplied):
                self.notice = ""
                token = self.session.animation_token
                if token is not None and (token.match_id, token.move_sequence) == (event.match_id, event.sequence):
                    self.animation = MoveAnimation(event, self._now)
                    self._animation_token = token
                self._reset_match_analysis_control()
        if events:
            self._persist_reward()

    def _clear_animation(self) -> None:
        self.animation = None
        self._animation_token = None

    def _reset_match_analysis_control(self) -> None:
        self._match_request = None
        self._match_analysis_stopped = False

    def skip_animation(self) -> None:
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

    def _replace_match(self, game: GameSession) -> None:
        self._cancel_generation()
        self.picker = None
        self.match_study_dialog = None
        if self.research is not None:
            self.research.stop()
        self.session.end()
        self.session = game
        self.in_study = self.in_editor = False
        topology = game.displayed.position.topology
        self.board_focus = (topology.width // 2 - 1, topology.height // 2 - 1)
        self._clear_animation()
        self._reset_match_analysis_control()
        self._reward_error = None
        self._persist_reward()

    def rematch(self) -> None:
        same_draft = self.session.match_id == self._draft_trial_id
        self._replace_match(self.session.rematch())
        if same_draft:
            self._draft_trial_id = self.session.match_id
        self.notice = ""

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

    def open_seats(self) -> None:
        self._open_settings(live=True)

    def _open_settings(self, *, live: bool) -> None:
        active = not self.in_study and self.session.phase is MatchPhase.ACTIVE
        if active:
            self.toggle_pause()
        if self.in_study:
            self.research.stop()
        choices = self.session.settings if live else replace(self.setup.settings, analysis=self.session.settings.analysis)
        self.settings = SettingsDialog(choices, live, active)
        self.notice = ""

    def close_dialog(self) -> None:
        if self.picker is not None:
            self.picker = None
        elif self.settings is not None:
            if self.settings.trial is not None:
                self.editor.draft.return_to_draft()
            elif not self.settings.live and self.settings.study_origin is None:
                self._cancel_generation()
                self._remember_setup()
                self._persist_setups()
            if self.settings.resume_on_close:
                self.toggle_pause()
            self.settings = None

    def reset_setup(self) -> None:
        self._cancel_generation()
        self.mode_setups = {mode: ModeSetup.defaults(mode) for mode in Mode}
        self.setup_mode = Mode.NORMAL
        self.settings.choices = MatchSettings()
        self._clear_setup_issue()

    def _remember_setup(self) -> None:
        self.mode_setups[self.setup_mode] = replace(self.setup, settings=self.settings.choices)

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
        self.settings.choices = replace(self.setup.settings, analysis=self.session.settings.analysis)
        self._clear_setup_issue()

    def change_dimensions(self, width: int, height: int) -> None:
        self._change_board_setup(width=width, height=height)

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

    def open_seat_profile(self, color: Color) -> None:
        if self.generating:
            self._cancel_generation()
        self.picker = self.settings.choices.seat(color).profile, color

    def open_analysis_profile(self) -> None:
        self.picker = self.analysis_config.profile, None

    def pick_engine(self, engine: EngineId) -> None:
        profile, target = self.picker
        if engine is not profile.engine_id:
            self.picker = resolve_profile(engine, profile.difficulty_id), target

    def pick_difficulty(self, difficulty: DifficultyId) -> None:
        profile, target = self.picker
        if difficulty is not profile.difficulty_id:
            self.picker = resolve_profile(profile.engine_id, difficulty), target

    def profile_warning(self, profile: EngineProfile) -> str:
        dialog = self.settings
        position = self.display.position
        if dialog is not None and not dialog.live:
            origin = dialog.trial or dialog.study_origin
            position = origin.position if origin is not None else self.setup_position
            if position is None:
                return ""
        status = self.runtime.native_profile_status(position, profile)
        return "" if status is None else self._engine_status_text(status)

    def apply_profile(self, profile: EngineProfile, target: Color | None) -> None:
        self.picker = None
        if target is None:
            if profile != self.analysis_config.profile:
                self._change_analysis(replace(self.analysis_config, profile=profile, scoring_id=None))
        else:
            self.settings.choices = replace(self.settings.choices, **{target.name.lower(): AiSeatConfig(profile)})
            self._clear_setup_issue()

    def confirm_setup(self) -> None:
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
        if self.session.events and (
            self.session.mode is Mode.SANDBOX or dialog.study_origin is not None
        ):
            try:
                self._archive_match()
            except (OSError, ValueError) as error:
                self.notice = str(error)
                return False
        if dialog.trial is not None:
            self._remember_editor_setup(candidate.settings)
            self._draft_trial_id = candidate.match_id
        elif dialog.study_origin is None:
            self._remember_setup()
            self._persist_setups()
        self.settings = None
        self._replace_match(candidate)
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
        self.notice = ""

    def _cancel_generation(self) -> None:
        if self.generating:
            self.dungeon.cancel()
        self._generation_request = self._prepared_dungeon = None

    def _poll_generation(self) -> None:
        request = self._generation_request
        reply = self.dungeon.poll(request)
        if reply is None or reply.request != request:
            return
        self._generation_request = None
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
        self._prepared_dungeon = reply
        self.confirm_setup()

    def open_editor_from_setup(self) -> None:
        choices = self.settings.choices
        position = self.setup_position
        player = Cell.WHITE if choices.black is not None and choices.white is None else Cell.BLACK
        if self.editor is None:
            self._create_editor(BoardDraft(position, player_color=player))
        else:
            draft = self.editor.draft
            draft.return_to_draft()
            draft.set_player_color(player)
            draft.resize(self.setup.width, self.setup.height)
            draft.set_victory(self.setup.victory)
        self._remember_setup()
        self._persist_setups()
        self.settings = None
        self._show_editor()

    def _create_editor(self, draft: BoardDraft) -> None:
        self.editor = EditorScreen(
            draft, BoardLibrary(self.save_dir / "boards"), on_trial=self.play_editor_trial, on_exit=self.exit_editor,
        )

    def _show_editor(self) -> None:
        self._editor_from_study = self.in_study
        if self.in_study:
            self.research.stop()
        self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.in_editor = True

    def open_editor(self) -> None:
        if self.editor is None:
            setup = self.mode_setups[Mode.SANDBOX]
            choices = setup.settings
            player = Cell.WHITE if choices.black is not None and choices.white is None else Cell.BLACK
            self._create_editor(BoardDraft(_preset(setup.mode, setup.width, setup.height, setup.victory),
                                           player_color=player))
        self.editor.draft.return_to_draft()
        self._show_editor()

    def exit_editor(self) -> None:
        self._remember_editor_setup(self._trial_settings(self.editor.draft.state.player_color))
        self.in_editor = False
        self.in_study = self._editor_from_study
        if self.in_study:
            self.research.update()

    def _remember_editor_setup(self, settings: MatchSettings) -> None:
        position = self.editor.draft.position
        topology = position.topology
        self.mode_setups[Mode.SANDBOX] = ModeSetup(
            Mode.SANDBOX, topology.width, topology.height, position.victory, settings,
        )
        self._persist_setups()

    def edit_match_position(self) -> None:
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
            turn = sum(isinstance(event, MoveApplied) for event in self.session.events[:self.session.displayed.sequence])
            self.notice = t(f"第{turn}手の盤面をコピーしました。", f"Copied the board after move {turn}.")

    @staticmethod
    def _trial_candidate(trial: TrialStart, choices: MatchSettings) -> GameSession:
        return GameSession.start_trial(trial.position, settings=choices, starting_color=trial.starting_color)

    def _trial_settings(self, player: Color) -> MatchSettings:
        choices = self.mode_setups[Mode.SANDBOX].settings
        if (choices.black is None) != (choices.white is None):
            ai = choices.black or choices.white
            seats = {player: None, opponent(player): ai}
            choices = replace(choices, black=seats[Cell.BLACK], white=seats[Cell.WHITE])
        return replace(choices, analysis=self.session.settings.analysis)

    def play_editor_trial(self, trial: TrialStart) -> None:
        choices = self._trial_settings(trial.player_color)
        self._begin_derived(self._trial_candidate(trial, choices), trial=trial)

    def _study_candidate(self, origin: StudyOrigin, choices: MatchSettings) -> GameSession:
        topology = origin.position.topology
        mode = Mode.NORMAL if max(topology.width, topology.height) <= 32 else Mode.SANDBOX
        if origin.mode is not None:
            mode = origin.mode
        return GameSession.start(
            origin.position, settings=choices, mode=mode,
            study_source=StudySource(origin.document_id, origin.node_id, origin.preview_move),
        )

    def play_study_position(self, origin: StudyOrigin) -> None:
        choices = self.session.settings
        self._begin_derived(self._study_candidate(origin, choices), origin=origin)

    def _begin_derived(
        self, candidate: GameSession, *, trial: TrialStart | None = None, origin: StudyOrigin | None = None,
    ) -> None:
        self.settings = SettingsDialog(candidate.settings, False, False, trial=trial, study_origin=origin)
        self._accept_setup_candidate(candidate)

    def _archive_match(self) -> None:
        identity = sha256(self.session.match_id.encode("utf-8")).hexdigest()
        save_match(self.save_dir / "matches" / f"{identity}.json", self.session)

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
            self._reset_match_analysis_control()
            self.session.change_analysis(config)
            if config.visible:
                self._match_request = self.session.request_analysis(self.runtime)

    def toggle_analysis(self) -> None:
        self._change_analysis(replace(self.analysis_config, visible=not self.analysis_config.visible))

    def switch_analysis_to_ex(self) -> None:
        profile = resolve_profile(EngineId.EX, self.analysis_config.profile.difficulty_id)
        self._change_analysis(replace(self.analysis_config, profile=profile, scoring_id=None))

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

    def show_match(self) -> None:
        if self.in_study:
            self.research.stop()
            self.research.clear_preview()
            self.in_study = False
            self.notice = ""

    def show_study(self) -> None:
        if self.in_study:
            return
        if self.research is None:
            self._open_study(StudyDocument(self.session.initial_position))
        else:
            self._activate_study(self.research)

    def study_from_match(self) -> None:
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
        active = self.session.phase is MatchPhase.ACTIVE
        self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.match_study_dialog = MatchStudyDialog(
            match_id, tuple(choices), latest, config, active,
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
        study = StudyDocument.from_match(self.session, analysis_config=dialog.analysis)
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
        if dialog.resume_on_cancel and self.session.match_id == dialog.match_id:
            self.session.resume()

    def _open_study(self, study: StudyDocument, *, reload: bool = False) -> None:
        existing = self._match_studies.get(study.document_id)
        if existing is not None and not reload:
            self._activate_study(existing)
            return
        research = ResearchPanel(
            study, self.runtime, save_dir=self.save_dir,
            on_edit=self.edit_study_position, on_play=self.play_study_position, on_open=self._open_study,
        )
        if study.source_match_id is not None:
            self._match_studies[study.document_id] = research
        self._activate_study(research)

    def _activate_study(self, panel: ResearchPanel) -> None:
        if self.research is not None and self.research is not panel:
            self.research.stop()
        self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.research = panel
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
    def _history_bounds(self) -> tuple[int, int]:
        if self.in_study:
            return self.study.selected_node.node_id, len(self.study.nodes) - 1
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

    def _show_history(self, sequence: int) -> None:
        if sequence == self._history_bounds[0]:
            return
        self.notice = ""
        if self.in_study:
            self.research.select_node(sequence)
        else:
            self.session.show_sequence(sequence)
            self._clear_animation()
            self._reset_match_analysis_control()

    def history_first(self) -> None:
        self._show_history(0)

    def history_previous(self) -> None:
        self._show_history(max(0, self._history_bounds[0] - 1))

    def history_next(self) -> None:
        current, last = self._history_bounds
        self._show_history(min(current + 1, last))

    def history_latest(self) -> None:
        self._show_history(self._history_bounds[1])

    def retry_trial(self) -> None:
        if self.session.can_retry_from_displayed:
            try:
                self._archive_match()
            except (OSError, ValueError) as error:
                self.notice = str(error)
            else:
                same_draft = self.session.match_id == self._draft_trial_id
                self._replace_match(self.session.retry_from_displayed())
                if same_draft:
                    self._draft_trial_id = self.session.match_id
                self.notice = ""

    def _persist_reward(self) -> None:
        reward = self.session.reward
        if reward is None or reward.event_id == self._recorded_reward:
            return
        try:
            self.ledger.award(reward)
        except (OSError, ValueError):
            self._reward_error = self.skin.language("EXPを保存できませんでした。", "EXP could not be saved.")
        else:
            self._reward_error = None
            self._recorded_reward = reward.event_id

    def save(self) -> None:
        t = self.skin.language
        try:
            if self.in_study:
                self.research.save()
            else:
                save_match(self.save_dir / "match.json", self.session)
                self._persist_reward()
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
                match = load_match(self.save_dir / "match.json")
                self._replace_match(match)
        except FileNotFoundError:
            self.notice = t("まだ保存がありません。", "There is no saved file yet.")
        except (OSError, ValueError) as error:
            self.notice = t(f"読み込めませんでした。 {error}", f"Could not load. {error}")
        else:
            self.notice = t("研究を読み込みました。", "Study loaded.") if self.in_study else t("対局を読み込みました。", "Match loaded.")

    def handle(self, event: pygame.event.Event, viewport: Viewport) -> None:
        if self.in_editor and self.settings is None:
            self.editor.handle_event(event, viewport)
            return
        if self.in_study and self.settings is None and self.picker is None and self.research.handle(event):
            return
        if event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            point = viewport.logical(event.pos)
            modal = self.settings is not None or self.picker is not None or self.match_study_dialog is not None
            if not self.skin.click(point) and not modal:
                if (square := self.geometry.square_at(point)) is not None:
                    self.board_focus = square
                    self.play_square(square)
        elif event.type == pygame.KEYDOWN:
            self._handle_key(event.key, getattr(event, "mod", 0))

    def _handle_key(self, key: int, mods: int) -> None:
        if key == pygame.K_TAB:
            self.skin.cycle_focus(bool(mods & pygame.KMOD_SHIFT))
        elif key == pygame.K_ESCAPE:
            if self.match_study_dialog is not None:
                self.close_match_study_dialog()
            elif self.settings is not None or self.picker is not None:
                self.close_dialog()
            elif self.in_study:
                self.show_match()
            else:
                self.toggle_pause()
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.skin.activate_focused():
            return
        elif self.settings is None and self.picker is None and self.match_study_dialog is None:
            if key in _ARROWS:
                self._move_focus(_ARROWS[key])
            elif key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.play_square(self.board_focus)
            elif key == pygame.K_SPACE:
                self.skip_animation()
            elif key == pygame.K_HOME:
                self.history_first()
            elif key == pygame.K_END:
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


def draw_game(surface: pygame.Surface, game: GameUI, pointer: tuple[int, int], now: int) -> None:
    draw_workspace(surface, game, pointer, now)
    dialog = game.match_study_dialog
    if dialog is None:
        return
    skin = game.skin
    t = skin.language
    skin.buttons.clear()
    shade = pygame.Surface(CANVAS_SIZE, pygame.SRCALPHA)
    shade.fill((5, 11, 21, 179))
    surface.blit(shade, (0, 0))
    panel(surface, (270, 145, 740, 510))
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
    pygame.display.init()
    pygame.font.init()
    runtime = SearchRuntime(bridge_path=_frozen_bridge())
    dungeon = DungeonRuntime()
    try:
        window = pygame.display.set_mode(CANVAS_SIZE, pygame.RESIZABLE)
        pygame.display.set_caption("リバーシEX")
        canvas = pygame.Surface(CANVAS_SIZE)
        game = GameUI(runtime, data_directory(), dungeon=dungeon)
        clock = pygame.time.Clock()
        draw_game(canvas, game, (-1, -1), 0)
        while True:
            viewport = Viewport.fit(window.get_size())
            now = pygame.time.get_ticks()
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    if (game.settings is not None and not game.settings.live and game.settings.trial is None
                            and game.settings.study_origin is None):
                        game._remember_setup()
                        game._persist_setups()
                    return 0
                if event.type in (
                    pygame.KEYDOWN, pygame.KEYUP, pygame.TEXTINPUT, pygame.TEXTEDITING,
                    pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEMOTION, pygame.MOUSEWHEEL,
                    pygame.WINDOWFOCUSLOST, pygame.WINDOWLEAVE,
                ):
                    game.handle(event, viewport)
                    if event.type in (pygame.KEYDOWN, pygame.MOUSEBUTTONUP):
                        draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            game.update(now)
            draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            window.fill(palette.BACKGROUND)
            image = canvas if viewport.rect.size == CANVAS_SIZE else pygame.transform.smoothscale(canvas, viewport.rect.size)
            window.blit(image, viewport.rect)
            pygame.display.flip()
            clock.tick(60)
    finally:
        dungeon.close()
        runtime.close()
        pygame.quit()
        runtime.wait_closed()
        dungeon.wait_closed()
