"""Research controls embeddable beside the shared Pygame board."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import pygame

from reversi_ex.ai.profiles import DifficultyId, EngineId, resolve_profile
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.analysis import StudyAnalysis
from reversi_ex.analysis.export import export_analysis_csv
from reversi_ex.analysis.series import evaluation_series, improvements, legal_candidates, score_for, score_unit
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
from .research_graph import draw_graph
from .research_library import ResearchLibraryView
from .table_view import DIFFICULTY_LABELS
from .widgets import Skin


_STUDY_FILE = "study.rexstudy.json"
_IMPORT_FILES = {
    "transcript": "transcript.txt", "position": "position.txt", "legacy": "board.txt", "egaroucid": "egaroucid.json",
}


@dataclass(slots=True)
class _TextEntry:
    field: str
    text: str
    apply: Callable[[str], None]
    composition: str = ""
    select_all: bool = False


class ResearchPanel:
    def __init__(
        self, document: StudyDocument, runtime: SearchRuntime, *, save_dir: Path,
        on_edit: Callable[[StudyOrigin], None] | None = None,
        on_play: Callable[[StudyOrigin], None] | None = None,
        on_open: Callable[[StudyDocument], None] | None = None,
        openings: OpeningTable | None = None,
        native_asset_id: str | None = None,
    ) -> None:
        self.document = document
        self.analysis = StudyAnalysis(document, runtime, native_asset_id=native_asset_id)
        self._save_dir = Path(save_dir)
        self._on_edit, self._on_play, self._on_open = on_edit, on_play, on_open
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
        self._improvements = ()
        self._pending_import: StudyDocument | None = None
        self._entry: _TextEntry | None = None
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

    def preview_move(self, coordinate: Coordinate) -> bool:
        self._pv_due = None
        try:
            self.document.preview_move(coordinate)
        except ValueError as exc:
            self.notice = str(exc)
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
        engine = EngineId.EGAROUCID if profile.engine_id is EngineId.EX else EngineId.EX
        self._set_profile(resolve_profile(engine, profile.difficulty_id))

    def _change_difficulty(self) -> None:
        profile = self.document.analysis_profile
        options = tuple(DifficultyId)
        difficulty = options[(options.index(profile.difficulty_id) + 1) % len(options)]
        self._set_profile(resolve_profile(profile.engine_id, difficulty))

    def _set_profile(self, profile) -> None:
        self.document.set_analysis_config(replace(self.document.analysis_config, profile=profile, scoring_id=None))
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
        self._auto_for = self._selection
        if self.analysis.current_pending:
            self.analysis.stop_current()
        else:
            self.analysis.start_current()

    def _toggle_full(self) -> None:
        if self.analysis.full_pending:
            self.analysis.stop_full()
        else:
            self.analysis.start_full()

    def _toggle_candidates(self) -> None:
        self._full_candidates = not self._full_candidates
        self._candidate_page = 0

    def _derive(self, *, for_match: bool) -> None:
        callback = self._on_play if for_match else self._on_edit
        if callback is not None:
            self._run(lambda: callback(self.document.origin(for_match=for_match)))

    def _run(self, action: Callable[[], None]) -> None:
        try:
            self.notice = ""
            action()
        except (OSError, ValueError) as exc:
            self.notice = str(exc)

    def save(self) -> None:
        if self._entry is not None and not self._end_text(save=True):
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

    def _start_annotation(self) -> None:
        node = self.document.selected_node
        self._start_text("annotation", node.annotation, lambda text: self.document.set_annotation(text, node_id=node.node_id))

    def _start_text(self, field: str, text: str, apply: Callable[[str], None]) -> None:
        if self._entry is not None:
            if self._entry.field == field or not self._end_text(save=True):
                return
        self._entry = _TextEntry(field, text, apply)
        pygame.key.start_text_input()

    def _end_text(self, *, save: bool) -> bool:
        if self._entry is None:
            return True
        if save:
            try:
                self._entry.apply(self._entry.text)
            except (OSError, ValueError) as exc:
                self.notice = str(exc)
                return False
            self.notice = ""
        self._entry = None
        pygame.key.stop_text_input()
        return True

    def _editing_value(self, field: str) -> str | None:
        entry = self._entry
        if entry is None or entry.field != field:
            return None
        return entry.text.replace("\n", " ") + entry.composition + (" ▏" if not entry.select_all else " ▌")

    def handle(self, event: pygame.event.Event) -> bool:
        """Consume text-editing input and research-level Escape actions."""
        if (entry := self._entry) is not None:
            if event.type == pygame.TEXTEDITING:
                entry.composition = event.text
            elif event.type == pygame.TEXTINPUT:
                entry.text = event.text if entry.select_all else entry.text + event.text
                entry.select_all = False
                entry.composition = ""
            elif event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    self._end_text(save=False)
                elif event.key == pygame.K_RETURN and not entry.composition:
                    self._end_text(save=True)
                elif event.key == pygame.K_BACKSPACE and not entry.composition:
                    entry.text = "" if entry.select_all else entry.text[:-1]
                    entry.select_all = False
                elif event.key == pygame.K_a and getattr(event, "mod", 0) & pygame.KMOD_CTRL:
                    entry.select_all = True
            else:
                return False
            return True
        if event.type != pygame.KEYDOWN or event.key != pygame.K_ESCAPE:
            return False
        if self._pending_import is not None:
            self._pending_import = None
        elif self._pv_due is not None:
            self._pv_due = None
        elif self.document.preview_position is not None:
            self.clear_preview()
        elif self.analysis.current_pending or self.analysis.full_pending:
            self.stop()
        else:
            return False
        return True

    def draw(self, surface: pygame.Surface, skin: Skin, bounds: pygame.Rect) -> None:
        bounds = pygame.Rect(bounds)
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
                edit=self._start_text, editing_value=self._editing_value,
                finish_edit=lambda: self._end_text(save=True),
            )
        if self.notice:
            skin.text(surface, self.notice, (bounds.x, bounds.bottom - 20), size=14, width=bounds.width)

    def _set_tab(self, tab: str) -> None:
        if self._entry is not None:
            self._end_text(save=False)
        self._tab = tab
        self.notice = ""
        if tab == "library":
            self._run(self._library_view.refresh)

    def _buttons(self, surface, skin, area, offset, choices, *, selected=None):
        width = (area.width - 5 * (len(choices) - 1)) // len(choices)
        for index, (key, label, action, *enabled) in enumerate(choices):
            skin.button(
                surface, f"research-{key}", label, (area.x + index * (width + 5), area.y + offset, width, 28),
                action, enabled=not enabled or enabled[0], selected=key == selected,
            )

    def _draw_analysis(self, surface, skin, area):
        t = skin.language
        profile = self.document.analysis_profile
        reply = self.analysis.current_reply
        cached = self.analysis.selected_evaluation()
        result = reply.result if reply is not None else cached.result if cached is not None else None
        finished, total = self.analysis.progress
        self._buttons(surface, skin, area, 33, (
            ("engine", profile.engine_id.value.upper(), self._change_engine),
            ("difficulty", DIFFICULTY_LABELS[profile.difficulty_id], self._change_difficulty),
            ("current", t("停止", "Stop") if self.analysis.current_pending else t("局面解析", "Analyze position"),
             self._toggle_current),
        ))
        self._buttons(surface, skin, area, 65, (
            ("full", t("全局停止", "Stop full analysis") if self.analysis.full_pending
             else t("全局解析", "Analyze main line"), self._toggle_full),
            ("candidates", t("上位3", "Top 3") if self._full_candidates else t("全候補", "All candidates"),
             self._toggle_candidates),
            ("book", t("探索で再評価", "Search without book") if profile.book_enabled else t("bookを参照", "Use book"),
             self._toggle_book, resolve_profile(profile.engine_id, profile.difficulty_id).book_enabled),
        ))
        if self.analysis.current_pending:
            status = t("現局面を解析中", "Analyzing position")
        elif reply is not None:
            status = reply.error or reply.status
        else:
            status = t("未計算", "Uncomputed") if result is None else result.status
        if total:
            issues = self.analysis.issues
            status += f"  |  {finished}/{total}"
            if issues:
                issue = issues[-1]
                status += f"  |  {len(issues)}: {issue.error or issue.status}"
        skin.text(surface, status, (area.x, area.y + 99), size=15, width=area.width)

        node = self.document.selected_node
        if result is not self._candidate_result or node.node_id != self._candidate_node:
            self._candidate_result = result
            self._candidate_node = node.node_id
            self._legal_candidates = legal_candidates(node.position, result) if result is not None else ()
        candidates = self._legal_candidates
        if result is not None and result.score is not None:
            counts = count_discs(node.position)
            score = score_for(result.score, result.perspective, self._view)
            label = f"{self._view.name} {score:+d} {score_unit(result)} · {result.value_kind}"
            if result.source == "rules":
                terminal = resolve_turn(node.position).result
                outcome = terminal.winner.name if terminal and terminal.winner is not None else t("引分", "Draw")
                label = t(f"{outcome}  黒 {counts.black} / 白 {counts.white} · {label}",
                          f"{outcome}  B {counts.black} / W {counts.white} · {label}")
            skin.text(surface, label, (area.x, area.y + 120), size=15, width=area.width)
            meta = f"{result.scoring_id} · {result.source} · depth {result.depth} · {result.bound} · {result.completeness}"
            selectivity = getattr(result, "mpc_percent", None)
            if selectivity is not None:
                meta += f" · MPC {selectivity}%"
            if result.passed is not None:
                meta = f"{result.passed.name.lower()} pass · {meta}"
            skin.text(surface, meta, (area.x, area.y + 141), size=14, width=area.width, color=palette.TEXT_MUTED)
        page_size = 3
        page_count = max(1, (len(candidates) + page_size - 1) // page_size)
        page = self._candidate_page % page_count if self._full_candidates else 0
        shown = candidates[page * page_size:(page + 1) * page_size]
        replay_options = ()
        if shown:
            self._buttons(surface, skin, area, 162, tuple(
                (f"candidate-{candidate.move}", f"{page * page_size + rank}. {square_name(candidate.move)} "
                 f"{score_for(candidate.score, result.perspective, self._view):+d}",
                 lambda move=candidate.move: self.preview_move(move))
                for rank, candidate in enumerate(shown, 1)
            ))
            selected = next((item for item in candidates if item.move == self._active_candidate), candidates[0])
            if selected.pv:
                sources = getattr(selected, "pv_sources", ()) or (result.source,)
                source = "/".join(dict.fromkeys(sources))
                line = " ".join(map(square_name, selected.pv))
                skin.text(surface, f"PV ({source})  {line}", (area.x, area.y + 194), size=14, width=area.width)
                if len(selected.pv) > 1:
                    label = t("PVを停止", "Stop PV") if self._pv_due is not None else t("PVを再生", "Play PV")
                    replay_options = (("pv", label, lambda: self._run(lambda: self._toggle_pv(selected.pv))),)
        if self._full_candidates and page_count > 1:
            replay_options += (
                ("candidate-page", t(f"次の候補 {page + 1}/{page_count}", f"Next candidates {page + 1}/{page_count}"),
                 lambda: setattr(self, "_candidate_page", page + 1)),
            )
        if replay_options:
            self._buttons(surface, skin, area, 215, replay_options)
        if self._full_candidates and not getattr(result, "all_candidates", True):
            skin.text(surface, t("全候補の探索は未完了", "Candidate coverage is partial"),
                      (area.right, area.y + 146), size=13, color=palette.TEXT_MUTED, width=area.width // 2, align="topright")
        self._draw_branch_actions(surface, skin, area, 249)
        self._draw_openings(surface, skin, area, 315)

    def _draw_branch_actions(self, surface, skin, area, offset):
        t = skin.language
        preview = self.document.preview_position is not None
        self._buttons(surface, skin, area, offset, (
            ("branch", t("分岐を作る", "Keep as branch"), self.create_branch, preview),
            ("clear-preview", t("プレビュー解除", "Clear preview"), self.clear_preview, preview),
            ("mainline", t("本譜へ戻る", "Return to main line"), self._return_to_mainline),
        ))
        self._buttons(surface, skin, area, offset + 32, (
            ("edit", t("表示局面を編集", "Edit shown board"), lambda: self._derive(for_match=False),
             self._on_edit is not None),
            ("play", t("表示局面から対局", "Play shown board"), lambda: self._derive(for_match=True),
             self._on_play is not None and self.document.origin().can_start_match),
        ))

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
            self._improvements = improvements(self.document, evaluations)
            self._chart_revision = revision
        group = ()
        if self._series:
            head = self._series[self._series_page % len(self._series)]
            second = next((entry for entry in self._series if entry != head and entry.key[-4:] == head.key[-4:]), None)
            group = (head, second) if second is not None else (head,)
        self._buttons(surface, skin, area, 33, (
            ("view", t("黒視点", "Black view") if self._view is Cell.BLACK else t("白視点", "White view"), self._flip_view),
            ("series", t("次の系列", "Next series"), lambda: setattr(self, "_series_page", self._series_page + 1),
             len(self._series) > 1),
        ))
        for index, item in enumerate(group):
            skin.text(surface, f"{item.label} ({item.unit})", (area.x, area.y + 65 + index * 18), size=13,
                      width=area.width, color=palette.ACCENT if index == 0 else "#e4ad68")
        node_id = self.document.selected_node.node_id
        draw_graph(
            surface, skin, pygame.Rect(area.x, area.y + 105, area.width, 116), group,
            len(self.document.mainline), node_id, self.select_node,
        )
        if self._improvements:
            suggestion = self._improvements[self._improvement_page % len(self._improvements)]
            label = (f"{suggestion.node_id} · {square_name(suggestion.played)} → {square_name(suggestion.better)} "
                     f"({suggestion.difference} {suggestion.unit}, {suggestion.scoring_id})")
            self._buttons(surface, skin, area, 228, (
                ("improvement", label, lambda: self.select_node(suggestion.node_id)),
                ("next-improvement", t("次の改善候補", "Next improvement"),
                 lambda: setattr(self, "_improvement_page", self._improvement_page + 1), len(self._improvements) > 1),
            ))
        self._draw_branch_actions(surface, skin, area, 261)
        note = self._editing_value("annotation")
        label = note if note is not None else self.document.selected_node.annotation or t("注釈を入力", "Add annotation")
        self._buttons(surface, skin, area, 326, (
            ("annotation", label, self._start_annotation if note is None else lambda: self._end_text(save=True)),
        ))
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
        ))
        self._buttons(surface, skin, area, 65, tuple(
            (f"import-{kind}", "Egaroucid" if kind == "egaroucid" else path,
             lambda key=kind: self._run(lambda: self._prepare_import(key)), can_open)
            for kind, path in _IMPORT_FILES.items()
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
            ))
            position = imported.displayed_position
            preview = pygame.Rect(area.x + 36, area.y + 237, area.width - 72, 110)
            geometry = BoardGeometry.fit(position.topology, preview)
            _draw_static_board(surface, skin, geometry, position)
        else:
            skin.text(surface, str(self._save_dir), (area.x, area.y + 172), size=14, width=area.width)
            skin.text(surface, t("Egaroucid対局JSONは egaroucid.json から読込", "Place Egaroucid game JSON in egaroucid.json."),
                      (area.x, area.y + 194), size=14, width=area.width, color=palette.TEXT_MUTED)


def _draw_static_board(surface, skin, geometry, position) -> None:
    draw_board(surface, skin, geometry, position, legal=frozenset(), last=None, focus=None, animation=None, now_ms=0)
