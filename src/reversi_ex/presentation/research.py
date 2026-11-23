"""Research controls embeddable beside the shared Pygame board."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, master_ms_options, resolve_profile
from reversi_ex.ai.result import EngineResult
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.analysis import StudyAnalysis
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import (
    CandidateEvaluation, candidate_evaluation, evaluation_series, improvements, legal_candidates, score_for,
)
from reversi_ex.domain import Cell, Coordinate, count_discs, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board
from reversi_ex.storage.study_records import StudyLibrary, load_study, load_study_analysis, save_study_analysis
from reversi_ex.study import StudyDocument, StudyOrigin
from reversi_ex.study.openings import OpeningTable
from reversi_ex.study.standard import (
    can_export_standard_transcript, format_standard_position, format_standard_transcript, is_standard_position,
    parse_egaroucid_game_json, parse_standard_position, parse_standard_transcript,
)

from . import palette
from .board_view import BoardGeometry, draw_board, square_name
from .editor_fields import EditorField, position_text_input
from .research_graph import draw_graph
from .research_library import ResearchLibraryView
from .table_view import DIFFICULTY_LABELS, ENGINE_LABELS, color_label, evaluation_label, outcome_label
from .widgets import Skin, Viewport


_STUDY_FILE = "study.rexstudy.json"
_IMPORT_FILES = {
    "transcript": "transcript.txt", "position": "position.txt", "legacy": "board.txt", "egaroucid": "egaroucid.json",
}
_IMPORT_LABELS = {
    "transcript": ("標準棋譜", "Transcript"), "position": ("標準局面", "Position"),
    "legacy": ("旧EX盤面", "EX board"), "egaroucid": ("Egaroucid", "Egaroucid"),
}
_TERMS = {
    "complete": ("計算済み", "Computed"), "incomplete": ("未完了", "Incomplete"),
    "uncomputed": ("未計算", "Uncomputed"), "estimated": ("推定", "Estimate"),
    "exact": ("確定", "Exact"), "unreported": ("境界の報告なし", "Bound unreported"),
    "upper": ("上限", "Upper bound"), "lower": ("下限", "Lower bound"),
    "actual_discs": ("実石数方式", "Actual-disc scoring"),
    "wdl": ("勝敗", "Win/draw/loss"),
    "egaroucid_discs": ("Egaroucid方式", "Egaroucid scoring"),
    "ex_pt_v1_most": ("EX v1 多数勝利", "EX v1 most-discs"),
    "ex_pt_v1_least": ("EX v1 少数勝利", "EX v1 fewest-discs"),
    "ex_pt_v2_most": ("EX v2 多数勝利", "EX v2 most-discs"),
    "ex_pt_v2_least": ("EX v2 少数勝利", "EX v2 fewest-discs"),
    "ex_pt_v3_most": ("EX v3 多数勝利", "EX v3 most-discs"),
    "ex_pt_v3_least": ("EX v3 少数勝利", "EX v3 fewest-discs"),
    "rules": ("ルール", "Rules"), "book": ("定石帳", "Book"), "search": ("探索", "Search"),
    "tt": ("置換表", "Transposition table"),
    "partial": ("完了済みの途中結果", "Completed checkpoint"),
    "fallback": ("暫定手", "Fallback"), "none": ("評価なし", "No evaluation"),
    "discs": ("石", "discs"),
    "terminal_line_disc_difference": ("読み切った手順の実石差", "Actual discs in resolved line"),
    "timeout": ("時間切れ", "Time limit reached"), "cancelled": ("停止済み", "Stopped"),
    "preempted": ("別の探索を優先", "Paused for another search"),
    "unsupported": ("解析条件が非対応", "Unsupported analysis settings"),
    "unsupported_board_size": ("Egaroucidには8×8盤面が必要です", "Egaroucid requires an 8×8 board"),
    "unsupported_walls": ("Egaroucidは壁に非対応です", "Egaroucid requires a board without walls"),
    "unsupported_victory": ("Egaroucidには多数勝利が必要です", "Egaroucid requires most-discs victory"),
    "outside_eval_domain": ("Egaroucidの評価対象外の局面です", "Position is outside Egaroucid's evaluation domain"),
    "minimum_discs": ("非終局のEgaroucid解析には石が4枚以上必要です", "Egaroucid needs at least four discs in a nonterminal position"),
    "unsupported_scoring": ("採点法が非対応", "Scoring policy unsupported"),
    "unsupported_level": ("難易度が非対応", "Level unsupported"),
    "unsupported_search_mode": ("探索方式が非対応", "Search mode unsupported"),
    "unsupported_book_policy": ("定石設定が非対応", "Book policy unsupported"),
    "invalid_budget": ("探索時間の指定が無効", "Invalid search budget"),
    "engine_version_mismatch": ("保存時のエンジン版を利用できません", "Saved engine version is unavailable"),
    "bridge_missing": ("ネイティブ実行ファイルがありません", "Native executable missing"),
    "cpu_unsupported": ("このCPUはネイティブ版に非対応です", "CPU unsupported by native engine"),
    "eval_initialization_failed": ("評価資産を読み込めません", "Evaluation assets unavailable"),
    "book_initialization_failed": ("定石帳を読み込めません", "Opening book unavailable"),
    "hash_initialization_failed": ("探索テーブルを初期化できません", "Could not initialize search table"),
    "launch_failed": ("エンジンを起動できません", "Could not start the engine"),
    "startup_timeout": ("エンジンの起動が時間切れ", "Engine startup timed out"),
    "bridge_exited": ("ネイティブエンジンが終了しました", "Native engine exited"),
    "protocol_error": ("エンジンとの通信エラー", "Engine communication error"),
    "failed": ("解析に失敗しました", "Analysis failed"), "search_failed": ("探索に失敗しました", "Search failed"),
}
_CAPABILITY_LABELS = {
    "Egaroucid requires an 8×8 board.": "unsupported_board_size",
    "Egaroucid requires a board without walls.": "unsupported_walls",
    "Egaroucid requires the most-discs victory rule.": "unsupported_victory",
    "Egaroucid requires at least four discs for a nonterminal search.": "minimum_discs",
    "Egaroucid does not support the requested scoring policy.": "unsupported_scoring",
}
_DIFFICULTIES_JA = dict(zip(DifficultyId, ("入門", "易しい", "ふつう", "難しい", "とても難しい", "MASTER")))


def _term(skin: Skin, value: str | None) -> str:
    if value is None:
        return "–"
    return skin.language(*_TERMS[value]) if value in _TERMS else value


def _reply_label(skin: Skin, status: str, error: str | None) -> str:
    if error in _CAPABILITY_LABELS:
        return _term(skin, _CAPABILITY_LABELS[error])
    label = _term(skin, status)
    return f"{label} · {error}" if error else label


def _difficulty(skin: Skin, difficulty: DifficultyId) -> str:
    return skin.language(_DIFFICULTIES_JA[difficulty], DIFFICULTY_LABELS[difficulty])


def _asset_label(skin: Skin, asset_id: str | None) -> str:
    if asset_id is None or asset_id.startswith("unverified"):
        value = skin.language("未検証", "unverified")
    elif asset_id == "builtin":
        value = skin.language("内蔵", "built-in")
    else:
        value = asset_id
    return skin.language(f"資産 {value}", f"Assets {value}")


def _search_detail(skin: Skin, evaluation: EngineResult | CandidateEvaluation) -> str:
    depth = evaluation.depth if evaluation.depth is not None else "–"
    detail = skin.language(f"深さ {depth}", f"Depth {depth}")
    bound = _term(skin, evaluation.bound)
    if evaluation.bound == "exact" and evaluation.completeness == "estimated":
        bound = skin.language("窓内", "In-window")
    detail += f" · {bound} · {_term(skin, evaluation.completeness)}"
    selectivity = getattr(evaluation, "mpc_percent", None)
    if selectivity is not None:
        detail += f" · MPC {selectivity}%"
    elif evaluation.selective:
        detail += " · " + skin.language("選択探索", "Selective")
    return detail


@dataclass(slots=True)
class _TextEntry:
    key: str
    field: EditorField
    bounds: pygame.Rect
    apply: Callable[[str], None]


class ResearchPanel:
    def __init__(
        self, document: StudyDocument, runtime: SearchRuntime, *, save_dir: Path,
        on_edit: Callable[[StudyOrigin], None] | None = None,
        on_play: Callable[[StudyOrigin], None] | None = None,
        on_open: Callable[[StudyDocument], None] | None = None,
        can_return_to_source: Callable[[str], bool] | None = None,
        on_return_to_source: Callable[[str], None] | None = None,
        openings: OpeningTable | None = None,
    ) -> None:
        self.document = document
        self.analysis = StudyAnalysis(document, runtime)
        self._save_dir = Path(save_dir)
        self._on_edit, self._on_play, self._on_open = on_edit, on_play, on_open
        self._can_return_to_source = can_return_to_source
        self._on_return_to_source = on_return_to_source
        self._openings = openings
        self._basic_openings: dict[bool, OpeningTable] = {}
        self._auto_for = None
        self._tab = "analysis"
        self._full_candidates = False
        self._candidate_page = 0
        self._active_candidate = None
        self._pv_due: int | None = None
        self._candidate_result = None
        self._candidate_node = None
        self._legal_candidates = ()
        self._view = Cell.BLACK
        self._branch_page = 0
        self._series_page = 0
        self._improvement_page = 0
        self._chart_revision = None
        self._series = ()
        self._series_profiles = {}
        self._improvements = ()
        self._pending_import: StudyDocument | None = None
        self._entry: _TextEntry | None = None
        self._viewport: Viewport | None = None
        self._skin: Skin | None = None
        self._library = StudyLibrary(self._save_dir)
        self._library_view = ResearchLibraryView(self._library, document)
        self.notice = ""
        try:
            self.analysis.restore(load_study_analysis(self._cache_path, document))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            self.notice = str(exc)

    @property
    def _cache_path(self) -> Path:
        identity = sha256(self.document.document_id.encode()).hexdigest()
        return self._save_dir / f"study-{identity}.analysis.json"

    @property
    def _selection(self) -> tuple[int, int]:
        return self.document.selection_revision, self.document.analysis_revision

    def update(self) -> None:
        if self._auto_for != self._selection:
            self._auto_for = self._selection
            self._candidate_page = 0
            self._active_candidate = None
            self._pv_due = None
            if self.document.analysis_config.visible and self.analysis.selected_evaluation() is None:
                self.analysis.start_current()
                self._auto_for = self._selection
        self.analysis.update()
        if self._pv_due is not None:
            now = pygame.time.get_ticks()
            if now >= self._pv_due:
                self._pv_due = now + 600 if self.document.advance_preview() else None

    def stop(self) -> None:
        self._auto_for = self._selection
        self._pv_due = None
        self.analysis.stop()
        if self._entry is not None:
            self._end_text(save=False)

    def select_node(self, node_id: int) -> None:
        self.document.select_node(node_id)
        self.update()

    def navigate_history(self, direction: Literal["first", "previous", "next", "latest"]) -> None:
        self.document.navigate_history(direction)
        self.update()

    def preview_move(self, coordinate: Coordinate) -> bool:
        self._pv_due = None
        try:
            self.document.preview_move(coordinate)
        except ValueError as exc:
            self._report_error(exc, ("この手をプレビューできません。", "Could not preview this move."))
            self._active_candidate = None
            return False
        self._active_candidate = coordinate
        self.notice = ""
        return True

    def clear_preview(self) -> None:
        self._pv_due = None
        self.document.clear_preview()
        self._active_candidate = None

    def create_branch(self) -> None:
        self.document.create_branch()
        self.update()

    def _toggle_pv(self, pv: tuple[Coordinate, ...]) -> None:
        if self._pv_due is None:
            self.document.preview_line(pv)
            self._active_candidate = pv[0]
            self._pv_due = pygame.time.get_ticks() + 600
        else:
            self._pv_due = None

    def _return_to_mainline(self) -> None:
        self.document.return_to_mainline()
        self.update()

    def _change_engine(self) -> None:
        profile = self.document.analysis_profile
        if profile.engine_id is EngineId.EX:
            self._set_profile(resolve_profile(EngineId.EGAROUCID, profile.difficulty_id))
        else:
            self.switch_analysis_to_ex()

    def switch_analysis_to_ex(self) -> None:
        profile = self.document.analysis_profile
        if profile.engine_id is not EngineId.EX:
            self._set_profile(resolve_profile(EngineId.EX, profile.difficulty_id))

    def _change_difficulty(self) -> None:
        profile = self.document.analysis_profile
        options = tuple(DifficultyId)
        difficulty = options[(options.index(profile.difficulty_id) + 1) % len(options)]
        self._set_profile(resolve_profile(profile.engine_id, difficulty))

    def _cycle_master_budget(self) -> None:
        profile = self.document.analysis_profile
        if profile.difficulty_id is DifficultyId.MASTER:
            options = master_ms_options(profile.engine_id)
            budget = next((value for value in options if value > profile.budget_ms), options[0])
            self._set_profile(replace(profile, budget_ms=budget))

    def _set_profile(self, profile: EngineProfile) -> None:
        config = self.document.analysis_config
        scoring_id = config.scoring_id
        if profile.engine_id is not config.profile.engine_id and scoring_id != "actual_discs":
            scoring_id = None
        self.document.set_analysis_config(replace(config, profile=profile, scoring_id=scoring_id))
        self.update()

    def _toggle_book(self) -> None:
        config = self.document.analysis_config
        default = resolve_profile(config.profile.engine_id, config.profile.difficulty_id)
        profile = replace(
            config.profile, book_enabled=not config.profile.book_enabled,
            book_accuracy=None if config.profile.book_enabled else default.book_accuracy,
        )
        self.document.set_analysis_config(replace(config, profile=profile))
        self.update()

    def _toggle_current(self) -> None:
        if self.analysis.current_pending:
            self.analysis.stop_current()
        else:
            self._show_evaluation()
            self.analysis.start_current(retry_native=True)
        self._auto_for = self._selection

    def _toggle_full(self) -> None:
        if self.analysis.full_pending:
            self.analysis.stop_full()
        else:
            self._show_evaluation()
            self.analysis.start_full()
            self._auto_for = self._selection

    def _show_evaluation(self) -> None:
        if not self.document.analysis_config.visible:
            self.document.set_analysis_config(replace(self.document.analysis_config, visible=True))
            self._auto_for = self._selection

    def _toggle_evaluation(self) -> None:
        config = self.document.analysis_config
        self.document.set_analysis_config(replace(config, visible=not config.visible))
        self.update()

    def _toggle_candidates(self) -> None:
        self._full_candidates = not self._full_candidates
        self._candidate_page = 0

    def _derive(self, *, for_match: bool) -> None:
        callback = self._on_play if for_match else self._on_edit
        if callback is not None:
            self._run(lambda: callback(self.document.origin(for_match=for_match)))

    def _return_to_source(self, source_id: str) -> None:
        if self._can_return_to_source is not None and self._on_return_to_source is not None:
            if self._can_return_to_source(source_id):
                self._run(lambda: self._on_return_to_source(source_id))
            else:
                self.notice = self._skin.language("元の対局を取得できません。", "Source match unavailable.")

    def _run(self, action: Callable[[], None]) -> None:
        try:
            self.notice = ""
            action()
        except (OSError, ValueError, pygame.error) as exc:
            self._report_error(exc, ("操作を完了できません。", "Could not complete the action."))

    def _report_error(self, error: Exception, labels: tuple[str, str]) -> None:
        label = self._skin.language(*labels) if self._skin is not None else labels[1]
        self.notice = f"{label} {error}".rstrip()

    def save(self) -> None:
        if self._entry is not None and not self._end_text(save=True):
            if self._entry.field.composition:
                t = self._skin.language
                raise ValueError(t("変換中の文字を確定してください。", "Finish text composition before saving."))
            raise ValueError(self.notice)
        path = self._library.save(self.document)
        save_study_analysis(self._cache_path, self.document, self.analysis.evaluations)
        if self._tab == "library":
            self._library_view.refresh()
        self.notice = str(path)

    def _prepare_import(self, kind: str) -> None:
        self._pending_import = None
        if kind == "study":
            try:
                self._pending_import = load_study(self._save_dir / _STUDY_FILE)
            except FileNotFoundError:
                self._pending_import = load_study(self._save_dir / "study.json")
            return
        file = self._save_dir / _IMPORT_FILES[kind]
        text = file.read_text(encoding="utf-8-sig")
        if kind == "transcript":
            self._pending_import = parse_standard_transcript(text, name=file.stem)
        elif kind == "egaroucid":
            self._pending_import = parse_egaroucid_game_json(text, name=file.stem)
        else:
            parser = parse_standard_position if kind == "position" else parse_legacy_board
            self._pending_import = StudyDocument(parser(text), name=file.stem)

    def _commit_import(self) -> None:
        if self._pending_import is not None and self._on_open is not None:
            candidate = self._pending_import
            self._on_open(candidate)
            self._pending_import = None

    def _open_library_study(self, document_id: str) -> None:
        if self._on_open is not None:
            # The active document may contain unsaved changes since its last save.
            if document_id != self.document.document_id:
                self._on_open(self._library.load(document_id))

    def _export(self, kind: str, skin: Skin) -> None:
        self._save_dir.mkdir(parents=True, exist_ok=True)
        if kind == "csv":
            path = self._save_dir / "analysis.csv"
            export_analysis_csv(path, self.document, self.analysis.evaluations, view=self._view)
        elif kind == "png":
            path = self._save_dir / "board.png"
            position = self.document.displayed_position
            image = pygame.Surface((880, 880))
            image.fill(palette.BACKGROUND)
            geometry = BoardGeometry.fit(position.topology, pygame.Rect(35, 35, 810, 810))
            _draw_static_board(image, skin, geometry, position)
            pygame.image.save(image, path)
        else:
            path = self._save_dir / _IMPORT_FILES[kind]
            text = (
                format_standard_transcript(self.document)
                if kind == "transcript" else format_standard_position(self.document.displayed_position)
            )
            path.write_text(text + "\n", encoding="utf-8")
        self.notice = str(path)

    def _clear_analysis(self) -> None:
        self._cache_path.unlink(missing_ok=True)
        self.analysis.clear()
        self._auto_for = self._selection

    def _start_text(self, key: str, text: str, bounds: pygame.Rect, apply: Callable[[str], None], *, multiline: bool) -> None:
        if self._entry is not None:
            if self._entry.key == key:
                self._skin.focus = key
                return
            if not self._end_text(save=True):
                return
        field = EditorField("", None, text, selected=False, multiline=multiline)
        self._entry = _TextEntry(key, field, bounds, apply)
        self._skin.focus = key
        pygame.key.start_text_input()
        position_text_input(bounds, self._viewport)

    def _end_text(self, *, save: bool) -> bool:
        if self._entry is None:
            return True
        if save:
            if self._entry.field.composition:
                return False
            try:
                self._entry.apply(self._entry.field.text)
            except (OSError, ValueError) as exc:
                self.notice = str(exc)
                return False
        self.notice = ""
        self._skin.focus = self._entry.key
        self._entry = None
        pygame.key.stop_text_input()
        return True

    def _text_button(self, surface, skin, key, label, bounds, text, apply, *, multiline=False) -> None:
        bounds = pygame.Rect(bounds)
        field_bounds = bounds.copy()
        field_bounds.width -= 86
        active = self._entry is not None and self._entry.key == key
        skin.button(surface, key, "" if active else label, tuple(field_bounds if active else bounds),
                    lambda: self._start_text(key, text, field_bounds, apply, multiline=multiline))
        if active:
            if self._entry.bounds != field_bounds:
                self._entry.bounds = field_bounds
                position_text_input(field_bounds, self._viewport)
            self._entry.field.draw(surface, skin, field_bounds, focused=skin.focus == key)
            skin.button(surface, "research-cancel-text", skin.language("取消", "Cancel"),
                        (bounds.right - 81, bounds.y, 81, bounds.height),
                        lambda: self._end_text(save=False))

    def _escape(self) -> bool:
        if self._pending_import is not None:
            self._pending_import = None
        elif self._pv_due is not None:
            self._pv_due = None
        elif self.document.preview_position is not None:
            self.clear_preview()
        elif self.analysis.current_pending or self.analysis.full_pending:
            self._auto_for = self._selection
            self.analysis.stop_full()
            self.analysis.stop_current()
        else:
            return False
        return True

    def handle(self, event: pygame.event.Event, viewport: Viewport | None = None) -> bool:
        """Consume research shortcuts and keep input local to an active field."""
        entry = self._entry
        if viewport is not None and viewport != self._viewport:
            self._viewport = viewport
            if entry is not None:
                position_text_input(entry.bounds, viewport)
        if event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
            return self._escape() or entry is not None
        if entry is not None:
            field = entry.field
            skin = self._skin
            if event.type == pygame.TEXTEDITING:
                if event.text:
                    skin.focus = entry.key
                field.composition = event.text
            elif event.type == pygame.TEXTINPUT:
                skin.focus = entry.key
                field.composition = ""
                field.insert(event.text)
            elif event.type == pygame.WINDOWFOCUSLOST:
                field.composition = ""
            elif event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    self._end_text(save=skin.focus != "research-cancel-text")
                elif event.key == pygame.K_TAB:
                    if not field.composition:
                        skin.focus = entry.key if skin.focus == "research-cancel-text" else "research-cancel-text"
                elif skin.focus != "research-cancel-text":
                    self._run(lambda: field.key(event))
            elif event.type == pygame.KEYUP:
                pass
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                point = viewport.logical(event.pos) if viewport is not None else event.pos
                over_field = any(button.rect.collidepoint(point) for button in skin.buttons
                                 if button.key in (entry.key, "research-cancel-text"))
                return not over_field and not self._end_text(save=True)
            else:
                return False
            return True
        if event.type != pygame.KEYDOWN or getattr(event, "mod", 0) & (
            pygame.KMOD_CTRL | pygame.KMOD_ALT | pygame.KMOD_GUI | pygame.KMOD_SHIFT
        ):
            return False
        if event.key == pygame.K_v:
            self._toggle_evaluation()
        elif event.key == pygame.K_a:
            self._toggle_current()
        elif event.key == pygame.K_m:
            self._return_to_mainline()
        elif event.key in (pygame.K_PAGEUP, pygame.K_PAGEDOWN):
            self.navigate_history("previous" if event.key == pygame.K_PAGEUP else "next")
        else:
            return False
        return True

    def draw(self, surface: pygame.Surface, skin: Skin, bounds: pygame.Rect) -> None:
        bounds = pygame.Rect(bounds)
        self._skin = skin
        t = skin.language
        self._buttons(surface, skin, bounds, 0, (
            ("analysis", t("解析", "Analysis"), lambda: self._set_tab("analysis")),
            ("timeline", t("形勢・棋譜", "Timeline"), lambda: self._set_tab("timeline")),
            ("files", t("保存・入出力", "Study files"), lambda: self._set_tab("files")),
            ("library", t("研究一覧", "Library"), lambda: self._set_tab("library")),
        ), selected=self._tab)
        if self._tab == "analysis":
            self._draw_analysis(surface, skin, bounds)
        elif self._tab == "timeline":
            self._draw_timeline(surface, skin, bounds)
        elif self._tab == "files":
            self._draw_files(surface, skin, bounds)
        else:
            self._library_view.draw(
                surface, skin, bounds, save=lambda: self._run(self.save),
                open_study=(lambda identity: self._run(lambda: self._open_library_study(identity)))
                if self._on_open is not None else None,
                edit_button=partial(self._text_button, surface, skin),
                finish_edit=lambda: self._end_text(save=True),
            )
        if self._entry is not None:
            help_text = t("Enterで確定 · Tabで取消ボタンへ", "Enter to apply · Tab to Cancel")
        else:
            help_text = t("V 評価 · A 解析 · PgUp/PgDn 前後 · M 本譜 · Esc 停止",
                          "V Eval · A Analyze · PgUp/PgDn Browse · M Main line · Esc Stop")
        skin.text(surface, self.notice or help_text, (bounds.x, bounds.bottom - 20),
                  size=14, width=bounds.width, color=palette.LIGHT_STONE if self.notice else palette.TEXT_MUTED)

    def _set_tab(self, tab: str) -> None:
        if not self._end_text(save=True):
            return
        self._tab = tab
        self.notice = ""
        if tab == "library":
            self._run(self._library_view.refresh)

    def _buttons(self, surface, skin, area, offset, choices, *, selected=None, primary=None):
        width = (area.width - 5 * (len(choices) - 1)) // len(choices)
        for index, (key, label, action, *enabled) in enumerate(choices):
            skin.button(
                surface, f"research-{key}", label, (area.x + index * (width + 5), area.y + offset, width, 28),
                action, enabled=not enabled or enabled[0], selected=key == selected, primary=key == primary,
            )

    def _draw_analysis(self, surface, skin, area):
        t = skin.language
        profile = self.document.analysis_profile
        reply = self.analysis.current_reply
        cached = self.analysis.selected_evaluation()
        visible = self.document.analysis_config.visible
        result = None
        if visible:
            result = reply.result if reply is not None and reply.result is not None else None
            if result is None and cached is not None:
                result = cached.result
        finished, total = self.analysis.progress
        engine = ENGINE_LABELS[profile.engine_id]
        if (profile.engine_id is EngineId.EGAROUCID and reply is not None
                and reply.status not in ("complete", "partial", "cancelled", "preempted")
                and (reply.result is None or reply.result.score is None)):
            engine += " → EX"
        self._buttons(surface, skin, area, 33, (
            ("engine", engine, self._change_engine),
            ("difficulty", _difficulty(skin, profile.difficulty_id), self._change_difficulty),
            ("current", t("停止", "Stop") if self.analysis.current_pending else t("局面解析", "Analyze position"),
             self._toggle_current),
        ), primary="current")
        self._buttons(surface, skin, area, 65, (
            ("full", t("全局停止", "Stop full") if self.analysis.full_pending
             else t("全局解析", "Analyze full"), self._toggle_full),
            ("visibility", t("評価を隠す", "Hide eval") if visible else t("評価を表示", "Show eval"),
             self._toggle_evaluation),
            ("candidates", t("上位3", "Top 3") if self._full_candidates else t("全候補", "All moves"),
             self._toggle_candidates, visible),
            ("book", t("定石帳なしで探索", "Skip book") if profile.book_enabled else t("定石帳を参照", "Use book"),
             self._toggle_book, resolve_profile(profile.engine_id, profile.difficulty_id).book_enabled),
        ))
        if not visible:
            status = t("評価は非表示です", "Evaluation hidden")
        elif self.analysis.stopping:
            status = t("解析を停止中", "Stopping analysis")
        elif self.analysis.current_preparing:
            status = t("ネイティブ解析を準備中", "Preparing native analysis")
        elif self.analysis.current_pending:
            status = t("現局面を解析中", "Analyzing position")
        elif reply is not None:
            status = _reply_label(skin, reply.status, reply.error)
        else:
            status = _term(skin, "uncomputed" if result is None else result.status)
        if total:
            issues = self.analysis.issues
            status += f"  |  {finished}/{total}"
            if issues:
                issue = issues[-1]
                status += f"  |  {len(issues)} · {_reply_label(skin, issue.status, issue.error)}"
        budget_width = 145
        skin.text(surface, status, (area.x, area.y + 99), size=15, width=area.width - budget_width - 5)
        budget = t(f"探索時間 {profile.budget_ms} ms", f"Search time {profile.budget_ms} ms")
        if profile.difficulty_id is DifficultyId.MASTER:
            skin.button(surface, "research-master-budget", budget + " ↻",
                        (area.right - budget_width, area.y + 96, budget_width, 22), self._cycle_master_budget)
        else:
            skin.text(surface, budget, (area.right, area.y + 99), size=14, align="topright", width=budget_width)

        node = self.document.selected_node
        if result is not self._candidate_result or node.node_id != self._candidate_node:
            self._candidate_result = result
            self._candidate_node = node.node_id
            self._legal_candidates = legal_candidates(node.position, result) if result is not None else ()
        candidates = self._legal_candidates
        if result is not None and result.score is not None:
            counts = count_discs(node.position)
            score = score_for(result.score, result.perspective, self._view)
            color = color_label(skin, self._view)
            score_text = evaluation_label(skin, result, score)
            if result.value_kind == "terminal_line_disc_difference":
                score_text = f"{score:+d} {_term(skin, result.value_kind)}"
            label = f"{t(f'{color}視点', f'{color} view')} · {score_text}"
            if result.source == "rules":
                terminal = resolve_turn(node.position).result
                if terminal and terminal.winner is not None:
                    winner = color_label(skin, terminal.winner)
                    outcome = t(f"{winner}の勝ち", f"{winner} wins")
                else:
                    outcome = t("引き分け", "Draw")
                label = f"{outcome} · {label}"
                actual = score_for(counts.black - counts.white, Cell.BLACK, self._view)
                skin.text(surface, t(f"実石数 黒 {counts.black} / 白 {counts.white} · 実石差 {actual:+d}",
                                     f"Actual discs B {counts.black} / W {counts.white} · margin {actual:+d}"),
                          (area.x, area.y + 177), size=14, width=area.width, color=palette.TEXT_MUTED)
            skin.text(surface, label, (area.x, area.y + 120), size=15, width=area.width)
            meta = f"{_term(skin, result.scoring_id)} · {_term(skin, result.source)}"
            if profile.engine_id is EngineId.EX:
                meta += f" · {profile.engine_version}"
            bounds = _search_detail(skin, result)
            if result.passed is not None:
                color = color_label(skin, result.passed)
                bounds += t(f" · {color}はパス", f" · {color} passed")
            skin.text(surface, meta, (area.x, area.y + 140), size=14, width=area.width, color=palette.TEXT_MUTED)
            skin.text(surface, bounds, (area.x, area.y + 157), size=14, width=area.width, color=palette.TEXT_MUTED)
        page_size = 3
        page_count = max(1, (len(candidates) + page_size - 1) // page_size)
        page = self._candidate_page % page_count if self._full_candidates else 0
        shown = candidates[page * page_size:(page + 1) * page_size]
        partial = self._full_candidates and (
            not getattr(result, "all_candidates", True)
            or result is not None and result.legal_count is not None and len(candidates) < result.legal_count
        )
        candidate_asset = None
        if shown:
            selected = next((item for item in shown if item.move == self._active_candidate), shown[0])
            choices = []
            for rank, candidate in enumerate(shown, page * page_size + 1):
                candidate_value = candidate_evaluation(result, candidate)
                score = score_for(candidate_value.score, candidate_value.perspective, self._view)
                value = (outcome_label(skin, score) if candidate_value.unit == "wdl"
                         else f"{score:+d} {_term(skin, candidate_value.unit)}")
                label = f"{rank}. {square_name(candidate.move)} {value}"
                if candidate_value.source == "book":
                    label += f" · {_term(skin, 'book')}"
                choices.append((f"candidate-{candidate.move}", label, lambda move=candidate.move: self.preview_move(move)))
            self._buttons(surface, skin, area, 179, choices, selected=f"candidate-{selected.move}")
            value = candidate_evaluation(result, selected)
            candidate_asset = value.asset_id
            detail = f"{square_name(selected.move)} · {_term(skin, value.source)} · {_term(skin, value.scoring_id)}"
            detail += f" · {_term(skin, value.status)}"
            skin.text(surface, detail, (area.x, area.y + 209), size=13, width=area.width - 106 if partial else area.width)
            search_detail = _search_detail(skin, value)
            if value.value_kind == "terminal_line_disc_difference":
                search_detail = f"{_term(skin, value.value_kind)} · {search_detail}"
            skin.text(surface, search_detail, (area.x, area.y + 226), size=13, width=area.width)
            if selected.pv:
                sources = value.pv_sources or (value.source,)
                source = "/".join(_term(skin, key) for key in dict.fromkeys(sources))
                line = " ".join(map(square_name, selected.pv))
                caption = (t("読み筋の一部", "PV excerpt") if value.pv_complete is False
                           else t("読み筋", "PV"))
                skin.text(surface, f"{caption} ({source})  {line}",
                          (area.x, area.y + 244), size=13, width=area.width if len(selected.pv) == 1 else area.width - 100)
                if len(selected.pv) > 1:
                    label = t("PVを停止", "Stop PV") if self._pv_due is not None else t("PVを再生", "Play PV")
                    skin.button(surface, "research-pv", label, (area.right - 96, area.y + 239, 96, 22),
                                lambda: self._run(lambda: self._toggle_pv(selected.pv)))
        if self._full_candidates and page_count > 1:
            label = t(f"次の候補 {page + 1}/{page_count}", f"Next candidates {page + 1}/{page_count}")
            skin.button(surface, "research-candidate-page", label, (area.right - 122, area.y + 261, 122, 22),
                        lambda: setattr(self, "_candidate_page", page + 1))
        if partial:
            skin.text(surface, t("候補は一部のみ", "Partial candidates"),
                      (area.right, area.y + 210), size=12, color=palette.TEXT_MUTED, align="topright")
        if result is not None and result.source not in ("none", "fallback", "rules"):
            asset_id = candidate_asset or result.asset_id
            if asset_id is None and profile.engine_id is EngineId.EX:
                asset_id = "builtin"
            asset_width = area.width - 127 if self._full_candidates and page_count > 1 else area.width
            skin.text(surface, _asset_label(skin, asset_id), (area.x, area.y + 267),
                      size=11, color=palette.TEXT_MUTED, width=asset_width)
        self._draw_branch_actions(surface, skin, area, 283)
        self._draw_openings(surface, skin, area, 349)

    def _draw_branch_actions(self, surface, skin, area, offset):
        t = skin.language
        preview = self.document.preview_position is not None
        self._buttons(surface, skin, area, offset, (
            ("branch", t("分岐を作る", "Keep as branch"), self.create_branch, preview),
            ("clear-preview", t("プレビュー解除", "Clear preview"), self.clear_preview, preview),
            ("mainline", t("本譜へ戻る", "Return to main line"), self._return_to_mainline),
        ), primary="branch")
        choices = (
            ("edit", t("表示局面を編集", "Edit shown board"), lambda: self._derive(for_match=False),
             self._on_edit is not None),
            ("play", t("表示局面から対局", "Play shown board"), lambda: self._derive(for_match=True),
             self._on_play is not None and self.document.origin().can_start_match),
        )
        source_id = self.document.source_match_id
        if (source_id is not None and self._can_return_to_source is not None and self._on_return_to_source is not None
                and self._can_return_to_source(source_id)):
            choices += (("return-source", t("元の対局へ戻る", "Return to source match"),
                         lambda: self._return_to_source(source_id)),)
        self._buttons(surface, skin, area, offset + 32, choices)

    def _draw_openings(self, surface, skin, area, offset):
        t = skin.language
        position = self.document.selected_node.position
        if not is_standard_position(position):
            return
        table = self._openings
        if table is None:
            japanese = t(True, False)
            if japanese not in self._basic_openings:
                self._basic_openings[japanese] = OpeningTable.basic(japanese=japanese)
            table = self._basic_openings[japanese]
        name = table.name(position) or t("未登録", "Unlisted")
        skin.text(surface, t(f"定石  {name}", f"Opening  {name}"), (area.x, area.y + offset), size=15, width=area.width)
        links = table.suggestions(position)
        if links:
            self._buttons(surface, skin, area, offset + 21, tuple(
                (f"opening-{move}", f"{square_name(move)} {label}", lambda coordinate=move: self.preview_move(coordinate))
                for move, label in links[:3]
            ))

    def _draw_timeline(self, surface, skin, area):
        t = skin.language
        revision = self.analysis.evaluation_revision, self._view
        if self._chart_revision != revision:
            evaluations = self.analysis.evaluations
            self._series = evaluation_series(self.document, evaluations, view=self._view)
            self._series_profiles = {entry.profile.fingerprint: entry.profile for entry in evaluations}
            self._improvements = improvements(self.document, evaluations)
            self._chart_revision = revision
        group = ()
        visible = self.document.analysis_config.visible
        if self._series and visible:
            head = self._series[self._series_page % len(self._series)]
            second = next((entry for entry in self._series if entry != head and entry.key[2:] == head.key[2:]), None)
            group = (head, second) if second is not None else (head,)
        self._buttons(surface, skin, area, 33, (
            ("view", t("黒視点", "Black view") if self._view is Cell.BLACK else t("白視点", "White view"), self._flip_view),
            ("series", t("次の系列", "Next series"), lambda: setattr(self, "_series_page", self._series_page + 1),
             visible and len(self._series) > 1),
        ))
        for index, item in enumerate(group):
            fingerprint, _, _, asset_id, _, scoring, source, *_ = item.key
            profile = self._series_profiles[fingerprint]
            label = (f"{ENGINE_LABELS[profile.engine_id]} {_difficulty(skin, profile.difficulty_id)} · "
                     f"{_term(skin, scoring)} · {_term(skin, source)} · {_term(skin, item.unit)} · {profile.budget_ms} ms")
            color = palette.ACCENT if index == 0 else "#e4ad68"
            y = area.y + 64 + index * 33
            skin.text(surface, label, (area.x, y), size=13, width=area.width, color=color)
            version = profile.engine_version[:12]
            skin.text(surface, f"{_asset_label(skin, asset_id)} · {version}",
                      (area.x, y + 15), size=11, width=area.width, color=color)
        node_id = self.document.selected_node.node_id
        draw_graph(
            surface, skin, pygame.Rect(area.x, area.y + (130 if len(group) == 2 else 105), area.width,
                                       91 if len(group) == 2 else 116), group,
            len(self.document.mainline), node_id, self.select_node, visible=visible,
        )
        if self._improvements and visible:
            suggestion = self._improvements[self._improvement_page % len(self._improvements)]
            label = (f"{suggestion.node_id} · {square_name(suggestion.played)} → {square_name(suggestion.better)} "
                     f"({suggestion.difference} {_term(skin, suggestion.unit)}, {_term(skin, suggestion.scoring_id)})")
            self._buttons(surface, skin, area, 228, (
                ("improvement", label, lambda: self.select_node(suggestion.node_id)),
                ("next-improvement", t("次の改善候補", "Next improvement"),
                 lambda: setattr(self, "_improvement_page", self._improvement_page + 1), len(self._improvements) > 1),
            ))
        self._draw_branch_actions(surface, skin, area, 261)
        node = self.document.selected_node
        label = node.annotation.splitlines()[0] if node.annotation else t("注釈を入力", "Add annotation")
        self._text_button(surface, skin, "research-annotation", label, (area.x, area.y + 326, area.width, 28),
                          node.annotation, lambda text: self.document.set_annotation(text, node_id=node.node_id),
                          multiline=True)
        branch_count = len(self.document.nodes) - len(self.document.mainline)
        if branch_count:
            page = self._branch_page % ((branch_count + 2) // 3)
            start = len(self.document.mainline) + page * 3
            choices = tuple(
                (f"branch-{node.node_id}", f"{node.node_id} · {square_name(node.move)}",
                 lambda node_id=node.node_id: self.select_node(node_id))
                for node in self.document.nodes[start:start + 3]
            )
            if branch_count > 3:
                choices += (("branch-page", t("次の枝", "More branches"),
                             lambda: setattr(self, "_branch_page", page + 1)),)
            self._buttons(surface, skin, area, 359, choices, selected=f"branch-{node_id}")

    def _flip_view(self) -> None:
        self._view = Cell.WHITE if self._view is Cell.BLACK else Cell.BLACK

    def _draw_files(self, surface, skin, area):
        t = skin.language
        can_open = self._on_open is not None
        self._buttons(surface, skin, area, 33, (
            ("save", t("研究を保存", "Save study"), lambda: self._run(self.save)),
            ("load", t("研究を読む", "Load study"), lambda: self._run(lambda: self._prepare_import("study")), can_open),
            ("clear-cache", t("解析値を消去", "Clear analysis"), lambda: self._run(self._clear_analysis)),
        ), primary="save")
        self._buttons(surface, skin, area, 65, tuple(
            (f"import-{kind}", t(*labels),
             lambda key=kind: self._run(lambda: self._prepare_import(key)), can_open)
            for kind, labels in _IMPORT_LABELS.items()
        ))
        standard_board = is_standard_position(self.document.displayed_position)
        self._buttons(surface, skin, area, 97, (
            ("png", "PNG", lambda: self._run(lambda: self._export("png", skin))),
            ("csv", "CSV", lambda: self._run(lambda: self._export("csv", skin))),
            ("export-position", t("標準局面", "Position"), lambda: self._run(lambda: self._export("position", skin)),
             standard_board),
            ("export-transcript", t("標準棋譜", "Transcript"), lambda: self._run(lambda: self._export("transcript", skin)),
             can_export_standard_transcript(self.document)),
        ))
        summary = t("標準棋譜・局面には分岐や注釈が含まれません。CSVは解析値を出力します。",
                    "Transcript and position files omit branches and notes. CSV exports analysis values.")
        skin.paragraph(surface, summary, pygame.Rect(area.x, area.y + 130, area.width, 37), size=14)
        imported = self._pending_import
        if imported is not None:
            self._buttons(surface, skin, area, 170, (
                ("accept-import", t("この研究を開く", "Open this study"), lambda: self._run(self._commit_import), can_open),
                ("cancel-import", t("戻る", "Cancel"), lambda: setattr(self, "_pending_import", None)),
            ), primary="accept-import")
            position = imported.displayed_position
            topology = position.topology
            name = imported.name or t("無題", "Untitled")
            skin.text(surface, f"{name} · {topology.width}×{topology.height}",
                      (area.x, area.y + 208), width=area.width, size=15)
            preview = pygame.Rect(area.x + 36, area.y + 237, area.width - 72, 140)
            geometry = BoardGeometry.fit(position.topology, preview)
            _draw_static_board(surface, skin, geometry, position)
        else:
            skin.text(surface, str(self._save_dir), (area.x, area.y + 172), size=14, width=area.width)
            files = " · ".join(_IMPORT_FILES.values())
            skin.paragraph(surface, t(f"読込ファイル  {files}", f"Import files  {files}"),
                           pygame.Rect(area.x, area.y + 194, area.width, 40), size=14)


def _draw_static_board(surface, skin, geometry, position) -> None:
    draw_board(surface, skin, geometry, position, legal=frozenset(), last=None, focus=None, animation=None, now_ms=0)
