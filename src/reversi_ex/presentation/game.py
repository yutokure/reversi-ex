"""Pygame entry point for the standard game and its study workspace."""

import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from reversi_ex.ai.runtime import SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, AnalysisConfig, MatchSettings
from reversi_ex.application.game import AnimationToken, GameSession, MatchPhase
from reversi_ex.application.match import MatchEvent, MoveApplied, TurnPassed
from reversi_ex.domain import Cell, Color, Coordinate, MatchResult, Position, Victory, legal_moves
from reversi_ex.storage.match_records import ExpLedger, load_match, save_match
from reversi_ex.storage.study_records import load_study, save_study
from reversi_ex.study import StudyDocument, StudyNode

from . import palette
from .board_view import BoardGeometry, MoveAnimation, square_name
from .game_view import draw_game
from .table_view import BOARD_AREA, color_label, profile_label
from .widgets import CANVAS_SIZE, Skin, Viewport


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
_PAGE_SIZE = 4


def _standard_position(position: Position) -> bool:
    topology = position.topology
    return (topology.width, topology.height) == (8, 8) and not any(topology.wall_mask) and position.victory is Victory.MOST


class GameUI:
    """Translate drawing and input into public game, study and storage operations."""

    def __init__(self, runtime: SearchRuntime, save_dir: Path, *, session: GameSession | None = None) -> None:
        self.runtime = runtime
        self.save_dir = save_dir
        self.ledger = ExpLedger(save_dir / "exp.json")
        self.session = session if session is not None else GameSession.start()
        self.study: StudyDocument | None = None
        self.in_study = False
        self.settings: SettingsDialog | None = None
        self.picker: tuple[EngineProfile, Color | None] | None = None
        self.skin = Skin()
        self.board_focus: Coordinate = (3, 3)
        self.notice = ""
        self.animation: MoveAnimation | None = None
        self._animation_token: AnimationToken | None = None
        self._study_request: SearchRequest | None = None
        self._study_reply: SearchReply | None = None
        self._match_request: SearchRequest | None = None
        self._match_analysis_stopped = False
        self._recorded_reward: str | None = None
        self._reward_error: str | None = None
        self.preview: Coordinate | None = None
        self._unsaved_branches = False
        self._branch_page = 0
        self._now = 0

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
        return frozenset(move.coordinate for move in legal_moves(view.position))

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
        return self.can_change_seats and failure is not None and failure.request.profile.engine_id is EngineId.EGAROUCID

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
        return palette.NOTICE if self._seat_failure or self._reward_error else palette.TEXT_MUTED

    @property
    def analysis_config(self) -> AnalysisConfig:
        return self.study.analysis_config if self.in_study else self.session.settings.analysis

    @property
    def analysis_reply(self) -> SearchReply | None:
        return self._study_reply if self.in_study else self.session.analysis_reply

    @property
    def analysis_pending(self) -> bool:
        active = self._study_request if self.in_study else self._match_request
        return active is not None and self.analysis_reply is None

    @property
    def analysis_status(self) -> str:
        if self.analysis_reply is not None:
            return self._reply_status(self.analysis_reply)
        if self.analysis_pending:
            return self.skin.language("この局面を解析中…", "Analyzing this position…")
        return self.skin.language("現在の局面を解析できます。", "Analyze the displayed position.")

    def _reply_status(self, reply: SearchReply) -> str:
        t = self.skin.language
        profile = profile_label(reply.request.profile)
        result = reply.result
        status = reply.status
        reasons = {
            "unsupported_level": ("この難易度はネイティブ版で未実装です。", "This native level is not implemented."),
            "unsupported_search_mode": ("このネイティブ探索方式は未実装です。", "This native search mode is not implemented."),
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
        if result is None or result.value_kind == "uncomputed":
            if status in reasons:
                detail = t(*reasons[status])
            else:
                detail = reply.error or status.replace("_", " ")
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
        if self.in_study:
            self._poll_study()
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
            self.choose_candidate(square)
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
        self._cancel_study()
        self.clear_preview()
        self.session.end()
        self.session = game
        self.in_study = False
        self._clear_animation()
        self._reset_match_analysis_control()
        self._reward_error = None
        self._persist_reward()

    def rematch(self) -> None:
        self._replace_match(self.session.rematch())
        self.notice = ""

    def open_setup(self) -> None:
        self._open_settings(live=False)

    def open_seats(self) -> None:
        self._open_settings(live=True)

    def _open_settings(self, *, live: bool) -> None:
        active = not self.in_study and self.session.phase is MatchPhase.ACTIVE
        if active:
            self.toggle_pause()
        self.settings = SettingsDialog(self.session.settings, live, active)

    def close_dialog(self) -> None:
        if self.picker is not None:
            self.picker = None
        elif self.settings is not None:
            if self.settings.resume_on_close:
                self.toggle_pause()
            self.settings = None

    def reset_setup(self) -> None:
        self.settings.choices = MatchSettings()

    def choose_owner(self, color: Color, *, ai: bool) -> None:
        choices = self.settings.choices
        previous = choices.seat(color)
        seat = (previous or AiSeatConfig.choose(EngineId.EX, DifficultyId.NORMAL)) if ai else None
        self.settings.choices = replace(choices, **{color.name.lower(): seat})

    def open_seat_profile(self, color: Color) -> None:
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
        t = self.skin.language
        if profile.engine_id is EngineId.EGAROUCID:
            return t("未対応の難易度や資産不足は実行時に表示します。",
                     "The game reports unavailable levels or missing assets when you run this profile.")
        return ""

    def apply_profile(self, profile: EngineProfile, target: Color | None) -> None:
        self.picker = None
        if target is None:
            if profile != self.analysis_config.profile:
                self._change_analysis(replace(self.analysis_config, profile=profile, scoring_id=None))
        else:
            self.settings.choices = replace(self.settings.choices, **{target.name.lower(): AiSeatConfig(profile)})

    def confirm_setup(self) -> None:
        dialog = self.settings
        if dialog.live:
            for color in (Cell.BLACK, Cell.WHITE):
                if (seat := dialog.choices.seat(color)) is not None:
                    self.session.change_ai(color, seat)
            self.close_dialog()
        else:
            candidate = GameSession.start(settings=dialog.choices)
            if reason := candidate.start_issue():
                self.notice = reason
                return
            self.settings = None
            self._replace_match(candidate)
        self.notice = ""

    def switch_failed_seat(self) -> None:
        if self.can_switch_failed_seat:
            request = self._seat_failure.request
            self.session.change_ai(request.color, AiSeatConfig.choose(EngineId.EX, request.profile.difficulty_id))
            self._clear_animation()
            self._reset_match_analysis_control()

    def _change_analysis(self, config: AnalysisConfig) -> None:
        if config == self.analysis_config:
            return
        if self.in_study:
            self._cancel_study()
            self.study.set_analysis_config(config)
            self.clear_preview()
            if config.visible:
                self._start_study_analysis()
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
                self._cancel_study()
            else:
                self._start_study_analysis()
        elif self.analysis_pending:
            self.session.cancel_analysis()
            self._match_request = None
            self._match_analysis_stopped = True
        else:
            if self.analysis_reply is not None:
                self.session.cancel_analysis()
            self._match_analysis_stopped = False
            self._match_request = self.session.request_analysis(self.runtime)

    def _study_request_fields(self) -> dict:
        study = self.study
        node = study.selected_node
        return dict(
            kind=SearchKind.ANALYSIS, document_id=study.document_id, node_id=node.node_id,
            position_revision=node.node_id, position=node.position, profile=study.analysis_profile,
            settings_revision=study.analysis_revision, scoring_id=study.analysis_config.scoring_id,
            color=node.position.side_to_move,
        )

    def _start_study_analysis(self) -> None:
        self._cancel_study()
        request = SearchRequest(**self._study_request_fields())
        if self.runtime.submit(request):
            self._study_request = request

    def _poll_study(self) -> None:
        if self._study_request is not None:
            request = self._study_request
            reply = self.runtime.poll(request)
            if reply is not None:
                self._study_request = None
                if reply.request == request and request.matches(**self._study_request_fields()):
                    self._study_reply = reply

    def _cancel_study(self) -> None:
        if self._study_request is not None:
            self.runtime.cancel(self._study_request)
        self._study_request = None
        self._study_reply = None

    def show_match(self) -> None:
        if self.in_study:
            self._cancel_study()
            self.clear_preview()
            self.in_study = False
            self.notice = ""

    def show_study(self) -> None:
        if self.in_study:
            return
        if self.study is None:
            self._open_study(StudyDocument(self.session.initial_position))
        else:
            self._open_study(self.study)

    def study_from_match(self) -> None:
        reply = self.session.analysis_reply
        source = self.session.displayed
        config = None
        if (reply is not None and reply.result is not None and reply.result.value_kind != "uncomputed"
                and reply.request.document_id == self.session.match_id and reply.request.node_id == source.sequence
                and reply.request.position == source.position and reply.request.profile == self.analysis_config.profile
                and reply.request.settings_revision == self.session.analysis_revision):
            config = replace(self.analysis_config, visible=True)
        study = StudyDocument.from_match(self.session, analysis_config=config)
        existing = self.study
        if existing is not None and existing.source_match_id == study.source_match_id and (
            tuple(node.position for node in existing.mainline) == tuple(node.position for node in study.mainline)
        ):
            existing.select_node(study.selected_node.node_id)
            if existing.analysis_config != config:
                reply = None
            self._open_study(existing, carried_reply=reply)
        elif self._unsaved_branches:
            self.notice = self.skin.language(
                "新しい研究を開く前に、研究タブで既存の枝を保存してください。",
                "Save the existing branches in the Study tab before opening a new study.",
            )
        else:
            self._open_study(study, carried_reply=reply if config is not None else None)

    def _open_study(self, study: StudyDocument, *, carried_reply: SearchReply | None = None) -> None:
        self._cancel_study()
        self.session.pause()
        self._clear_animation()
        self._reset_match_analysis_control()
        self.study = study
        self.in_study = True
        self.clear_preview()
        self.notice = ""
        selected_branch = max(0, study.selected_node.node_id - len(study.mainline))
        self._branch_page = selected_branch // _PAGE_SIZE
        if carried_reply is not None and carried_reply.request.position == study.selected_node.position:
            self._study_reply = carried_reply
        elif study.analysis_config.visible:
            self._start_study_analysis()

    def choose_candidate(self, coordinate: Coordinate) -> None:
        if not self.in_study:
            return
        try:
            self.study.preview_move(coordinate)
        except ValueError:
            self.clear_preview()
            self.notice = self.skin.language("この局面では試せない手です。", "That move cannot be tried from this position.")
        else:
            self.preview = coordinate
            self.notice = ""

    def clear_preview(self) -> None:
        self.preview = None
        if self.study is not None:
            self.study.clear_preview()

    def _study_node_changed(self) -> None:
        self.clear_preview()
        self._cancel_study()
        if self.analysis_config.visible:
            self._start_study_analysis()

    def create_branch(self) -> None:
        if self.preview is not None:
            node = self.study.create_branch()
            self._unsaved_branches = True
            self._branch_page = (node.node_id - len(self.study.mainline)) // _PAGE_SIZE
            self._study_node_changed()
            self.notice = self.skin.language("枝を追加しました。保存で記録できます。", "Branch added. Save to keep it on disk.")

    def return_to_mainline(self) -> None:
        self.study.return_to_mainline()
        self._study_node_changed()

    def select_study_node(self, node_id: int) -> None:
        self.study.select_node(node_id)
        self._study_node_changed()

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
    def branch_summary(self) -> str:
        count = len(self.study.nodes) - len(self.study.mainline)
        return self.skin.language(f"保存対象の枝  {count}", f"Branches to save  {count}")

    @property
    def branch_page(self) -> tuple[StudyNode, ...]:
        start = len(self.study.mainline) + self._branch_page * _PAGE_SIZE
        return self.study.nodes[start:start + _PAGE_SIZE]

    @property
    def has_more_branches(self) -> bool:
        return len(self.study.nodes) - len(self.study.mainline) > _PAGE_SIZE

    def next_branches(self) -> None:
        count = len(self.study.nodes) - len(self.study.mainline)
        self._branch_page = (self._branch_page + 1) % ((count + _PAGE_SIZE - 1) // _PAGE_SIZE)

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
            self.select_study_node(sequence)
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
                save_study(self.save_dir / "study.json", self.study)
                self._unsaved_branches = False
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
                study = load_study(self.save_dir / "study.json")
                if not _standard_position(study.initial_position):
                    raise ValueError(t("標準8×8の研究を選んでください。", "Select a standard 8×8 study."))
                self._open_study(study)
                self._unsaved_branches = False
            else:
                match = load_match(self.save_dir / "match.json")
                if not _standard_position(match.initial_position):
                    raise ValueError(t("標準8×8の対局を選んでください。", "Select a standard 8×8 match."))
                self._replace_match(match)
        except FileNotFoundError:
            self.notice = t("まだ保存がありません。", "There is no saved file yet.")
        except (OSError, ValueError) as error:
            self.notice = t(f"読み込めませんでした。 {error}", f"Could not load. {error}")
        else:
            self.notice = t("研究を読み込みました。", "Study loaded.") if self.in_study else t("対局を読み込みました。", "Match loaded.")

    def handle(self, event: pygame.event.Event, viewport: Viewport) -> None:
        if event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            point = viewport.logical(event.pos)
            if not self.skin.click(point) and self.settings is None and self.picker is None:
                if (square := self.geometry.square_at(point)) is not None:
                    self.board_focus = square
                    self.play_square(square)
        elif event.type == pygame.KEYDOWN:
            self._handle_key(event.key, getattr(event, "mod", 0))

    def _handle_key(self, key: int, mods: int) -> None:
        if key == pygame.K_TAB:
            self.skin.cycle_focus(bool(mods & pygame.KMOD_SHIFT))
        elif key == pygame.K_ESCAPE:
            if self.settings is not None or self.picker is not None:
                self.close_dialog()
            elif self.in_study and self.preview is not None:
                self.clear_preview()
            elif self.in_study:
                self.show_match()
            else:
                self.toggle_pause()
        elif key in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.skin.activate_focused():
            return
        elif self.settings is None and self.picker is None:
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


def run_game() -> int:
    pygame.display.init()
    pygame.font.init()
    runtime = SearchRuntime(bridge_path=_frozen_bridge())
    try:
        window = pygame.display.set_mode(CANVAS_SIZE, pygame.RESIZABLE)
        pygame.display.set_caption("リバーシEX")
        canvas = pygame.Surface(CANVAS_SIZE)
        game = GameUI(runtime, data_directory())
        clock = pygame.time.Clock()
        while True:
            viewport = Viewport.fit(window.get_size())
            now = pygame.time.get_ticks()
            game.update(now)
            draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    return 0
                if event.type in (pygame.KEYDOWN, pygame.MOUSEBUTTONUP):
                    game.handle(event, viewport)
                    draw_game(canvas, game, viewport.logical(pygame.mouse.get_pos()), now)
            window.fill(palette.BACKGROUND)
            image = canvas if viewport.rect.size == CANVAS_SIZE else pygame.transform.smoothscale(canvas, viewport.rect.size)
            window.blit(image, viewport.rect)
            pygame.display.flip()
            clock.tick(60)
    finally:
        runtime.close()
        pygame.quit()
        runtime.wait_closed()
