"""Browse saved matches, studies and boards without replaying every record."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import chain
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from typing import TYPE_CHECKING, Literal
from unicodedata import normalize

import pygame

from reversi_ex.domain import Coordinate, Mode, Position, Victory
from reversi_ex.storage.board_records import BoardLibrary
from reversi_ex.storage.match_records import (
    hidden_match_archives, load_match_summary, match_record_path, restore_match_archive, visible_match_archives,
)
from reversi_ex.storage.study_records import StudyLibrary, StudySummary

from . import palette
from .board_view import board_preview
from .editor import export_board_text
from .editor_fields import EditorField, position_text_input
from .widgets import Skin, Viewport, dialog_panel, distribute, panel, split_layout

if TYPE_CHECKING:
    from .game import GameUI


type Category = Literal["all", "match", "study", "board", "trash"]
_MODE_LABELS = {
    Mode.NORMAL: ("通常", "Normal"),
    Mode.CORNER_WALLS: ("四隅壁", "Corner walls"),
    Mode.LEAST: ("少数勝利", "Fewest discs"),
    Mode.RIVER64: ("リバー", "River"),
    Mode.SANDBOX: ("サンドボックス", "Sandbox"),
    Mode.DUNGEON: ("ダンジョン", "Dungeon"),
}
_RULE_LABELS = {Victory.MOST: ("多数勝利", "Most discs"), Victory.LEAST: ("少数勝利", "Fewest discs")}
_CATEGORY_LABELS: dict[Category, tuple[str, str]] = {
    "all": ("すべて", "All"), "match": ("棋譜", "Records"), "study": ("研究", "Studies"), "board": ("盤面", "Boards"),
    "trash": ("削除済み棋譜", "Deleted records"),
}
_IMMEDIATE_RECORDS = 48
_IMMEDIATE_BYTES = 128 * 1024


@dataclass(frozen=True, slots=True)
class LibraryEntry:
    kind: Category
    key: str
    name: str
    mode: Mode | None
    victory: Victory
    size: Coordinate
    saved_at_ns: int
    match_path: Path | None = None
    study: StudySummary | None = None
    size_bytes: int | None = None

    @property
    def identity(self) -> tuple[Category, str]:
        return self.kind, self.key

    @property
    def date(self) -> str:
        try:
            return datetime.fromtimestamp(self.saved_at_ns // 1_000_000_000).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return "—"

    def matches(self, terms: tuple[str, ...]) -> bool:
        if not terms:
            return True
        width, height = self.size
        text = normalize("NFKC", " ".join((
            self.name, self.date, self.key, *_CATEGORY_LABELS[self.kind], *_RULE_LABELS[self.victory],
            *_MODE_LABELS.get(self.mode, ()), f"{width}x{height}", f"{width}×{height}",
        ))).casefold()
        return all(term in text or (self.study is not None and self.study.matches((term,))) for term in terms)

    def label(self, skin: Skin) -> str:
        if self.kind == "match":
            return skin.language("保存した対局", "Saved match") if self.key == "current" else self.date
        return self.name or skin.language("無題", "Untitled")


type Catalog = tuple[tuple[LibraryEntry, ...], int]


class HomeLibrary:
    def __init__(self, root: Path, studies: StudyLibrary) -> None:
        self._root = root
        self._studies = studies
        self._boards = BoardLibrary(root / "boards")
        self._category: Category = "all"
        self._mode: Mode | None = None
        self._rule: Victory | None = None
        self._filters = False
        self._oldest_first = False
        self._query = EditorField("", 160)
        self._editing = False
        self._search_rect: pygame.Rect | None = None
        self._list_rect = pygame.Rect(0, 0, 0, 0)
        self._entries: tuple[LibraryEntry, ...] = ()
        self._matching: tuple[LibraryEntry, ...] = ()
        self._trash_bytes = 0
        self._unreadable = 0
        self._scan: Queue[Catalog | OSError | ValueError] | None = None
        self._scan_cancelled: Event | None = None
        self._page = 0
        self._page_count = 1
        self._selected: LibraryEntry | None = None
        self._position: Position | None = None
        self._delete_requested = False
        self._notice = ""
        self._refresh()

    def _refresh(self) -> None:
        self._cancel_scan()
        if not self._large_catalog():
            self._set_catalog(self._read_catalog())
            return
        replies = self._scan = Queue(maxsize=1)
        cancelled = self._scan_cancelled = Event()
        Thread(target=self._scan_catalog, args=(replies, cancelled), name="reversi-ex-library", daemon=True).start()

    def _large_catalog(self) -> bool:
        files = chain(
            (self._root / name for name in ("match.json", "study.json", "study.rexstudy.json")),
            *((self._root / group).glob("*.json") for group in ("matches", "studies", "boards")),
        )
        count = total = 0
        for path in files:
            try:
                total += path.stat().st_size
            except OSError:
                continue
            count += 1
            if count > _IMMEDIATE_RECORDS or total >= _IMMEDIATE_BYTES:
                return True
        return False

    def _scan_catalog(self, replies: Queue[Catalog | OSError | ValueError], cancelled: Event) -> None:
        try:
            result = self._read_catalog(cancelled)
        except (OSError, ValueError) as error:
            result = error
        if not cancelled.is_set():
            replies.put_nowait(result)

    def _cancel_scan(self) -> None:
        if self._scan_cancelled is not None:
            self._scan_cancelled.set()
        self._scan_cancelled = self._scan = None

    def _receive_catalog(self, skin: Skin) -> None:
        if self._scan is None:
            return
        try:
            result = self._scan.get_nowait()
        except Empty:
            return
        self._cancel_scan()
        if isinstance(result, (OSError, ValueError)):
            self._notice = skin.language(f"ライブラリを読み込めませんでした。 {result}", f"Could not load the library. {result}")
        else:
            self._set_catalog(result)

    def _set_catalog(self, catalog: Catalog) -> None:
        self._entries, self._unreadable = catalog
        self._apply_filters()

    def _read_catalog(self, cancelled: Event | None = None) -> Catalog:
        checkpoint = self._root / "match.json"
        current_id = None
        if self._category == "trash":
            entries = []
            unreadable = 0
            paths = hidden_match_archives(self._root)
        else:
            boards, unreadable = self._boards.summaries()
            entries = [LibraryEntry("board", record.record_id, record.name, Mode.SANDBOX,
                                    record.victory, record.size, record.saved_at_ns) for record in boards]
            if cancelled is not None and cancelled.is_set():
                return (), unreadable
            entries.extend(LibraryEntry("study", summary.document_id, summary.name, summary.mode,
                                        summary.victory, summary.size, summary.saved_at_ns, study=summary)
                           for summary in self._studies.search())
            paths = chain((checkpoint,) if checkpoint.is_file() else (), visible_match_archives(self._root))
        for path in paths:
            if cancelled is not None and cancelled.is_set():
                return (), unreadable
            try:
                summary = load_match_summary(path)
                if path == checkpoint:
                    current_id = summary.match_id
                elif path != match_record_path(self._root, summary.match_id):
                    raise ValueError("Archived match ID does not match its file name.")
                elif summary.match_id == current_id:
                    continue
            except (OSError, ValueError):
                unreadable += 1
                continue
            key = "current" if path == checkpoint else path.stem
            entries.append(LibraryEntry("match", key, summary.match_id, summary.mode, summary.victory,
                                        summary.size, summary.saved_at_ns, match_path=path, size_bytes=summary.size_bytes))
        return tuple(entries), unreadable

    def _apply_filters(self) -> None:
        terms = tuple(normalize("NFKC", self._query.text).casefold().split())
        matching = (
            entry for entry in self._entries
            if (self._category in ("all", "trash") or entry.kind == self._category)
            and (self._mode is None or entry.mode is self._mode)
            and (self._rule is None or entry.victory is self._rule)
            and entry.matches(terms)
        )
        order = 1 if self._oldest_first else -1
        self._matching = tuple(sorted(matching, key=lambda entry: (order * entry.saved_at_ns, entry.identity)))
        if self._category == "trash":
            self._trash_bytes = sum(entry.size_bytes for entry in self._matching)
        self._page = 0
        if self._selected not in self._matching:
            self._selected = None
            self._position = None

    def _filter(self, name: str, value) -> None:
        setattr(self, name, value)
        self._apply_filters()

    def _choose_category(self, category: Category, skin: Skin) -> None:
        change_catalog = (category == "trash") != (self._category == "trash")
        self._category = category
        self._notice = ""
        if change_catalog:
            self._set_catalog(((), 0))
            try:
                self._refresh()
            except (OSError, ValueError) as error:
                self._notice = skin.language(f"一覧を読み込めませんでした。 {error}", f"Could not read records. {error}")
        else:
            self._apply_filters()

    def _clear_query(self) -> None:
        self._query.text = ""
        self._query.cursor = 0
        self._apply_filters()

    def _start_search(self, skin: Skin) -> None:
        self._editing = True
        self._query.selected = True
        skin.focus = "home-library-search"
        pygame.key.start_text_input()

    def _stop_search(self) -> None:
        if self._editing:
            self._editing = False
            self._query.composition = ""
            pygame.key.stop_text_input()

    def close(self) -> None:
        self._stop_search()
        self._cancel_scan()

    def handle(self, event: pygame.event.Event, viewport: Viewport) -> bool:
        if self._editing:
            if self._search_rect is not None:
                position_text_input(self._search_rect, viewport)
            if event.type == pygame.TEXTEDITING:
                self._query.composition = event.text
                return True
            if event.type == pygame.TEXTINPUT:
                self._query.composition = ""
                self._query.insert(event.text)
                self._apply_filters()
                return True
            if event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_ESCAPE, pygame.K_RETURN, pygame.K_KP_ENTER):
                    if not self._query.composition:
                        self._stop_search()
                    return True
                if event.key == pygame.K_TAB and not self._query.composition:
                    self._stop_search()
                    return False
                self._query.key(event)
                self._apply_filters()
                return True
            if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1 and (
                self._search_rect is None or not self._search_rect.collidepoint(viewport.logical(event.pos))
            ):
                self._stop_search()
            if event.type == pygame.WINDOWFOCUSLOST:
                self._query.composition = ""
        if self._delete_requested and event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
            self._delete_requested = False
            return True
        if not self._delete_requested and event.type == pygame.MOUSEWHEEL:
            point = viewport.logical(getattr(event, "pos", pygame.mouse.get_pos()))
            if self._list_rect.collidepoint(point):
                self._step_page(-event.y)
                return True
        return False

    def _step_page(self, step: int) -> None:
        self._page = min(self._page_count - 1, max(0, self._page + step))

    def _select(self, game: "GameUI", entry: LibraryEntry) -> None:
        if self._selected == entry:
            return
        self._selected, self._position, self._notice = entry, None, ""
        try:
            if entry.match_path is not None:
                self._position = game.preview_library_match(entry.match_path)
            elif entry.kind == "study":
                self._position = self._studies.load(entry.key).displayed_position
            else:
                self._position = self._boards.load(entry.key).state.position
        except (OSError, ValueError) as error:
            self._notice = str(error)

    def _remove(self, game: "GameUI") -> None:
        skin = game.skin
        entry = self._selected
        if entry is None:
            self._delete_requested = False
            return
        try:
            if entry.kind == "match":
                game.remove_library_match(entry.name)
                self._notice = skin.language("棋譜をライブラリから削除しました。", "Match removed from the library.")
            elif entry.kind == "board":
                self._boards.delete(entry.key)
            else:
                self._studies.delete(entry.key)
            if entry.kind != "match":
                self._notice = skin.language("保存データを削除しました。", "Saved item deleted.")
        except (OSError, ValueError) as error:
            self._notice = str(error)
        else:
            self._entries = tuple(item for item in self._entries if item != entry)
            self._apply_filters()
        finally:
            self._delete_requested = False

    def _export_board(self, skin: Skin) -> None:
        try:
            path = export_board_text(self._position, self._root / "exports", name="library-board")
            self._notice = skin.language(f"旧EX盤面を書き出しました。 {path}", f"Exported EX board. {path}")
        except (OSError, ValueError) as error:
            self._notice = str(error)

    def _restore(self, entry: LibraryEntry, skin: Skin) -> None:
        try:
            restore_match_archive(self._root, entry.name)
        except (ValueError, OSError) as error:
            self._notice = str(error)
            return
        self._entries = tuple(item for item in self._entries if item != entry)
        self._apply_filters()
        skin.focus = "home-library-trash"
        self._notice = skin.language("棋譜を対局の一覧に戻しました。", "Match record restored to the library.")

    def draw(self, surface: pygame.Surface, game: "GameUI") -> None:
        skin = game.skin
        t = skin.language
        self._receive_catalog(skin)
        available = surface.get_rect().inflate(-48, -36)
        bounds = pygame.Rect(0, 0, min(1134, available.width), min(702, available.height))
        bounds.center = available.center
        dialog_panel(surface, skin, bounds, identifier="home-library")
        inner = bounds.inflate(-48, -38)
        heading, content = split_layout(inner, 49, vertical=True)
        skin.text(surface, t("ライブラリ", "Library"), heading.midleft, align="midleft", size=29, bold=True)
        close = pygame.Rect(heading.right - 136, heading.y, 136, skin.control_height())
        skin.button(surface, "home-records-close", t("閉じる", "Close"), close, game.close_home_records,
                    shortcut="Esc")
        categories, content = split_layout(content, skin.control_height(), vertical=True)
        for (key, labels), rect in zip(_CATEGORY_LABELS.items(), distribute(categories, len(_CATEGORY_LABELS))):
            skin.tab(surface, f"home-library-{key}", t(*labels), rect,
                     lambda key=key: self._choose_category(key, skin), selected=self._category == key)
        search, content = split_layout(content, skin.control_height(), vertical=True)
        field, tools = split_layout(search, search.width - 410)
        self._search_rect = field
        prompt = self._query.text or t("名前・タグ・メモを検索", "Search name, tags or memo")
        skin.button(surface, "home-library-search", "" if self._editing else prompt, field,
                    lambda: self._start_search(skin))
        if self._editing:
            self._query.draw(surface, skin, field, focused=True)
        active_filters = self._mode is not None or self._rule is not None
        for key, label, action, rect in zip(
            ("clear", "filters", "date"),
            (t("検索解除", "Clear"), t("絞り込み •", "Filters •") if active_filters else t("絞り込み", "Filters"),
             t("古い順", "Oldest") if self._oldest_first else t("新しい順", "Newest")),
            (self._clear_query, lambda: setattr(self, "_filters", not self._filters),
             lambda: self._filter("_oldest_first", not self._oldest_first)), distribute(tools, 3),
        ):
            skin.button(surface, f"home-library-{key}", label, rect, action,
                        enabled=key != "clear" or bool(self._query.text), selected=key == "filters" and self._filters)
        if self._filters:
            content = self._draw_filters(surface, skin, content)
        body, footer = split_layout(content, content.height - 52, gap=7, vertical=True)
        listing, details = split_layout(body, body.width * 51 // 100)
        self._draw_listing(surface, game, listing)
        self._draw_details(surface, game, details)
        status, importer = split_layout(footer, footer.width - 224)
        notice = self._notice or game.notice
        if not notice and self._unreadable:
            notice = t(f"読めない保存データが {self._unreadable} 件あります。",
                       f"{self._unreadable} saved items could not be read.")
        skin.status(surface, notice, status)
        if self._category == "trash":
            count = len(self._matching)
            skin.text(surface, t(f"{count} 件", f"{count} records") + f" · {self._trash_bytes:,} B",
                      importer.midright, align="midright", size=15, width=importer.width)
        else:
            board_import = self._category == "board"
            importer_label = t("盤面の入出力", "Board files") if board_import else t("棋譜・研究の入出力", "Study files")
            skin.button(surface, "home-library-import", importer_label, importer,
                        lambda: game.open_library_import(board=board_import), text_size=15,
                        tooltip=t("対応形式の読み込みと書き出し", "Import and export supported file formats"))
        if self._delete_requested:
            self._draw_delete(surface, game)

    def _draw_filters(self, surface: pygame.Surface, skin: Skin, content: pygame.Rect) -> pygame.Rect:
        height = skin.control_height(15, min_height=32)
        modes, content = split_layout(content, height, gap=7, vertical=True)
        rules, content = split_layout(content, height, gap=8, vertical=True)
        t = skin.language
        options = ((None, ("全モード", "All modes")), *_MODE_LABELS.items())
        for (mode, labels), rect in zip(options, distribute(modes, len(options))):
            compact = {Mode.CORNER_WALLS: "Corner", Mode.LEAST: "Fewest"}.get(mode, labels[1])
            skin.button(surface, f"home-library-mode-{mode or 'all'}", t(labels[0], compact), rect,
                        lambda mode=mode: self._filter("_mode", mode), selected=self._mode == mode, text_size=15,
                        tooltip=t(*labels) if compact != labels[1] else None)
        options = ((None, ("全ルール", "All rules")), *_RULE_LABELS.items())
        for (rule, labels), rect in zip(options, distribute(rules, len(options))):
            skin.button(surface, f"home-library-rule-{rule or 'all'}", t(*labels), rect,
                        lambda rule=rule: self._filter("_rule", rule), selected=self._rule == rule, text_size=15)
        return content

    def _primary(self, game: "GameUI", entry: LibraryEntry) -> Callable[[], None]:
        if entry.match_path is not None:
            return lambda: game.open_saved_record(entry.match_path)
        if entry.kind == "study":
            return lambda: game.open_home_study(entry.key)
        return lambda: game.open_home_board(entry.key)

    def _draw_listing(self, surface: pygame.Surface, game: "GameUI", bounds: pygame.Rect) -> None:
        skin = game.skin
        t = skin.language
        self._list_rect = bounds
        height = skin.control_height(16, min_height=40)
        rows, pages = split_layout(bounds, bounds.height - height - 8, gap=8, vertical=True)
        count = len(self._matching)
        per_page = max(1, (rows.height + 6) // (height + 6))
        self._page_count = max(1, (count + per_page - 1) // per_page)
        self._step_page(0)
        start = self._page * per_page
        if not count:
            message = (t("保存データを読み込み中…", "Loading saved items…") if self._scan is not None
                       else t("該当する保存データはありません。", "No saved items match these filters."))
            skin.paragraph(surface, message, rows, size=19)
        for index, entry in enumerate(self._matching[start:start + per_page]):
            row = pygame.Rect(rows.x, rows.y + index * (height + 6), rows.width, height)
            preview, action = split_layout(row, row.width - 106)
            if self._category == "trash":
                preview = row
            label = f"{t(*_CATEGORY_LABELS[entry.kind])}  ·  {entry.label(skin)}"
            key = entry.key if entry.kind == "match" else f"{entry.kind}-{entry.key}"
            skin.button(surface, f"home-library-preview-{key}", label, preview,
                        lambda entry=entry: self._select(game, entry), selected=self._selected == entry, text_size=16)
            if self._category == "trash":
                continue
            action_label = (t("編集", "Edit") if entry.kind == "board" else
                            t("研究", "Study") if entry.kind == "match" else t("開く", "Open"))
            tip = t("編集画面で盤面を開きます。試遊もできます。", "Open in the editor to edit or play")
            skin.button(surface, f"home-record-{key}", action_label, action, self._primary(game, entry),
                        tooltip=tip if entry.kind == "board" else None, text_size=16)
        previous, counter, following = distribute(pages, 3)
        skin.button(surface, "home-records-prev", t("前へ", "Previous"), previous,
                    lambda: self._step_page(-1), enabled=self._page > 0, text_size=16)
        skin.text(surface, f"{self._page + 1}/{self._page_count}  ·  {count}", counter.center, align="center", size=16,
                  width=counter.width, color=palette.TEXT_MUTED)
        skin.button(surface, "home-records-next", t("次へ", "Next"), following,
                    lambda: self._step_page(1), enabled=self._page + 1 < self._page_count, text_size=16)

    def _draw_details(self, surface: pygame.Surface, game: "GameUI", bounds: pygame.Rect) -> None:
        skin = game.skin
        t = skin.language
        panel(surface, bounds, color=palette.BACKGROUND)
        area = bounds.inflate(-24, -20)
        entry = self._selected
        if entry is None:
            skin.paragraph(surface, t("項目を選んで盤面と詳細を表示します。", "Select an item to preview its board and details."),
                           area, size=18)
            return
        height = skin.control_height(15, min_height=34)
        preview, actions = split_layout(area, area.height - height - 8, gap=8, vertical=True)
        name, preview = split_layout(preview, 2 * (skin.font(18, False).get_linesize() + 1), gap=4, vertical=True)
        skin.paragraph(surface, entry.label(skin), name, size=18, color=palette.LIGHT_STONE)
        info, preview = split_layout(preview, 2 * (skin.font(15, False).get_linesize() + 1), gap=7, vertical=True)
        width, board_height = entry.size
        mode = t(*_MODE_LABELS[entry.mode]) if entry.mode in _MODE_LABELS else "—"
        label = f"{mode} · {width}×{board_height} · {t(*_RULE_LABELS[entry.victory])}\n{entry.date}"
        if entry.size_bytes is not None:
            label += f" · {entry.size_bytes:,} B"
        skin.paragraph(surface, label, info, size=15)
        if self._position is not None and min(preview.size) >= 8:
            surface.blit(board_preview(self._position, preview.size), preview.topleft)

        buttons = []
        if self._category == "trash":
            skin.button(surface, "home-library-restore", t("棋譜を復元", "Restore record"), actions,
                        lambda: self._restore(entry, skin), primary=True,
                        tooltip=t("棋譜を対局の一覧に戻します。", "Return this record to the match list."))
            return
        if entry.kind == "match":
            if entry.key == "current":
                buttons.append(("resume", t("対局を再開", "Resume"), game.resume_library_match, True))
            buttons.append(("rematch", t("再戦", "Rematch"), lambda: game.rematch_library_match(entry.match_path),
                            self._position is not None))
        elif entry.kind == "study":
            buttons.append(("files", t("入出力", "File tools"), lambda: game.open_home_study(entry.key, files=True), True))
        else:
            buttons.append(("study-board", t("局面を研究", "Study"), lambda: game.study_library_board(entry.key), True))
        buttons.append(("export", t("盤面を書出", "Export"), lambda: self._export_board(skin),
                        self._position is not None))
        if entry.kind != "match" or entry.key != "current":
            buttons.append(("remove", t("削除", "Delete"), lambda: setattr(self, "_delete_requested", True), True))
        for (key, text, action, enabled), rect in zip(buttons, distribute(actions, len(buttons))):
            skin.button(surface, f"home-library-{key}", text, rect, action, enabled=enabled,
                        text_size=15, danger=key == "remove",
                        tooltip=t("盤面を旧EX形式で書き出す", "Export the displayed board as EX text")
                        if key == "export" else None)

    def _draw_delete(self, surface: pygame.Surface, game: "GameUI") -> None:
        skin = game.skin
        t = skin.language
        bounds = pygame.Rect(0, 0, 680, 300)
        bounds.center = surface.get_rect().center
        dialog_panel(surface, skin, bounds, identifier="home-library-delete")
        inside = bounds.inflate(-46, -40)
        text, actions = split_layout(inside, inside.height - skin.control_height() - 12, vertical=True)
        entry = self._selected
        title = (t("棋譜を一覧から削除しますか？", "Remove this match?") if entry.kind == "match"
                 else t("保存データを削除しますか？", "Delete this saved item?"))
        skin.text(surface, title, text.topleft, size=24, bold=True, width=text.width)
        text.y += skin.font(24, True).get_height() + 12
        text.height -= skin.font(24, True).get_height() + 12
        summary = entry.label(skin)
        if entry.kind == "match":
            width, height = entry.size
            summary += f"  ·  {width}×{height}  ·  {entry.key[:12]}"
            detail = t("棋譜は「削除済み棋譜」から復元できます。研究・試遊への復帰に必要な棋譜とEXPの履歴は残ります。",
                       "Restore the record from Deleted records. Studies, play tests, and EXP history "
                       "keep access to the match record.")
        else:
            detail = t("保存ファイルそのものを削除します。", "This deletes the saved file.")
        detail_height = skin.paragraph_height(detail, text.width, size=15)
        name, detail_bounds = split_layout(text, text.height - detail_height - 8, gap=8, vertical=True)
        skin.paragraph(surface, summary, name, size=18)
        skin.paragraph(surface, detail, detail_bounds, size=15)
        cancel, delete = distribute(actions, 2)
        skin.button(surface, "home-library-delete-cancel", t("キャンセル", "Cancel"), cancel,
                    lambda: setattr(self, "_delete_requested", False), shortcut="Esc")
        skin.button(surface, "home-library-delete-confirm", t("削除する", "Delete"), delete,
                    lambda: self._remove(game), danger=True)
