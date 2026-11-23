"""Browse saved studies and edit the current study's searchable details."""

from collections.abc import Callable
from dataclasses import replace
from datetime import date

import pygame

from reversi_ex.domain import Victory
from reversi_ex.storage.study_records import StudyLibrary, StudySummary
from reversi_ex.study import StudyDocument

from . import palette
from .widgets import Skin


class ResearchLibraryView:
    def __init__(self, storage: StudyLibrary, document: StudyDocument) -> None:
        self._storage = storage
        self._document = document
        self._query = ""
        self._from_source = False
        self._details = False
        self._results: tuple[StudySummary, ...] = ()
        self._page = 0

    def refresh(self) -> None:
        source = self._document.source_match_id if self._from_source else None
        self._results = self._storage.search(self._query, source_match_id=source)
        self._page = 0

    def _change_query(self, text: str) -> None:
        self._query = text.strip()
        self.refresh()

    def _toggle_details(self, finish_edit: Callable[[], bool]) -> None:
        if finish_edit():
            self._details = not self._details

    def _toggle_source(self) -> None:
        self._from_source = not self._from_source
        self.refresh()

    def _change_page(self, direction: int) -> None:
        self._page += direction

    def draw(
        self, surface: pygame.Surface, skin: Skin, area: pygame.Rect, *,
        save: Callable[[], None], open_study: Callable[[str], None] | None,
        edit: Callable[[str, str, Callable[[str], None]], None],
        editing_value: Callable[[str], str | None],
        finish_edit: Callable[[], bool],
    ) -> None:
        t = skin.language
        width = (area.width - 5) // 2
        skin.button(
            surface, "research-library-view", t("研究一覧", "Saved studies") if self._details
            else t("研究の情報を編集", "Edit study details"),
            (area.x, area.y + 33, width, 28), lambda: self._toggle_details(finish_edit),
        )
        skin.button(surface, "research-library-save", t("研究を保存", "Save study"),
                    (area.x + width + 5, area.y + 33, width, 28), save, primary=True)
        if self._details:
            self._draw_details(surface, skin, area, edit, editing_value)
        else:
            self._draw_list(surface, skin, area, open_study, edit, editing_value)

    def _draw_details(self, surface, skin, area, edit, editing_value) -> None:
        t = skin.language
        doc = self._document
        info = doc.metadata
        fields = (
            ("name", t("名前", "Name"), doc.name),
            ("played_on", t("日付 (YYYY-MM-DD)", "Date (YYYY-MM-DD)"), info.played_on.isoformat() if info.played_on else ""),
            ("black_player", t("黒の対戦者", "Black player"), info.black_player),
            ("white_player", t("白の対戦者", "White player"), info.white_player),
            ("tags", t("タグ (カンマ区切り)", "Tags (comma separated)"), ", ".join(info.tags)),
            ("memo", t("メモ", "Memo"), info.memo),
        )
        for index, (field, heading, value) in enumerate(fields):
            display = editing_value(field)
            display = (value.splitlines()[0] if value else "") if display is None else display
            label = f"{heading}  {display}" if display else heading
            skin.button(
                surface, f"research-library-{field}", label, (area.x, area.y + 66 + index * 32, area.width, 28),
                lambda key=field, text=value: edit(key, text, lambda entered: self._change_detail(key, entered)),
            )
        position = doc.initial_position
        rule = t("多数勝利", "Most discs") if position.victory is Victory.MOST else t("少数勝利", "Least discs")
        mode = f" · {doc.mode.value}" if doc.mode is not None else ""
        size = f"{position.topology.width}×{position.topology.height}"
        skin.text(surface, f"{t('ルール', 'Rules')}  {rule} · {size}{mode}",
                  (area.x, area.y + 269), size=15, width=area.width)
        skin.text(surface, t("Enterで入力確定、Escで取消", "Enter applies the field, Esc cancels."),
                  (area.x, area.y + 294), size=14, width=area.width, color=palette.TEXT_MUTED)

    def _change_detail(self, field: str, text: str) -> None:
        if field == "name":
            self._document.name = text.strip()
            return
        value = text
        if field == "played_on":
            clean = text.strip()
            try:
                value = date.fromisoformat(clean) if clean else None
            except ValueError as exc:
                raise ValueError("Use a valid date in YYYY-MM-DD format.") from exc
            if value is not None and value.isoformat() != clean:
                raise ValueError("Use a valid date in YYYY-MM-DD format.")
        elif field == "tags":
            value = tuple(dict.fromkeys(tag.strip() for tag in text.replace("、", ",").replace("，", ",").split(",")
                                        if tag.strip()))
        elif field != "memo":
            value = text.strip()
        self._document.set_metadata(replace(self._document.metadata, **{field: value}))

    def _draw_list(self, surface, skin, area, open_study, edit, editing_value) -> None:
        t = skin.language
        query_label = editing_value("query")
        query_label = (self._query or t("名前・日付・対戦者・ルール・タグ・メモを検索",
                                       "Search name, date, players, rules, tags or memo")) if query_label is None else query_label
        skin.button(surface, "research-library-search", query_label, (area.x, area.y + 66, area.width - 71, 28),
                    lambda: edit("query", self._query, self._change_query))
        skin.button(surface, "research-library-clear", t("解除", "Clear"),
                    (area.right - 66, area.y + 66, 66, 28), lambda: self._change_query(""), enabled=bool(self._query))
        skin.button(
            surface, "research-library-source", t("元対局で絞る", "Filter by source match"),
            (area.x, area.y + 98, area.width // 2, 28), self._toggle_source, selected=self._from_source,
            enabled=self._document.source_match_id is not None,
        )
        count = len(self._results)
        skin.text(surface, t(f"{count}件", f"{count} studies"), (area.right, area.y + 104), size=15,
                  align="topright", color=palette.TEXT_MUTED)
        if not self._results:
            skin.text(surface, t("該当する研究はありません", "No matching studies"), (area.x, area.y + 139),
                      size=15, width=area.width, color=palette.TEXT_MUTED)
            return
        per_page = 4
        start = self._page * per_page
        for index, entry in enumerate(self._results[start:start + per_page]):
            y = area.y + 132 + index * 48
            title = entry.name or t("無題", "Untitled")
            skin.button(
                surface, f"research-library-open-{entry.document_id}", title, (area.x, y, area.width, 26),
                lambda document_id=entry.document_id: open_study(document_id), enabled=open_study is not None
                and entry.document_id != self._document.document_id,
                selected=entry.document_id == self._document.document_id,
            )
            skin.text(surface, _row_details(entry, skin), (area.x + 4, y + 26), size=13,
                      color=palette.TEXT_MUTED, width=area.width - 8)
        skin.button(surface, "research-library-prev", t("前", "Previous"), (area.x, area.y + 328, 85, 28),
                    lambda: self._change_page(-1), enabled=self._page > 0)
        skin.button(surface, "research-library-next", t("次", "Next"), (area.right - 85, area.y + 328, 85, 28),
                    lambda: self._change_page(1), enabled=start + per_page < count)


def _row_details(entry: StudySummary, skin: Skin) -> str:
    info = entry.metadata
    width, height = entry.size
    t = skin.language
    rule = t("多数", "Most") if entry.victory is Victory.MOST else t("少数", "Least")
    players = f"{info.black_player or '–'} / {info.white_player or '–'}" if info.black_player or info.white_player else ""
    pieces = (info.played_on.isoformat() if info.played_on else "", players, f"{width}×{height} {rule}", *info.tags,
              info.memo.splitlines()[0] if info.memo else "")
    return " · ".join(filter(None, pieces))
