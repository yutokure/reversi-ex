"""Research controls embeddable beside the shared Pygame board."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pygame

from reversi_ex.ai.profiles import (
    EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile, master_ms_options,
    resolve_profile, set_ex_experiment, set_native_ex, supports_ex_experiment,
)
from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import SearchRuntime, capability_reason
from reversi_ex.analysis import StudyAnalysis
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import (
    CandidateEvaluation, candidate_evaluation, evaluation_series, improvements, legal_candidates, score_for,
)
from reversi_ex.domain import Cell, Color, Coordinate, Victory, count_discs, opponent, resolve_turn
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
from .help_view import draw_help
from .profile_controls import draw_ex_experiment, draw_profile_choices, ex_edition_label, profile_description
from .research_graph import draw_graph, move_numbers
from .research_library import ResearchLibraryView
from .table_view import DIFFICULTY_LABELS, ENGINE_LABELS, color_label, evaluation_label, outcome_label
from .widgets import CONTROL_PADDING, Skin, Viewport, dialog_panel, distribute, split_layout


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
    "wdl": ("勝敗評価", "Win/draw/loss"),
    "egaroucid_discs": ("Egaroucid方式", "Egaroucid scoring"),
    "ex_pt_v1_most": ("EX v1 多数勝利", "EX v1 most-discs"),
    "ex_pt_v1_least": ("EX v1 少数勝利", "EX v1 fewest-discs"),
    "ex_pt_v2_most": ("EX v2 多数勝利", "EX v2 most-discs"),
    "ex_pt_v2_least": ("EX v2 少数勝利", "EX v2 fewest-discs"),
    "ex_pt_v3_most": ("EX v3 多数勝利", "EX v3 most-discs"),
    "ex_pt_v3_least": ("EX v3 少数勝利", "EX v3 fewest-discs"),
    "ex_pt_v4_most": ("EX v4 多数勝利", "EX v4 most-discs"),
    "ex_pt_v4_least": ("EX v4 少数勝利", "EX v4 fewest-discs"),
    "ex_pt_v5_most": ("EX v5 多数勝利", "EX v5 most-discs"),
    "ex_pt_v5_least": ("EX v5 少数勝利", "EX v5 fewest-discs"),
    "ex_pt_v6_most": ("EX v6 多数勝利", "EX v6 most-discs"),
    "ex_pt_v6_least": ("EX v6 少数勝利", "EX v6 fewest-discs"),
    "rules": ("ルール", "Rules"), "book": ("定石帳", "Book"), "search": ("探索", "Search"),
    "tt": ("置換表", "Transposition table"),
    "partial": ("完了済みの途中結果", "Completed checkpoint"),
    "fallback": ("暫定手", "Fallback"), "none": ("評価なし", "No evaluation"),
    "discs": ("石", "discs"), "pt": ("EX点", "pt"),
    "terminal_line_disc_difference": ("手順上の実石差", "Actual discs in resolved line"),
    "depth_limit": ("深さ上限", "Depth limit reached"), "node_limit": ("ノード上限", "Node limit reached"),
    "invalid_checkpoint": ("探索結果の検証エラー", "Checkpoint validation failed"),
    "worker_exit": ("ワーカー異常終了", "Worker exited"),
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
_PROFILE_ARROWS = {
    pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0), pygame.K_UP: (0, -1), pygame.K_DOWN: (0, 1),
}


def _term(skin: Skin, value: str | None) -> str:
    if value is None:
        return "–"
    if value in ("level_6_presearch", "level_18_presearch"):
        return skin.language("深さ1の予備比較", "Preliminary depth 1")
    return skin.language(*_TERMS[value]) if value in _TERMS else value


def _reply_label(skin: Skin, status: str, error: str | None, result: EngineResult | None = None) -> str:
    if error in _CAPABILITY_LABELS:
        return _term(skin, _CAPABILITY_LABELS[error])
    label = _term(skin, status)
    if result and result.termination_reason and result.termination_reason != status:
        label += f" · {_term(skin, result.termination_reason)}"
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


def _take_row(area: pygame.Rect, height: int, *, gap: int = 4) -> pygame.Rect:
    row, rest = split_layout(area, height, gap=gap, vertical=True)
    area.update(rest)
    return row


def _label_cells(area: pygame.Rect, widths: tuple[int, ...], *, gap: int = 4) -> tuple[pygame.Rect, ...]:
    """Make enough room for translated labels whenever the whole row fits."""
    if not widths:
        return ()
    available = area.width - gap * (len(widths) - 1)
    if sum(widths) > available:
        return distribute(area, len(widths), gap=gap)
    extra, remainder = divmod(available - sum(widths), len(widths))
    left = area.left
    cells = []
    for index, label_width in enumerate(widths):
        width = label_width + extra + int(index < remainder)
        cells.append(pygame.Rect(left, area.top, width, area.height))
        left += width + gap
    return tuple(cells)


def _candidate_gap(best: CandidateEvaluation, item: CandidateEvaluation, mover: Color, victory: Victory) -> int | None:
    """Calculate a gap only for values produced on the same scale and horizon."""
    if (best.bound != "exact" or item.bound != "exact" or best.unit == "wdl"
            or (best.value_kind, best.scoring_id, best.source, best.depth, best.completeness,
                best.asset_id, best.mpc_percent, best.selective)
            != (item.value_kind, item.scoring_id, item.source, item.depth, item.completeness,
                item.asset_id, item.mpc_percent, item.selective)):
        return None
    gap = score_for(best.score - item.score, best.perspective, mover)
    if best.unit == "discs" and victory is Victory.LEAST:
        gap = -gap
    return gap if gap >= 0 else None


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
        self._rank_overlay = False
        self._pv_due: int | None = None
        self._pv_line: tuple[Coordinate, ...] = ()
        self._candidate_result = None
        self._candidate_node = None
        self._legal_candidates = ()
        self._view = Cell.BLACK
        self._branch_page = 0
        self._series_page = 0
        self._improvement_page = 0
        self._timeline_view = "graph"
        self._timeline_index = 0
        self._graph_windowed = False
        self._view_area = pygame.Rect(0, 0, 0, 0)
        self._chart_revision = None
        self._series = ()
        self._series_profiles = {}
        self._improvements = ()
        self._pending_import: StudyDocument | None = None
        self._pending_retirement: tuple[int, frozenset[int]] | None = None
        self._restoration: tuple[int, frozenset[int]] | None = None
        self._reveal_branch: int | None = None
        self._entry: _TextEntry | None = None
        self._profile_open = False
        self._profile_details_open = False
        self._help_topic: str | None = None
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

    @property
    def modal_open(self) -> bool:
        return (self._help_topic is not None or self._profile_open
                or self._pending_retirement is not None or self._restoration is not None)

    def update(self) -> None:
        if self._auto_for != self._selection:
            if self._auto_for is None or self._auto_for[0] != self._selection[0]:
                self._center_timeline()
            self._auto_for = self._selection
            self._candidate_page = 0
            self._active_candidate = None
            self._pv_due = None
            self._pv_line = ()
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
        self._profile_open = False
        self._help_topic = None
        self._pending_retirement = None
        self._restoration = None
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
        self._pv_line = ()
        try:
            self.document.preview_move(coordinate)
        except ValueError as exc:
            self._report_error(exc, ("この手をプレビューできません。", "Could not preview this move."))
            self._active_candidate = None
            return False
        self._active_candidate = coordinate
        if self._full_candidates:
            _, candidates = self._candidate_data()
            index = next((index for index, item in enumerate(candidates) if item.move == coordinate), None)
            if index is not None:
                self._candidate_page = index // 3
        self.notice = ""
        return True

    def clear_preview(self) -> None:
        self._pv_due = None
        self._pv_line = ()
        self.document.clear_preview()
        self._active_candidate = None

    def create_branch(self) -> None:
        self.document.create_branch()
        self.update()

    def _prepare_branch_retirement(self) -> None:
        if self._end_text(save=True):
            node_id = self.document.selected_node.node_id
            self._pending_retirement = node_id, self.document.branch_subtree(node_id)

    def _inspect_deleted_branch(self, node_id: int) -> None:
        if self._end_text(save=True):
            self._restoration = node_id, self.document.restorable_subtree(node_id)

    def _restore_branch(self, descendants: bool) -> None:
        node_id, expected = self._restoration
        if self.document.restorable_subtree(node_id) != expected:
            self._restoration = None
            raise ValueError(self._skin.language("分岐を選び直してください。", "Select the branch again."))
        self.document.restore_branch(node_id, descendants=descendants)
        self._restoration = None
        self._reveal_branch = node_id
        self.update()
        self.notice = self._skin.language("分岐を復元しました。保存で反映します。", "Branch restored. Save to keep.")

    def _confirm_branch_retirement(self) -> None:
        pending, self._pending_retirement = self._pending_retirement, None
        if pending is None:
            return
        node_id, nodes = pending
        if self.document.branch_subtree(node_id) != nodes:
            raise ValueError(self._skin.language("分岐を選び直してください。", "Select the branch again."))
        self.document.retire_branch(node_id)
        self.update()
        self.notice = self._skin.language(
            "分岐を削除しました。保存で反映します。", "Branch deleted. Save to keep.",
        )

    def _toggle_pv(self, pv: tuple[Coordinate, ...]) -> None:
        if self._pv_due is not None and self._pv_line == pv:
            self._pv_due = None
            return
        step, total = self.document.preview_progress
        if self._pv_line != pv or step == total:
            self._load_pv(pv)
        self._pv_due = pygame.time.get_ticks() + 600

    def _load_pv(self, pv: tuple[Coordinate, ...]) -> None:
        self.document.preview_line(pv)
        self._pv_line = pv
        self._active_candidate = pv[0]

    def _step_pv(self, pv: tuple[Coordinate, ...], forward: bool) -> None:
        self._pv_due = None
        if self._pv_line != pv:
            if forward:
                self._load_pv(pv)
        elif forward:
            self.document.advance_preview()
        else:
            self.document.retreat_preview()

    def _return_to_mainline(self) -> None:
        self.document.return_to_mainline()
        self.update()

    def _choose_engine(self, engine_id: EngineId) -> None:
        profile = self.document.analysis_profile
        if engine_id is not profile.engine_id:
            self._set_profile(resolve_profile(engine_id, profile.difficulty_id))

    def switch_analysis_to_ex(self) -> None:
        profile = self.document.analysis_profile
        if profile.engine_id is not EngineId.EX:
            self._set_profile(resolve_profile(EngineId.EX, profile.difficulty_id))

    def _choose_difficulty(self, difficulty: DifficultyId) -> None:
        profile = self.document.analysis_profile
        if difficulty is not profile.difficulty_id:
            self._set_profile(resolve_profile(profile.engine_id, difficulty))

    def _choose_budget(self, budget: int) -> None:
        profile = self.document.analysis_profile
        if budget != profile.budget_ms:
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
        if self._help_topic is not None:
            self._help_topic = None
        elif self._profile_open:
            self._profile_open = False
        elif self._pending_retirement is not None:
            self._pending_retirement = None
        elif self._restoration is not None:
            self._restoration = None
        elif self._pending_import is not None:
            self._pending_import = None
        elif self._pv_due is not None:
            self._pv_due = None
        elif self.document.preview_progress[1]:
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
        if self.modal_open:
            skin = self._skin
            if event.type == pygame.KEYDOWN:
                if event.key == pygame.K_TAB:
                    skin.cycle_focus(bool(getattr(event, "mod", 0) & pygame.KMOD_SHIFT))
                elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    skin.activate_focused()
                elif event.key in _PROFILE_ARROWS:
                    skin.focus_direction(_PROFILE_ARROWS[event.key])
            elif event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and event.button == 1:
                point = viewport.logical(event.pos) if viewport is not None else event.pos
                if event.type == pygame.MOUSEBUTTONDOWN:
                    skin.press(point)
                else:
                    skin.click(point)
            return True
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
        if event.type == pygame.MOUSEWHEEL:
            pos = getattr(event, "pos", pygame.mouse.get_pos())
            point = viewport.logical(pos) if viewport is not None else pos
            if self._view_area.collidepoint(point):
                if self._tab == "timeline":
                    self._change_timeline_page(-event.y)
                elif self._tab == "branches":
                    self._branch_page = max(0, self._branch_page - event.y)
                elif self._tab == "analysis" and self._full_candidates and len(self._candidate_data()[1]) > 3:
                    self._candidate_page -= event.y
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

    def draw(self, surface: pygame.Surface, skin: Skin, bounds: pygame.Rect, *, modal: bool = True) -> None:
        bounds = pygame.Rect(bounds)
        self._skin = skin
        t = skin.language
        area = bounds.copy()
        footer_height = skin.font(13, False).get_linesize() + 4
        area.height -= footer_height
        tabs = _take_row(area, skin.control_height(13, min_height=31), gap=5)
        choices = (
            ("analysis", t("解析", "Analysis")),
            ("timeline", t("形勢・棋譜", "Timeline")),
            ("branches", t("分岐・注釈", "Tree")),
            ("files", t("入出力", "Files")),
            ("library", t("研究一覧", "Library")),
        )
        font = skin.font(13, False)
        widths = tuple(font.size(label)[0] + 2 * CONTROL_PADDING for _, label in choices)
        for (key, label), rect in zip(choices, _label_cells(tabs, widths)):
            skin.tab(surface, f"research-{key}", label, rect, lambda key=key: self._set_tab(key),
                     selected=self._tab == key, text_size=13)
        self._view_area = area.copy()
        if self._tab == "analysis":
            self._draw_analysis(surface, skin, area)
        elif self._tab == "timeline":
            self._draw_timeline(surface, skin, area)
        elif self._tab == "branches":
            self._draw_branches(surface, skin, area)
        elif self._tab == "files":
            self._draw_files(surface, skin, area)
        else:
            # The library view owns its content layout below the page tabs.
            library_bounds = pygame.Rect(area.x, area.y - 33, area.width, area.height + 33)
            self._library_view.draw(
                surface, skin, library_bounds, save=lambda: self._run(self.save),
                open_study=(lambda identity: self._run(lambda: self._open_library_study(identity)))
                if self._on_open is not None else None,
                edit_button=partial(self._text_button, surface, skin),
                finish_edit=lambda: self._end_text(save=True),
            )
        if self._entry is not None:
            help_text = t("Enterで確定 · Tabで取消ボタンへ", "Enter to apply · Tab to Cancel")
        else:
            help_text = t("V 評価 · A 解析 · PgUp/PgDn 前後 · M 本譜 · Esc 停止",
                          "V Eval · A Run · PgUp/PgDn · M Main")
        skin.text(surface, self.notice or help_text, (bounds.x, bounds.bottom - footer_height),
                  size=13, width=bounds.width, color=palette.NOTICE if self.notice else palette.TEXT_MUTED)
        if modal:
            self.draw_modal(surface, skin)

    def draw_modal(self, surface: pygame.Surface, skin: Skin) -> None:
        if self._help_topic is not None:
            draw_help(surface, skin, self._help_topic, self._set_help_topic, lambda: self._set_help_topic(None))
        elif self._profile_open:
            self._draw_profile_dialog(surface, skin)
        elif self._pending_retirement is not None:
            self._draw_branch_retirement_dialog(surface, skin)
        elif self._restoration is not None:
            self._draw_restoration(surface, skin)

    def _set_tab(self, tab: str) -> None:
        if not self._end_text(save=True):
            return
        self._tab = tab
        self.notice = ""
        if tab == "library":
            self._run(self._library_view.refresh)

    def show_file_tools(self) -> None:
        self._set_tab("files")

    def _set_help_topic(self, topic: str | None) -> None:
        self._help_topic = topic

    def _buttons(self, surface, skin, area, offset, choices, *, selected=None, primary=None):
        self._button_row(surface, skin, pygame.Rect(area.x, area.y + offset, area.width, 28),
                         choices, selected=selected, primary=primary)

    def _button_row(self, surface, skin, area, choices, *, selected=None, primary=None, text_size=13, tooltips=None):
        selected_keys = selected if isinstance(selected, set) else {selected}
        widths = tuple(skin.font(text_size, key == primary).size(label)[0] + 2 * CONTROL_PADDING
                       for key, label, *_ in choices)
        for (key, label, action, *enabled), rect in zip(choices, _label_cells(area, widths)):
            skin.button(
                surface, f"research-{key}", label, rect, action, enabled=not enabled or enabled[0],
                selected=key in selected_keys, primary=key == primary, text_size=text_size,
                tooltip=tooltips.get(key) if tooltips is not None else None,
            )

    def _candidate_data(self) -> tuple[EngineResult | None, tuple[Candidate, ...]]:
        result = None
        if self.document.analysis_config.visible:
            reply = self.analysis.current_reply
            result = reply.result if reply is not None else None
            if result is None and (cached := self.analysis.selected_evaluation()) is not None:
                result = cached.result
        node = self.document.selected_node
        if result is not self._candidate_result or node.node_id != self._candidate_node:
            self._candidate_result = result
            self._candidate_node = node.node_id
            self._legal_candidates = legal_candidates(node.position, result) if result is not None else ()
        return result, self._legal_candidates

    def draw_compact_candidates(self, surface: pygame.Surface, skin: Skin, area: pygame.Rect) -> None:
        """Keep candidate selection and PV stepping beside the compact board."""
        self._view_area.update(0, 0, 0, 0)
        self._skin = skin
        t = skin.language
        help_label = t("ヘルプ", "Help")
        help_width = skin.font(13, False).size(help_label)[0] + 2 * CONTROL_PADDING
        area, help_control = split_layout(area, area.width - help_width - 8, gap=8)
        skin.button(surface, "research-compact-help", help_label, help_control,
                    lambda: self._set_help_topic("research"), text_size=13,
                    tooltip=t("評価値や読み筋の見方", "How to read evaluations and variations"))
        _, candidates = self._candidate_data()
        pending = self.analysis.current_pending
        if not candidates:
            label = t("解析停止", "Stop analysis") if pending else t("この局面を解析", "Analyze position")
            width = skin.font(16, False).size(label)[0] + 2 * CONTROL_PADDING + 12
            control, status = split_layout(area, width, gap=8)
            skin.button(surface, "research-compact-search", label, control, self._toggle_current, text_size=16,
                        tooltip=self._search_tip(skin, pending))
            reply = self.analysis.current_reply
            if reply is not None:
                skin.text(surface, _reply_label(skin, reply.status, reply.error, reply.result), status.midleft,
                          size=15, color=palette.TEXT_MUTED, width=status.width, align="midleft")
            return

        rank = next((i for i, item in enumerate(candidates) if item.move == self._active_candidate), 0)
        selected = candidates[rank]
        shown = list(enumerate(candidates[:3], 1))
        if rank >= len(shown):
            shown[-1] = rank + 1, selected
        line = selected.pv or (selected.move,)
        step = self.document.preview_progress[0] if selected.move == self._active_candidate else 0
        count = len(line)
        heading = t("候補手", "Candidates")
        label, buttons = split_layout(area, skin.font(16, True).size(heading)[0] + 4, gap=6)
        skin.text(surface, heading, label.midleft, size=16, bold=True, align="midleft", width=label.width)
        choices = [
            (f"compact-{item.move}", f"{rank}  {square_name(item.move)}",
             lambda item=item: self._run(lambda: self._select_compact_candidate(item)))
            for rank, item in shown
        ]
        choices.extend((
            ("compact-back", "‹ PV", lambda: self._compact_pv_step(line, step, False), step > 0),
            ("compact-next", "PV ›", lambda: self._run(lambda: self._compact_pv_step(line, step, True)), step < count),
        ))
        if pending:
            choices.append(("compact-search", t("停止", "Stop"), self._toggle_current))
        self._button_row(surface, skin, buttons, choices, selected=f"compact-{self._active_candidate}", text_size=16)

        # When the PV reaches an endpoint, leave keyboard focus on the return direction.
        if skin.focus == "research-compact-next" and count and step == count:
            skin.focus = "research-compact-back"
        elif skin.focus == "research-compact-back" and step == 0:
            skin.focus = "research-compact-next"
        elif skin.focus == "research-compact-search" and not pending:
            skin.focus = f"research-compact-{candidates[0].move}"

    def _compact_pv_step(self, line: tuple[Coordinate, ...], step: int, forward: bool) -> None:
        self._pv_due = None
        if not forward:
            self.document.retreat_preview()
        elif self._pv_line != line:
            self._load_pv(line)
            if step == 1:
                self.document.advance_preview()
        else:
            self.document.advance_preview()

    def _select_compact_candidate(self, candidate: Candidate) -> None:
        self._pv_due = None
        self._load_pv(candidate.pv or (candidate.move,))
        self.notice = ""

    def candidate_markers(self) -> tuple[tuple[Coordinate, int], ...]:
        if not self._rank_overlay or self.document.preview_position is not None:
            return ()
        _, candidates = self._candidate_data()
        return tuple((candidate.move, rank) for rank, candidate in enumerate(candidates[:3], start=1))

    def draw_candidate_overlay(self, surface: pygame.Surface, skin: Skin, geometry: BoardGeometry) -> None:
        # Keep the numbers away from the centered legal-move dot and cursor outline.
        if geometry.tile < 18:
            return
        markers = self.candidate_markers()
        if not markers:
            return
        prior = surface.get_clip()
        surface.set_clip(prior.clip(geometry.visible_rect))
        try:
            radius = min(12, geometry.tile // 3)
            for move, rank in markers:
                square = geometry.bounds(move)
                center = square.left + radius + 2, square.top + radius + 2
                pygame.draw.circle(surface, palette.BACKGROUND, center, radius)
                pygame.draw.circle(surface, palette.ACCENT, center, radius, width=1)
                # The badge size follows the board tile. Its text equivalent is in the table.
                label = skin.font(max(6, round(radius / skin.text_scale)), True).render(str(rank), True,
                                                                                       palette.LIGHT_STONE)
                surface.blit(label, label.get_rect(center=center))
        finally:
            surface.set_clip(prior)

    def _activate_profile(self) -> None:
        self._profile_open = True
        self._profile_details_open = False

    def _draw_profile_dialog(self, surface: pygame.Surface, skin: Skin) -> None:
        t = skin.language
        profile = self.document.analysis_profile
        node = self.document.selected_node
        alternate = resolve_profile(EngineId.EGAROUCID, profile.difficulty_id)
        scoring = self.document.analysis_config.scoring_id
        reason = capability_reason(node.position, alternate, scoring if scoring == "actual_discs" else None)
        bounds = pygame.Rect(0, 0, 746, 682)
        bounds.center = surface.get_rect().center
        dialog_panel(surface, skin, bounds, identifier="research-profile")
        area = bounds.inflate(-44, -36)
        footer_height = skin.control_height(16, min_height=37)
        area, footer = split_layout(area, area.height - footer_height - 10, gap=10, vertical=True)
        title = _take_row(area, skin.font(23, True).get_linesize(), gap=12)
        skin.text(surface, t("解析エンジンの設定", "Analysis settings"), title.topleft, size=23, bold=True,
                  width=title.width)
        choices = _take_row(area, 3 * skin.control_height(min_height=37) + 16, gap=10)
        draw_profile_choices(
            surface, skin, choices, profile, self._choose_engine, self._choose_difficulty,
            engine_enabled=lambda engine: engine is EngineId.EX or reason is None,
            key_prefix="research-picker-",
        )
        description = profile_description(skin, profile)
        body = _take_row(area, skin.paragraph_height(description, area.width, size=15), gap=4)
        skin.paragraph(surface, description, body, size=15)
        if reason is not None:
            message = _reply_label(skin, "unsupported", reason)
            note = _take_row(area, skin.paragraph_height(message, area.width, size=14), gap=4)
            skin.paragraph(surface, message, note, size=14, color=palette.NOTICE)
        if profile.difficulty_id is DifficultyId.MASTER:
            row = _take_row(area, skin.control_height(13, min_height=34))
            self._button_row(surface, skin, row, tuple(
                (f"budget-{budget}", t(f"{budget / 1000:g}秒", f"{budget / 1000:g}s"),
                 lambda value=budget: self._choose_budget(value))
                for budget in master_ms_options(profile.engine_id)
            ), selected=f"budget-{profile.budget_ms}")
        if alternate.book_enabled and profile.engine_id is EngineId.EGAROUCID:
            row = _take_row(area, skin.control_height(13, min_height=34))
            self._button_row(surface, skin, row, (
                ("book", t("定石帳を使う", "Use opening book"), self._toggle_book),
            ), selected="book" if profile.book_enabled else None)
        if supports_ex_experiment(profile):
            row = _take_row(area, skin.control_height(14, min_height=36))
            versions, edition = split_layout(row, 218, gap=10)
            skin.button(surface, "research-picker-ex-details", t("EXの版を選ぶ", "EX versions"),
                        versions, self._toggle_profile_details, text_size=14, selected=self._profile_details_open)
            skin.text(surface, ex_edition_label(skin, profile), edition.midleft, size=14,
                      align="midleft", width=edition.width)
            if self._profile_details_open:
                draw_ex_experiment(
                    surface, skin, _take_row(area, skin.control_height(15, min_height=38)), profile,
                    lambda enabled: self._set_profile(set_ex_experiment(profile, enabled)), key_prefix="research-picker-",
                    choose_native=lambda: self._set_profile(set_native_ex(profile)),
                )
        result, _ = self._candidate_data()
        asset = (result.asset_id if result is not None else None)
        if asset is None and result is not None and profile.engine_id is EngineId.EX:
            asset = "builtin"
        version = profile.engine_version
        identity = [t(f"エンジン {version}", f"Engine {version}")]
        if result is not None and result.source != "rules":
            revision = result.search_revision or t("不明", "unknown")
            search = t(f"探索版 {revision}", f"Search revision {revision}")
            if result.backend:
                backend = result.backend
                search += t(f" · バックエンド {backend}", f" · Backend {backend}")
            if result.search_policy:
                search += f" · {result.search_policy}"
            identity.append(search)
        identity.append(_asset_label(skin, asset))
        skin.paragraph(surface, "\n".join(identity), area, size=13)
        skin.button(surface, "research-profile-close", t("完了", "Done"),
                    (footer.right - 133, footer.y, 133, footer.height),
                    lambda: setattr(self, "_profile_open", False), primary=True)

    def _toggle_profile_details(self) -> None:
        self._profile_details_open = not self._profile_details_open

    @staticmethod
    def _search_tip(skin: Skin, pending: bool) -> str:
        if pending:
            return skin.language("解析を停止します。検証済みの途中結果が残る場合があります。",
                                 "Stop analysis. Verified results from earlier search steps may stay visible.")
        return skin.language("選んでいる局面で、候補手とその評価を調べます。",
                             "Find and evaluate candidate moves at the selected position.")

    def _draw_analysis(self, surface, skin, area):
        t = skin.language
        profile = self.document.analysis_profile
        config = self.document.analysis_config
        reply = self.analysis.current_reply
        result, candidates = self._candidate_data()
        source_id = self.document.source_match_id
        has_source = (source_id is not None and self._can_return_to_source is not None
                      and self._on_return_to_source is not None and self._can_return_to_source(source_id))
        body, shortcuts = split_layout(area, area.height - 32, vertical=True, gap=4)
        first = _take_row(body, 30)
        switch = (profile.engine_id is EngineId.EGAROUCID and reply is not None
                  and reply.status not in ("complete", "partial", "cancelled", "preempted")
                  and (reply.result is None or reply.result.score is None))
        engine = {
            EX_EXPERIMENTAL_VERSION: "EX v5",
            EX_NATIVE_VERSION: "EX v6",
        }.get(profile.engine_version, ENGINE_LABELS[profile.engine_id])
        self._button_row(surface, skin, first, (
            ("engine", t("EXに変更", "Use EX") if switch else engine,
             self.switch_analysis_to_ex if switch else self._activate_profile),
            ("difficulty", _difficulty(skin, profile.difficulty_id), self._activate_profile),
            ("current", t("局面停止", "Stop now") if self.analysis.current_pending else t("局面解析", "Analyze"),
             self._toggle_current),
            ("full", t("全局停止", "Stop all") if self.analysis.full_pending else t("全局解析", "Full"),
             self._toggle_full),
        ), primary="current", tooltips={
            "current": self._search_tip(skin, self.analysis.current_pending),
            "full": self._search_tip(skin, True) if self.analysis.full_pending else
            t("本譜に沿って局面を順に解析します。", "Analyze positions along the main line."),
        })
        self._button_row(surface, skin, _take_row(body, 28, gap=2), (
            ("visibility", t("評価", "Values"), self._toggle_evaluation),
            ("candidates", t("全候補", "All moves"), self._toggle_candidates, config.visible),
            ("overlay", t("盤上順位", "Board ranks"),
             lambda: setattr(self, "_rank_overlay", not self._rank_overlay), config.visible),
            ("help", t("ヘルプ", "Help"), lambda: self._set_help_topic("research")),
        ), selected={key for key, enabled in (
            ("visibility", config.visible), ("candidates", self._full_candidates), ("overlay", self._rank_overlay),
        ) if enabled})

        if not config.visible:
            status = t("評価は非表示です", "Evaluation hidden")
        elif self.analysis.stopping:
            status = t("解析を停止中", "Stopping analysis")
        elif self.analysis.current_preparing:
            status = t("エンジンを準備中", "Preparing engine")
        elif self.analysis.current_pending:
            status = t("現局面を解析中", "Analyzing position")
        elif reply is not None:
            status = _reply_label(skin, reply.status, reply.error, reply.result)
        else:
            status = _reply_label(skin, result.status, None, result) if result else _term(skin, "uncomputed")
        if result is not None and result.source == "fallback":
            status += f" · {_term(skin, 'fallback')}"
        finished, total = self.analysis.progress
        if total:
            status = f"{finished}/{total} · {status}"
            if issues := self.analysis.issues:
                issue = issues[-1]
                status += f" · {len(issues)} · {_reply_label(skin, issue.status, issue.error, issue.result)}"
        status_row = _take_row(body, skin.font(13, False).get_linesize() + 4, gap=1)
        budget = f"{profile.budget_ms / 1000:g}"
        budget_label = t(f"上限 {budget}秒", f"Limit {budget}s")
        budget_width = skin.font(13, False).size(budget_label)[0]
        skin.text(surface, status, status_row.midleft, size=13, align="midleft",
                  width=status_row.width - budget_width - 10,
                  color=palette.NOTICE if reply is not None and reply.error else palette.TEXT_MUTED)
        if profile.difficulty_id is DifficultyId.MASTER:
            skin.button(surface, "research-master-budget", budget_label,
                        (status_row.right - budget_width - 10, status_row.top, budget_width + 10, status_row.height),
                        self._activate_profile, text_size=12)
        else:
            skin.text(surface, budget_label, status_row.midright, size=13, align="midright", color=palette.TEXT_MUTED)

        node = self.document.selected_node
        if result is not None and result.score is not None:
            self._draw_result_summary(surface, skin, body, result)
        if candidates:
            self._draw_candidate_table(surface, skin, body, result, candidates)
        elif body.height >= 70:
            self._draw_openings(surface, skin, body, 2)
        preview = self.document.preview_position is not None
        actions = (
            ("branch", t("分岐を保存", "Branch"), self.create_branch, preview),
            ("clear-preview", t("解除", "Clear"), self.clear_preview, bool(self.document.preview_progress[1])),
            ("mainline", t("本譜へ", "Main line"), self._return_to_mainline),
            ("edit", t("盤面編集", "Edit"), lambda: self._derive(for_match=False), self._on_edit is not None),
            ("play", t("試遊", "Play"), lambda: self._derive(for_match=True),
             self._on_play is not None and (node.result is None if not preview else self.document.displayed_node.result is None)),
        )
        if has_source:
            actions += (("return-source", t("元の対局", "Source"), lambda: self._return_to_source(source_id)),)
        self._button_row(surface, skin, shortcuts, actions, primary="branch", text_size=12, tooltips={
            "branch": t("候補手や読み筋を盤面で試してから、その手順を分岐として保存します。",
                        "Preview a move or variation on the board, then save that line as a branch."),
        })

    def _draw_result_summary(self, surface, skin, area, result):
        t = skin.language
        node = self.document.selected_node
        score = score_for(result.score, result.perspective, self._view)
        color = color_label(skin, self._view)
        score_text = evaluation_label(skin, result, score)
        if result.value_kind == "terminal_line_disc_difference":
            score_text = f"{score:+d} {_term(skin, result.value_kind)}"
        label = f"{t(f'{color}視点', f'{color} view')} · {score_text}"
        if result.source == "rules":
            terminal = node.result
            if terminal and terminal.winner is not None:
                winner = color_label(skin, terminal.winner)
                outcome = t(f"{winner}の勝ち", f"{winner} wins")
            else:
                outcome = t("引き分け", "Draw")
            label = f"{outcome} · {label}"
        row = _take_row(area, skin.font(15, True).get_linesize(), gap=2)
        skin.text(surface, label, row.topleft, size=15, bold=True, width=row.width)
        detail = _search_detail(skin, result)
        if result.passed is not None:
            color = color_label(skin, result.passed)
            detail += t(f" · {color}はパス", f" · {color} passed")
        row = _take_row(area, skin.font(12, False).get_linesize(), gap=3)
        skin.text(surface, detail, row.topleft, size=12, color=palette.TEXT_MUTED, width=row.width)
        if result.source == "rules":
            counts = count_discs(node.position)
            actual = score_for(counts.black - counts.white, Cell.BLACK, self._view)
            row = _take_row(area, skin.font(14, False).get_linesize(), gap=2)
            skin.text(surface, t(f"実石数 黒 {counts.black} / 白 {counts.white} · 実石差 {actual:+d}",
                                 f"Actual discs B {counts.black} / W {counts.white} · margin {actual:+d}"),
                      row.topleft, size=14, width=row.width, color=palette.TEXT_MUTED)

    def _draw_candidate_table(self, surface, skin, area, result, candidates):
        t = skin.language
        page_size = 3
        page_count = max(1, (len(candidates) + page_size - 1) // page_size)
        page = self._candidate_page % page_count if self._full_candidates else 0
        first = page * page_size
        shown = candidates[first:first + page_size]
        pending_count = result.legal_count
        partial = not getattr(result, "all_candidates", True) or pending_count is not None and len(candidates) < pending_count
        selected = next((item for item in shown if item.move == self._active_candidate), shown[0])
        selected_value = candidate_evaluation(result, selected)
        best = candidate_evaluation(result, candidates[0])
        node = self.document.selected_node
        mover = opponent(node.position.side_to_move) if result.passed is not None else node.position.side_to_move

        def columns(rect):
            starts = (0, 7, 22, 48, 59, 80, 100)
            return tuple(pygame.Rect(rect.x + rect.width * left // 100, rect.y,
                                     rect.width * right // 100 - rect.width * left // 100 - 1, rect.height)
                         for left, right in zip(starts, starts[1:]))

        head = _take_row(area, skin.font(12, True).get_linesize() + 2, gap=1)
        headings = ("#", t("座標", "Move"), t("評価", "Score"), t("差", "Gap"), t("状態", "Proof"), t("読み筋", "PV"))
        for label, rect in zip(headings, columns(head.inflate(-12, 0))):
            skin.text(surface, label, rect.midleft, size=12, bold=True, align="midleft", width=rect.width,
                      color=palette.TEXT_MUTED)
        for rank, candidate in enumerate(shown, first + 1):
            value = candidate_evaluation(result, candidate)
            score = score_for(value.score, value.perspective, self._view)
            bound = value.bound
            if value.perspective is not self._view:
                bound = {"upper": "lower", "lower": "upper"}.get(bound, bound)
            prefix = {"upper": "≤", "lower": "≥"}.get(bound, "")
            value_text = outcome_label(skin, score) if value.unit == "wdl" else f"{prefix}{score:+d} {_term(skin, value.unit)}"
            gap = _candidate_gap(best, value, mover, node.position.victory)
            gap_text = "–" if gap is None else str(gap)
            proof = _term(skin, value.completeness)
            pv = " ".join(map(square_name, candidate.pv))
            tooltip = t("手をプレビュー", "Preview move") + f" · {square_name(candidate.move)} · {value_text} · {proof}"
            row = _take_row(area, 26, gap=1)
            skin.button(surface, f"research-candidate-{candidate.move}", "", row,
                        lambda move=candidate.move: self.preview_move(move), selected=candidate == selected, tooltip=tooltip)
            for label, rect in zip((str(rank), square_name(candidate.move), value_text, gap_text, proof, pv or "–"),
                                   columns(row.inflate(-12, 0))):
                skin.text(surface, label, rect.midleft, size=12, align="midleft", width=rect.width)
        if selected.pv or self._full_candidates and page_count > 1 or partial:
            controls = []
            if selected.pv:
                step, count = self.document.preview_progress if self._pv_line == selected.pv else (0, 0)
                controls.extend((
                    ("pv-prev", t("戻る", "Back"), lambda: self._step_pv(selected.pv, False), step > 0),
                    ("pv", (t("停止", "Stop") if self._pv_due is not None and self._pv_line == selected.pv
                            else t("PV再生", "Play PV")), lambda: self._run(lambda: self._toggle_pv(selected.pv))),
                    ("pv-next", t("進む", "Next"), lambda: self._run(lambda: self._step_pv(selected.pv, True)),
                     not count or step < count),
                ))
            if self._full_candidates and page_count > 1:
                controls += [("candidate-prev", "«", lambda: setattr(self, "_candidate_page", page - 1)),
                             ("candidate-page", f"{page + 1}/{page_count} »",
                              lambda: setattr(self, "_candidate_page", page + 1))]
            control_area = _take_row(area, 25, gap=2)
            if partial:
                control_area, badge = split_layout(control_area, control_area.width * 2 // 3, gap=4)
                label = t("一部の候補", "Partial candidates")
                if pending_count is not None:
                    label = f"{len(candidates)}/{pending_count} · " + label
                skin.text(surface, label, badge.midright, align="midright", size=12, width=badge.width,
                          color=palette.NOTICE)
            self._button_row(surface, skin, control_area, controls, text_size=12, tooltips={
                "pv": t("読み筋（PV）を盤面で再生・停止します。", "Play or pause the principal variation (PV)."),
            })

        detail = f"{square_name(selected.move)} · {_term(skin, selected_value.source)} · {_term(skin, selected_value.scoring_id)}"
        if selected.pv:
            sources = selected_value.pv_sources or (selected_value.source,)
            caption = t("PV抜粋", "PV excerpt") if selected_value.pv_complete is False else "PV"
            source = "/".join(_term(skin, key) for key in dict.fromkeys(sources))
            step, total = self.document.preview_progress if self._pv_line == selected.pv else (0, 0)
            if total:
                pv = (f"{caption} {step}/{total}" if step == 0
                      else f"{caption} {step}/{total} · {square_name(selected.pv[step - 1])}")
                if self.document.preview_node is not None and self.document.preview_node.passed is not None:
                    color = color_label(skin, self.document.preview_node.passed)
                    pv += t(f" · {color}パス", f" · {color} pass")
            else:
                pv = f"{caption} ({source})  " + " ".join(map(square_name, selected.pv))
            row = _take_row(area, skin.font(12, False).get_linesize(), gap=1)
            skin.text(surface, pv, row.topleft, size=12, width=row.width, color=palette.TEXT_MUTED)
        lines = (detail, _search_detail(skin, selected_value))
        asset = selected_value.asset_id or result.asset_id
        profile = self.document.analysis_profile
        if result.source not in ("none", "fallback", "rules"):
            lines += (_asset_label(skin, asset or ("builtin" if profile.engine_id is EngineId.EX else None)),)
        for label in lines:
            row = _take_row(area, skin.font(12, False).get_linesize(), gap=1)
            if row.height >= skin.font(12, False).get_height():
                skin.text(surface, label, row.topleft, size=12, width=row.width, color=palette.TEXT_MUTED)

    def _draw_branch_actions(self, surface, skin, area, offset):
        t = skin.language
        preview = self.document.preview_position is not None
        self._buttons(surface, skin, area, offset, (
            ("branch", t("分岐を作る", "Save branch"), self.create_branch, preview),
            ("clear-preview", t("PVを解除", "Clear PV"), self.clear_preview, preview),
            ("mainline", t("本譜へ戻る", "Main line"), self._return_to_mainline),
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

    def _change_timeline_page(self, offset: int) -> None:
        span = self._timeline_span()
        final = max(0, (len(self.document.mainline) - 1) // span)
        self._timeline_index = min(final, max(0, self._timeline_index + offset))

    def _timeline_span(self) -> int:
        return 6 if self._timeline_view == "moves" else 24 if self._graph_windowed else max(1, len(self.document.mainline))

    def _toggle_timeline_view(self) -> None:
        self._timeline_view = "moves" if self._timeline_view == "graph" else "graph"
        self._center_timeline()

    def _toggle_graph_window(self) -> None:
        self._graph_windowed = not self._graph_windowed
        self._center_timeline()

    def _center_timeline(self) -> None:
        index, _ = self.document.history_bounds
        self._timeline_index = index // self._timeline_span()

    def _select_timeline_node(self, node_id: int) -> None:
        self.document.select_history_node(node_id)
        self.update()

    def _draw_timeline(self, surface, skin, area):
        t = skin.language
        line = self.document.history_line
        revision = self.analysis.evaluation_revision, self._view, self.document.history_line_ids
        if self._chart_revision != revision:
            evaluations = self.analysis.evaluations
            self._series = evaluation_series(self.document, evaluations, view=self._view, line=line)
            self._series_profiles = {entry.profile.fingerprint: entry.profile for entry in evaluations}
            self._improvements = improvements(self.document, evaluations, line=line)
            self._chart_revision = revision
        visible = self.document.analysis_config.visible
        graph_open = self._timeline_view == "graph"
        graph_group = ()
        if graph_open and self._series and visible:
            head = self._series[self._series_page % len(self._series)]
            second = next((entry for entry in self._series if entry != head and entry.key[2:] == head.key[2:]), None)
            graph_group = (head, second) if second is not None else (head,)
        numbers = move_numbers(line)
        span = self._timeline_span()
        page_count = (len(line) + span - 1) // span
        page = min(self._timeline_index, page_count - 1)
        start = page * span
        end = min(start + span, len(line))

        top = _take_row(area, 29)
        self._button_row(surface, skin, top, (
            ("timeline-mode", t("棋譜一覧", "Moves") if graph_open else t("グラフ", "Chart"),
             self._toggle_timeline_view),
            ("view", t("黒視点", "Black") if self._view is Cell.BLACK else t("白視点", "White"),
             self._flip_view, visible),
            ("series", t("別の系列", "Series"), lambda: setattr(self, "_series_page", self._series_page + 1),
             visible and graph_open and len(self._series) > 1),
            ("graph-zoom", t("全体表示", "Fit") if self._graph_windowed else t("区間拡大", "Zoom"),
             self._toggle_graph_window, graph_open and len(line) > 24),
        ))

        plot, footer = split_layout(area, area.height - 95, vertical=True, gap=4)
        if graph_open:
            for index, item in enumerate(graph_group):
                fingerprint, _, _, asset_id, _, scoring, source, *_ = item.key
                profile = self._series_profiles[fingerprint]
                color = palette.ACCENT if index == 0 else "#e4ad68"
                label = (f"{ENGINE_LABELS[profile.engine_id]} {_difficulty(skin, profile.difficulty_id)} · "
                         f"{_term(skin, scoring)} · {_term(skin, source)} · {_term(skin, item.unit)}")
                row = _take_row(plot, skin.font(12, False).get_linesize(), gap=1)
                skin.text(surface, label, row.topleft, size=12, width=row.width, color=color)
                row = _take_row(plot, skin.font(11, False).get_linesize(), gap=2)
                terms = [profile.engine_version]
                if source != "rules":
                    terms.append(item.search_revision or t("探索版不明", "Unknown search revision"))
                if item.search_policy:
                    terms.append(item.search_policy)
                if item.backend is not None:
                    terms.append(item.backend)
                if item.selective:
                    terms.append(t("選択探索", "Selective"))
                terms += [f"{profile.budget_ms} ms", _asset_label(skin, asset_id)]
                legend = " · ".join(terms)
                skin.text(surface, legend, row.topleft, size=11, width=row.width, color=color)
            draw_graph(
                surface, skin, plot, graph_group, line, self.document.selected_node.node_id,
                self._select_timeline_node, start=start, end=end, visible=visible,
            )
        else:
            rows = distribute(plot, span, gap=4, vertical=True)
            for index, rect in zip(range(start, end), rows):
                node = line[index]
                text = self._move_label(skin, node, numbers[index])
                skin.button(surface, f"research-move-{node.node_id}", text, rect,
                            lambda identity=node.node_id: self._select_timeline_node(identity), text_size=13,
                            selected=node.node_id == self.document.selected_node.node_id)

        paging = _take_row(footer, 26)
        current_index, _ = self.document.history_bounds
        place = self._move_label(skin, line[current_index], numbers[current_index])
        page_label = f"{place}   ·   {numbers[start]}–{numbers[end - 1]}"
        controls, next_button = split_layout(paging, paging.width - 37, gap=3)
        prev_button, middle = split_layout(controls, 34, gap=3)
        skin.button(surface, "research-timeline-prev", "‹", prev_button, lambda: self._change_timeline_page(-1),
                    enabled=page > 0, text_size=12)
        skin.button(surface, "research-timeline-next", "›", next_button, lambda: self._change_timeline_page(1),
                    enabled=page + 1 < page_count, text_size=12)
        skin.text(surface, page_label, middle.center, size=12, align="center", width=middle.width)

        improvement = _take_row(footer, 27)
        if self._improvements and visible:
            suggestion = self._improvements[self._improvement_page % len(self._improvements)]
            by_id = {item.node_id: number for item, number in zip(line, numbers)}
            after = by_id[suggestion.node_id] + 1
            label = (f"{after} · {square_name(suggestion.played)} → {square_name(suggestion.better)} "
                     f"({suggestion.difference} {_term(skin, suggestion.unit)})")
            detail, button = split_layout(improvement, improvement.width * 3 // 4, gap=4)
            skin.button(surface, "research-improvement", label, detail,
                        lambda: self._select_timeline_node(suggestion.node_id), text_size=13,
                        tooltip=f"{t('改善候補', 'Improvement')} · {label} · {_term(skin, suggestion.scoring_id)}")
            skin.button(surface, "research-next-improvement", t("次の候補", "Next"),
                        button, lambda: setattr(self, "_improvement_page", self._improvement_page + 1),
                        enabled=len(self._improvements) > 1, text_size=13)
        self._draw_annotation(surface, skin, _take_row(footer, 28, gap=0))

    @staticmethod
    def _move_label(skin, node, number):
        t = skin.language
        if node.move is not None:
            return f"{number}. {square_name(node.move)}"
        if node.passed is not None:
            return f"{number}. " + t(f"{color_label(skin, node.passed)}パス", f"{color_label(skin, node.passed)} pass")
        if node.result is not None:
            return t("終局", "Finished")
        return t("開始局面", "Start")

    def _draw_annotation(self, surface, skin, area):
        node = self.document.selected_node
        label = node.annotation.splitlines()[0] if node.annotation else skin.language("注釈を入力", "Add annotation")
        self._text_button(surface, skin, "research-annotation", label, area,
                          node.annotation, lambda text: self.document.set_annotation(text, node_id=node.node_id),
                          multiline=True)

    def _draw_branches(self, surface, skin, area):
        t = skin.language
        actions = _take_row(area, 63, gap=4)
        self._draw_branch_actions(surface, skin, actions, 0)
        self._draw_annotation(surface, skin, _take_row(area, 30))
        opening = _take_row(area, 54)
        self._draw_openings(surface, skin, opening, 0)
        can_retire = self.document.can_retire_branch(self.document.selected_node.node_id)
        roots = self.document.retired_branch_roots
        if roots or can_retire:
            actions = _take_row(area, skin.control_height(13, min_height=30))
            remove, browse = split_layout(actions, actions.width // 2) if roots and can_retire else (actions, actions)
        if roots:
            skin.button(surface, "research-deleted-branches", t("削除済み分岐", "Deleted branches"), browse,
                        lambda: self._inspect_deleted_branch(roots[0]), text_size=13)
        if can_retire:
            skin.button(surface, "research-delete-branch", t("分岐を削除", "Delete branch"), remove,
                        lambda: self._run(self._prepare_branch_retirement), text_size=13, danger=True)
        mainline = self.document.mainline
        mainline_numbers = {node.node_id: number for node, number in zip(mainline, move_numbers(mainline))}
        ancestry = {}
        for node in self.document.visible_branches:
            ancestry.setdefault(node.parent_id, []).append(node)
        branches = []
        queue = [(child, 0) for parent in reversed(mainline)
                 for child in reversed(ancestry.get(parent.node_id, ()))]
        while queue:
            node, depth = queue.pop()
            branches.append((node, depth))
            queue.extend((child, depth + 1) for child in reversed(ancestry.get(node.node_id, ())))
        if not branches:
            skin.paragraph(surface,
                           t("候補手をプレビューしてから分岐を保存できます。",
                             "Preview a move or PV and save it here as a branch."),
                           area, size=14)
            return
        header = _take_row(area, 25)
        size = max(1, min(5, area.height // 29))
        pages = (len(branches) + size - 1) // size
        if self._reveal_branch is not None:
            self._branch_page = next((i // size for i, (node, _) in enumerate(branches)
                                      if node.node_id == self._reveal_branch), 0)
            self._reveal_branch = None
        page = min(self._branch_page, pages - 1)
        self._branch_page = page
        previous, controls = split_layout(header, 34, gap=4)
        count, following = split_layout(controls, controls.width - 38, gap=4)
        skin.button(surface, "research-branch-prev", "‹", previous, lambda: setattr(self, "_branch_page", page - 1),
                    enabled=page > 0, text_size=12)
        skin.button(surface, "research-branch-page", "›", following, lambda: setattr(self, "_branch_page", page + 1),
                    enabled=page + 1 < pages, text_size=12)
        skin.text(surface, t(f"分岐 {page + 1}/{pages}", f"Branches {page + 1}/{pages}"),
                  count.center, size=13, width=count.width, align="center", color=palette.TEXT_MUTED)
        for node, depth in branches[page * size:(page + 1) * size]:
            row = _take_row(area, 27, gap=2)
            row.left += min(depth, 5) * 14
            row.width -= min(depth, 5) * 14
            parent = self.document.node_by_id(node.parent_id)
            parent_number = mainline_numbers.get(parent.node_id)
            parent_text = (t(f"本譜 {parent_number}", f"Main line {parent_number}")
                           if parent_number is not None else f"#{parent.node_id}")
            label = f"#{node.node_id} {square_name(node.move)}   ←   {parent_text}"
            if node.annotation:
                label += f"  ·  {node.annotation.splitlines()[0]}"
            skin.button(surface, f"research-branch-{node.node_id}", label, row,
                        lambda identity=node.node_id: self.select_node(identity), text_size=13,
                        selected=node.node_id == self.document.selected_node.node_id)

    def _draw_restoration(self, surface: pygame.Surface, skin: Skin) -> None:
        selected, subtree = self._restoration
        roots = self.document.retired_branch_roots
        t = skin.language
        bounds = pygame.Rect(0, 0, min(surface.get_width() - 32, 760), min(surface.get_height() - 32, 530))
        bounds.center = surface.get_rect().center
        dialog_panel(surface, skin, bounds, identifier="deleted-study-branches")
        area = bounds.inflate(-40, -32)
        heading = _take_row(area, skin.font(22, True).get_linesize() + 6)
        skin.text(surface, t("削除済み分岐", "Deleted branches"), heading.topleft, size=22, bold=True)
        height = skin.control_height(15)
        navigation = _take_row(area, height)
        body, actions = split_layout(area, area.height - height - 8, vertical=True)
        rows = max(1, min(5, (body.height - 2 * skin.font(15, False).get_linesize() - 20) // (height + 4)))
        page = roots.index(selected) // rows
        start = page * rows
        back, count, forward = distribute(navigation, 3)
        skin.button(surface, "research-trash-prev", t("前へ", "Previous"), back,
                    lambda: self._inspect_deleted_branch(roots[start - rows]), enabled=page > 0, text_size=15)
        skin.text(surface, f"{page + 1}/{(len(roots) + rows - 1) // rows}", count.center, size=15, align="center")
        skin.button(surface, "research-trash-next", t("次へ", "Next"), forward,
                    lambda: self._inspect_deleted_branch(roots[start + rows]), enabled=start + rows < len(roots),
                    text_size=15)
        for node_id in roots[start:start + rows]:
            node = self.document.node_by_id(node_id)
            label = f"#{node_id} {square_name(node.move)}   ←   #{node.parent_id}"
            if node.annotation:
                label += f"  ·  {node.annotation.splitlines()[0]}"
            skin.button(surface, f"research-trash-{node_id}", label, _take_row(body, height),
                        lambda node_id=node_id: self._inspect_deleted_branch(node_id),
                        selected=selected == node_id, text_size=15)
        n = len(subtree) - 1
        scope = t(f"分岐 #{selected} の子孫は {n} 局面です。子孫は親の復元後に個別に選べます。",
                  f"Branch #{selected} has {n} deleted descendants. Restore the parent to choose children individually.")
        skin.paragraph(surface, scope, body, size=15)
        close, single, tree = distribute(actions, 3)
        skin.button(surface, "research-trash-close", t("閉じる", "Close"), close,
                    lambda: setattr(self, "_restoration", None), text_size=15)
        skin.button(surface, "research-restore-one", t("この分岐を復元", "Restore this node"), single,
                    lambda: self._run(lambda: self._restore_branch(False)), text_size=15)
        skin.button(surface, "research-restore-tree", t("子孫も復元", "Restore subtree"), tree,
                    lambda: self._run(lambda: self._restore_branch(True)), enabled=bool(n), text_size=15)

    def _draw_branch_retirement_dialog(self, surface: pygame.Surface, skin: Skin) -> None:
        pending = self._pending_retirement
        assert pending is not None
        node_id, nodes = pending
        node = self.document.node_by_id(node_id)
        assert node.move is not None
        t = skin.language
        bounds = pygame.Rect(0, 0, min(surface.get_width() - 32, 665), 278)
        bounds.center = surface.get_rect().center
        dialog_panel(surface, skin, bounds, identifier="retire-study-branch")
        area = bounds.inflate(-48, -38)
        title = _take_row(area, skin.font(22, True).get_linesize(), gap=8)
        skin.text(surface, t("分岐を削除", "Delete this branch"), title.topleft, size=22, bold=True, width=title.width)
        count = len(nodes) - 1
        move = square_name(node.move)
        positions = "position" if count == 1 else "positions"
        target = t(f"#{node_id} {move} と子孫 {count} 局面を分岐一覧から削除します。",
                   f"Remove #{node_id} {move} and {count} descendant {positions} from the tree.")
        preservation = t("保存済み参照は有効です。研究を保存すると削除が反映されます。",
                         "Saved references remain valid. Save the study to keep the deletion.")
        controls_height = skin.control_height(15)
        body, controls = split_layout(area, area.height - controls_height - 8, vertical=True, gap=8)
        skin.paragraph(surface, f"{target}\n\n{preservation}", body, size=15)
        cancel, delete = distribute(controls, 2)
        skin.button(surface, "research-cancel-delete", t("取消", "Cancel"), cancel,
                    lambda: setattr(self, "_pending_retirement", None), text_size=15)
        skin.button(surface, "research-confirm-delete", t("分岐を削除", "Delete branch"), delete,
                    lambda: self._run(self._confirm_branch_retirement), text_size=15, danger=True)

    def _flip_view(self) -> None:
        self._view = Cell.WHITE if self._view is Cell.BLACK else Cell.BLACK

    def _draw_files(self, surface, skin, area):
        t = skin.language
        can_open = self._on_open is not None
        self._button_row(surface, skin, _take_row(area, 30), (
            ("save", t("研究を保存", "Save study"), lambda: self._run(self.save)),
            ("load", t("研究を読む", "Load study"), lambda: self._run(lambda: self._prepare_import("study")), can_open),
            ("clear-cache", t("解析を消去", "Clear values"), lambda: self._run(self._clear_analysis)),
        ), primary="save")
        import_title = _take_row(area, skin.font(13, True).get_height(), gap=1)
        skin.text(surface, t("読み込む形式", "Import format"), import_title.topleft, size=13, bold=True)
        self._button_row(surface, skin, _take_row(area, 29), tuple(
            (f"import-{kind}", t(*labels),
             lambda key=kind: self._run(lambda: self._prepare_import(key)), can_open)
            for kind, labels in _IMPORT_LABELS.items()
        ))
        standard_board = is_standard_position(self.document.displayed_position)
        export_title = _take_row(area, skin.font(13, True).get_height(), gap=1)
        skin.text(surface, t("書き出す形式", "Export format"), export_title.topleft, size=13, bold=True)
        self._button_row(surface, skin, _take_row(area, 29), (
            ("png", "PNG", lambda: self._run(lambda: self._export("png", skin))),
            ("csv", "CSV", lambda: self._run(lambda: self._export("csv", skin))),
            ("export-position", t("標準局面", "Position"), lambda: self._run(lambda: self._export("position", skin)),
             standard_board),
            ("export-transcript", t("標準棋譜", "Transcript"), lambda: self._run(lambda: self._export("transcript", skin)),
             can_export_standard_transcript(self.document)),
        ))
        summary = t("標準棋譜・局面には分岐や注釈が含まれません。CSVは解析値を出力します。",
                    "Transcript and position files omit branches and notes. CSV exports analysis values.")
        skin.paragraph(surface, summary, _take_row(area, 48), size=14)
        imported = self._pending_import
        if imported is not None:
            self._button_row(surface, skin, _take_row(area, 29), (
                ("accept-import", t("この研究を開く", "Open this study"), lambda: self._run(self._commit_import), can_open),
                ("cancel-import", t("戻る", "Cancel"), lambda: setattr(self, "_pending_import", None)),
            ), primary="accept-import")
            position = imported.displayed_position
            topology = position.topology
            name = imported.name or t("無題", "Untitled")
            title = _take_row(area, skin.font(15, False).get_height(), gap=3)
            skin.text(surface, f"{name} · {topology.width}×{topology.height}",
                      title.topleft, width=title.width, size=15)
            preview = area.inflate(-72, 0)
            geometry = BoardGeometry.fit(position.topology, preview)
            _draw_static_board(surface, skin, geometry, position)
        else:
            directory = _take_row(area, 44)
            skin.paragraph(surface, str(self._save_dir), directory, size=14)
            files = " · ".join(_IMPORT_FILES.values())
            skin.paragraph(surface, t(f"読込ファイル  {files}", f"Import files  {files}"), area, size=14)


def _draw_static_board(surface, skin, geometry, position) -> None:
    draw_board(surface, skin, geometry, position, legal=frozenset(), last=None, focus=None, animation=None, now_ms=0)
