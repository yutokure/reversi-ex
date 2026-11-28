"""Standalone Pygame sandbox editor for integration into the game desktop."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

import pygame

from reversi_ex.application.match import MatchStateError
from reversi_ex.domain import MODE_DEFINITIONS, Cell, Coordinate, Mode, Position, Victory, opponent
from reversi_ex.editor import BoardDraft, DraftState, PaintMode, TrialStart
from reversi_ex.storage.board_records import MAX_BOARD_NAME, BoardLibrary, BoardRecord
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board

from . import palette
from .board_view import square_name
from .editor_board import EditorBoard, board_thumbnail
from .editor_fields import EditorField, position_text_input
from .widgets import PANEL_GAP, Button, Skin, Viewport, distribute, panel, split_layout

_WORKSPACE = pygame.Rect(32, 103, 1216, 637)
_SIDEBAR_WIDTH = 342
_BOARD_NAV_HEIGHT = 47
_PAGE_SIZE = 3
_ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0), pygame.K_UP: (0, -1), pygame.K_DOWN: (0, 1)}
_PAINTS = (
    (Cell.BLACK, "● 黒石", "● Black"), (Cell.WHITE, "○ 白石", "○ White"),
    (Cell.WALL, "■ 壁", "■ Wall"), (Cell.EMPTY, "× 消去", "× Erase"),
)
_MODES = (
    (PaintMode.BRUSH, "ブラシ", "Brush"), (PaintMode.LINE, "直線", "Line"),
    (PaintMode.RECTANGLE, "矩形の枠", "Frame"), (PaintMode.FILL, "塗りつぶし", "Fill"),
)


def copy_board_text(position: Position) -> str:
    """Copy a position as legacy EX text, including when viewing past play."""
    text = serialize_legacy_board(position)
    pygame.scrap.put_text(text)
    return text


def export_board_text(position: Position, directory: Path, *, name: str) -> Path:
    """Write a standalone legacy EX file without depending on the clipboard."""
    text = serialize_legacy_board(position)
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="\n", prefix=f"{name}-", suffix=".txt",
                            dir=directory, delete=False) as stream:
        stream.write(text + "\n")
        return Path(stream.name)


def legacy_board_format_note(skin: Skin) -> str:
    return skin.language(
        "旧EX形式は盤面の配置のみ。勝利条件、担当色、手番、AI設定、盤面名、棋譜、生成seedは含まれません。",
        "Legacy EX text contains only the board layout. It omits the victory rule, player color, turn, "
        "AI settings, board name, move history, and generation seed.",
    )


@dataclass(slots=True)
class _Dialog:
    kind: Literal["resize", "save", "delete", "load", "export"]
    fields: tuple[EditorField, ...] = ()
    focused: int | None = None
    record: BoardRecord | None = None
    confirm_size: tuple[int, int] | None = None

    def size(self) -> tuple[int, int] | None:
        if self.kind == "resize" and all(field.text for field in self.fields):
            return int(self.fields[0].text), int(self.fields[1].text)
        return None


class EditorScreen:
    """Render and operate a draft in logical window points.

    Keep the draft and screen alive while playing the trial. The caller owns
    match settings, starting a GameSession, replay and trial match records.
    """

    def __init__(self, draft: BoardDraft, library: BoardLibrary, *,
                 on_trial: Callable[[TrialStart], None], on_exit: Callable[[], None],
                 on_study: Callable[[DraftState], None] | None = None,
                 skin: Skin | None = None) -> None:
        self.draft = draft
        self.library = library
        self.on_trial = on_trial
        self.on_exit = on_exit
        self.on_study = on_study
        self.skin = Skin() if skin is None else skin
        self._tab = "tools"
        self._panel_open = True
        self._paint = Cell.BLACK
        self._mode = PaintMode.BRUSH
        self._mirror_x = False
        self._mirror_y = False
        self._focus: Coordinate | None = None
        self._pan_from: tuple[int, int] | None = None
        self._stroke_point: tuple[int, int] | None = None
        self._pressed_control: str | None = None
        self._pointer = (-1, -1)
        self._space = False
        self._dialog: _Dialog | None = None
        self._workspace = _WORKSPACE.copy()
        self.board = EditorBoard(draft, self._board_layout(self._panes()[0])[0])
        self._viewport: Viewport | None = None
        self._records: tuple[BoardRecord, ...] = ()
        self._selected: str | None = None
        self._loaded: BoardRecord | None = None
        self._page = 0
        self.notice = ""
        self._refresh()

    def _refresh(self) -> None:
        listing = self.library.listing()
        self._records = listing.records
        self._page = min(self._page, max(0, (len(self._records) - 1) // _PAGE_SIZE))
        if listing.unreadable:
            self.notice = self.skin.language(f"読めない保存盤面が {len(listing.unreadable)} 件あります。",
                                             f"{len(listing.unreadable)} saved boards could not be read.")

    def _report(self, action: Callable[[], object], failure: str | None = None) -> None:
        self.notice = ""
        try:
            action()
        except (OSError, ValueError, pygame.error) as exc:
            self.notice = f"{failure} {exc}" if failure is not None else str(exc)

    def _play(self) -> None:
        try:
            trial = self.draft.begin_trial()
        except MatchStateError:
            self.notice = self.skin.language(
                "双方とも着手できません。黒石と白石を置き、相手の石を挟める空きマスを作ってください。",
                "Neither color can move. Place both colors and leave room to bracket a disc.",
            )
            return
        try:
            self.on_trial(trial)
        except Exception:
            self.draft.return_to_draft()
            raise

    def _import_board(self) -> None:
        state = self.draft.state
        position = parse_legacy_board(pygame.scrap.get_text(), side_to_move=state.player_color,
                                      victory=state.position.victory)
        self.draft.import_position(position)
        self.board.fit()
        self._focus = None
        self.notice = self.skin.language("旧EX形式の盤面を読み込みました。", "Imported a legacy EX board.")

    def _copy_board(self) -> None:
        copy_board_text(self.draft.position)
        self.notice = self.skin.language("盤面をコピーしました。", "Board copied to clipboard.") + " " + (
            legacy_board_format_note(self.skin)
        )

    def _load(self, record: BoardRecord) -> None:
        self._loaded = self.library.load(record.record_id)
        self.draft.load(self._loaded.state)
        self.board.fit()
        self._focus = None
        self.notice = self.skin.language("盤面を読み込みました。", "Loaded the board.")

    def open_saved_board(self, record: BoardRecord) -> None:
        """Open a named board while preserving an undo path for the current draft."""
        self._select_record(record.record_id)
        if self.draft.dirty:
            self._set_dialog(_Dialog("load", record=record))
        else:
            self._report(lambda: self._load(record))

    def show_file_tools(self) -> None:
        """Open the editor's file actions from the library."""
        self._panel_open = True
        self._set_tab("files")

    def _select_record(self, record_id: str) -> None:
        self._selected = record_id
        self._page = next((index // _PAGE_SIZE for index, record in enumerate(self._records)
                           if record.record_id == record_id), self._page)

    def _dialog_field(self, index: int) -> pygame.Rect:
        _, sidebar = self._panes()
        area = pygame.Rect(sidebar.x + 16, sidebar.y + 122, sidebar.width - 32, self.skin.control_height())
        return distribute(area, len(self._dialog.fields))[index]

    def _set_dialog(self, dialog: _Dialog | None) -> None:
        self._dialog = dialog
        self._pressed_control = None
        self.skin.buttons.clear()
        self.skin.focus = None
        if dialog is None:
            pygame.key.stop_text_input()
        else:
            self._set_field(0 if dialog.fields else None)
            if not dialog.fields:
                self.skin.focus = "dialog-cancel"
        self._space = False
        self.skin.cancel_press()

    def _set_field(self, index: int | None) -> None:
        dialog = self._dialog
        if dialog.focused is not None:
            dialog.fields[dialog.focused].composition = ""
        dialog.focused = index
        if index is None:
            pygame.key.stop_text_input()
        else:
            self.skin.focus = f"dialog-field-{index}"
            pygame.key.start_text_input()
            position_text_input(self._dialog_field(index), self._viewport)

    def _cancel_dialog(self) -> None:
        self.notice = ""
        self._set_dialog(None)

    def _resize_dialog(self) -> None:
        topology = self.draft.position.topology
        self._open_resize_dialog((topology.width, topology.height))

    def request_resize(self, width: int, height: int) -> None:
        """Apply setup expansion immediately and preview any requested crop."""
        size = width, height
        if self._crops_board(size):
            self._open_resize_dialog(size, confirm_crop=True)
        else:
            self._apply_resize(size)

    def _crops_board(self, size: tuple[int, int]) -> bool:
        topology = self.draft.position.topology
        return size[0] < topology.width or size[1] < topology.height

    def _apply_resize(self, size: tuple[int, int]) -> None:
        if self.draft.resize(*size):
            self._focus = None

    def _open_resize_dialog(self, size: tuple[int, int], *, confirm_crop: bool = False) -> None:
        t = self.skin.language
        self._set_dialog(_Dialog("resize", (
            EditorField(t("幅", "Width"), 2, str(size[0]), numeric=True),
            EditorField(t("高さ", "Height"), 2, str(size[1]), numeric=True),
        )))
        if confirm_crop:
            self._confirm_crop(size)

    def _confirm_crop(self, size: tuple[int, int]) -> None:
        self._dialog.confirm_size = size
        self.notice = self.skin.language("斜線のマスを切り取ります。ボタンを押して確定します。",
                                        "Striped squares will be removed. Confirm to apply the crop.")

    def _save_dialog(self) -> None:
        self._set_dialog(_Dialog("save", (
            EditorField(self.skin.language("盤面名", "Board name"), MAX_BOARD_NAME,
                        self._loaded.name if self._loaded is not None else ""),
        )))

    def _confirm_dialog(self) -> None:
        dialog = self._dialog
        t = self.skin.language
        if dialog.kind == "resize":
            size = dialog.size()
            if size is None:
                raise ValueError(t("幅と高さを入力してください。", "Enter a width and height."))
            try:
                MODE_DEFINITIONS[Mode.SANDBOX].validate_dimensions(*size)
            except ValueError:
                raise ValueError(t("幅と高さは4〜64で指定してください。", "Enter a width and height from 4 to 64.")) from None
            if size != dialog.confirm_size and self._crops_board(size):
                self._confirm_crop(size)
                return
            self._apply_resize(size)
        elif dialog.kind == "export":
            path = export_board_text(self.draft.position, self.library.directory.parent / "exports", name="ex-draft")
            self.notice = t(f"旧EX盤面を保存しました。 {path}", f"Saved legacy EX board. {path}")
            self._set_dialog(None)
            return
        elif dialog.kind == "save":
            name = dialog.fields[0].text.strip()
            if not name:
                raise ValueError(t("盤面名を入力してください。", "Enter a board name."))
            record_id = self._loaded.record_id if self._loaded is not None and name == self._loaded.name else None
            self._loaded = self.library.save(name, self.draft.state, record_id=record_id)
            self.draft.mark_saved()
        elif dialog.kind == "load":
            self._load(dialog.record)
        else:
            removed_id = dialog.record.record_id
            self.library.delete(removed_id)
            if self._loaded is not None and self._loaded.record_id == removed_id:
                self._loaded = None
            self._selected = None
        self._set_dialog(None)
        self._refresh()
        if dialog.kind == "save":
            self._select_record(self._loaded.record_id)

    def _press_board(self, square: Coordinate, *, keyboard: bool = False) -> None:
        self.skin.focus = "board" if keyboard else None
        self._focus = square
        if self.board.edit_at(square):
            self.draft.begin_stroke(square, self._paint, self._mode, mirror_x=self._mirror_x, mirror_y=self._mirror_y)
            if keyboard:
                self.draft.finish_stroke()
            else:
                self._stroke_point = self._pointer

    def _move_stroke(self, point: tuple[int, int]) -> None:
        geometry = self.board.geometry
        visible = geometry.rect.clip(self.board.area)
        start = self._stroke_point or point
        for clipped in visible.clipline(start, point):
            self.draft.extend_stroke(geometry.square_at(clipped))
        if not visible.collidepoint(point):
            self.draft.extend_stroke(None)
        self._stroke_point = point

    def _press_control(self, point: tuple[int, int]) -> bool:
        self._pressed_control = next((button.key for button in reversed(self.skin.buttons)
                                      if button.rect.collidepoint(point)), None)
        return self.skin.press(point)

    def _release_control(self, point: tuple[int, int]) -> bool:
        pressed, self._pressed_control = self._pressed_control, None
        if pressed is None:
            self.skin.cancel_press()
            return False
        if any(button.key == pressed and button.rect.collidepoint(point) for button in self.skin.buttons):
            self.skin.click(point)
        else:
            self.skin.cancel_press()
        return True

    def _key(self, event: pygame.event.Event) -> bool:
        if self.draft.painting or self._pan_from is not None:
            if event.key == pygame.K_ESCAPE:
                self.draft.cancel_stroke()
                self._stroke_point = self._pan_from = None
            return True
        mods = getattr(event, "mod", 0)
        if mods & pygame.KMOD_CTRL:
            if event.key in (pygame.K_z, pygame.K_y):
                if event.key == pygame.K_y or mods & pygame.KMOD_SHIFT:
                    self.draft.redo()
                else:
                    self.draft.undo()
                return True
        if event.key == pygame.K_ESCAPE:
            self.on_exit()
            return True
        if event.key == pygame.K_SPACE:
            self._space = True
            return True
        if event.key == pygame.K_TAB:
            self.skin.cycle_focus(bool(mods & pygame.KMOD_SHIFT), board=True)
            if self.skin.focus == "board":
                self._reveal_focus((0, 0))
            return True
        if event.key in _ARROWS:
            if not self.skin.focus_direction(_ARROWS[event.key]):
                self.skin.focus = "board"
                self._reveal_focus(_ARROWS[event.key])
            return True
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if not self.skin.activate_focused() and self.draft.position.topology.contains(self._focus):
                self._press_board(self._focus, keyboard=True)
            return True
        return False

    def _reveal_focus(self, delta: Coordinate) -> None:
        topology = self.draft.position.topology
        current = self._focus if topology.contains(self._focus) else (topology.width // 2, topology.height // 2)
        x, y = current
        dx, dy = delta
        self._focus = (max(0, min(x + dx, topology.width - 1)), max(0, min(y + dy, topology.height - 1)))
        self.board.reveal(self._focus)

    def _dialog_event(self, event: pygame.event.Event, point: tuple[int, int]) -> bool:
        dialog = self._dialog
        field = dialog.fields[dialog.focused] if dialog.focused is not None else None
        if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            self._press_control(point)
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            if field is not None and field.composition and self._pressed_control != "dialog-cancel":
                self._pressed_control = None
                self.skin.cancel_press()
            else:
                focus = self.skin.focus
                self._release_control(point)
                if self._dialog is dialog and self.skin.focus is None:
                    self.skin.focus = focus
        elif event.type == pygame.TEXTEDITING and field is not None:
            field.composition = event.text
        elif event.type == pygame.TEXTINPUT and field is not None:
            field.composition = ""
            field.insert(event.text)
            if dialog.confirm_size is not None:
                self.notice = ""
            dialog.confirm_size = None
        elif event.type == pygame.KEYDOWN:
            if field is not None and field.composition:
                return True
            if event.key == pygame.K_ESCAPE:
                self._cancel_dialog()
            elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                if self.skin.focus == "dialog-cancel":
                    self._cancel_dialog()
                else:
                    self._report(self._confirm_dialog)
            elif event.key == pygame.K_TAB:
                keys = [f"dialog-field-{index}" for index in range(len(dialog.fields))]
                keys.extend(("dialog-confirm", "dialog-cancel"))
                step = -1 if getattr(event, "mod", 0) & pygame.KMOD_SHIFT else 1
                start = keys.index(self.skin.focus) if self.skin.focus in keys else -1 if step > 0 else 0
                target = (start + step) % len(keys)
                self.skin.focus = keys[target]
                self._set_field(target if target < len(dialog.fields) else None)
            elif field is not None:
                before = field.text
                try:
                    field.key(event)
                except pygame.error as exc:
                    self.notice = str(exc)
                if field.text != before:
                    if dialog.confirm_size is not None:
                        self.notice = ""
                    dialog.confirm_size = None
        return True

    def handle_event(self, event: pygame.event.Event, viewport: Viewport | None = None) -> bool:
        """Consume editor input. Mouse positions are logical if no viewport is supplied."""
        if self.draft.in_trial:
            return False
        if viewport is not None:
            self._resize_workspace(viewport.canvas_size)
        if viewport != self._viewport and self._dialog is not None and self._dialog.focused is not None:
            position_text_input(self._dialog_field(self._dialog.focused), viewport)
        self._viewport = viewport
        point = self._pointer
        if hasattr(event, "pos"):
            point = viewport.logical(event.pos) if viewport is not None else event.pos
            self._pointer = point
        if event.type == pygame.WINDOWFOCUSLOST:
            self.draft.cancel_stroke()
            self._stroke_point = None
            self._pressed_control = None
            self.skin.cancel_press()
            self._pan_from = None
            self._space = False
            if self._dialog is not None and self._dialog.focused is not None:
                self._dialog.fields[self._dialog.focused].composition = ""
            return True
        if self._dialog is not None:
            return self._dialog_event(event, point)
        if event.type == pygame.KEYDOWN:
            return self._key(event)
        if event.type == pygame.KEYUP and event.key == pygame.K_SPACE:
            self._space = False
            return True
        if event.type == pygame.WINDOWLEAVE:
            self.draft.extend_stroke(None)
            self._stroke_point = None
            return True
        if event.type == pygame.MOUSEWHEEL and self.board.area.collidepoint(point):
            if not self.draft.painting:
                self.board.zoom(point, event.y)
            return True
        if event.type == pygame.MOUSEMOTION:
            if self._pan_from is not None:
                self.board.pan((point[0] - self._pan_from[0], point[1] - self._pan_from[1]))
                self._pan_from = point
                return True
            elif self.draft.painting:
                self._move_stroke(point)
                return True
            return self.board.area.collidepoint(point)
        if event.type == pygame.MOUSEBUTTONDOWN:
            if self.draft.painting or self._pan_from is not None:
                return True
            if self.board.area.collidepoint(point) and (event.button == 2 or event.button == 1 and self._space):
                self._pan_from = point
                return True
            if event.button == 1:
                if self._press_control(point):
                    return True
                if self.board.use_minimap(point):
                    self.skin.cancel_press()
                    return True
                if (square := self.board.square_at(point)) is not None:
                    self._press_board(square)
                    return True
        if event.type == pygame.MOUSEBUTTONUP and event.button in (1, 2):
            if self._pan_from is not None:
                self._pan_from = None
                return True
            if event.button == 1 and self.draft.painting:
                self._move_stroke(point)
                self.draft.finish_stroke()
                self._stroke_point = None
                return True
            if event.button == 1:
                return self._release_control(point)
        return False

    def _panes(self) -> tuple[pygame.Rect, pygame.Rect]:
        if self._panel_open or self._dialog is not None:
            sidebar = min(420, max(_SIDEBAR_WIDTH, self._workspace.width * _SIDEBAR_WIDTH // _WORKSPACE.width))
            return split_layout(self._workspace, self._workspace.width - sidebar - PANEL_GAP)
        return self._workspace.copy(), pygame.Rect(0, 0, 0, 0)

    def _resize_workspace(self, size: tuple[int, int]) -> None:
        resized = pygame.Rect(32, 103, size[0] - 64, size[1] - 163)
        if resized != self._workspace:
            self._workspace = resized
            self._pan_from = None
            self.draft.finish_stroke()
            self._stroke_point = self._pressed_control = None
            self.skin.cancel_press()

    @staticmethod
    def _board_layout(pane: pygame.Rect) -> tuple[pygame.Rect, pygame.Rect]:
        area = pane.inflate(-24, -20)
        return split_layout(area, area.height - _BOARD_NAV_HEIGHT - 8, gap=8, vertical=True)

    def _set_tab(self, tab: str) -> None:
        self._tab = tab
        self.skin.buttons.clear()
        if tab == "files":
            self._report(self._refresh)

    def _toggle_panel(self) -> None:
        self._panel_open = not self._panel_open
        self.skin.buttons.clear()

    def _draw_toolbar(self, surface: pygame.Surface) -> None:
        skin = self.skin
        t = skin.language
        controls = [
            ("undo", t("元に戻す", "Undo"), self.draft.undo, self.draft.can_undo, False, "Ctrl+Z"),
            ("redo", t("やり直す", "Redo"), self.draft.redo, self.draft.can_redo, False, "Ctrl+Y"),
            ("save", t("保存", "Save"), self._save_dialog, True, False, None),
        ]
        if self.on_study is not None:
            controls.append(("new-study", t("盤面を研究", "Study board"),
                             lambda: self._report(lambda: self.on_study(self.draft.state)), True, False, None))
        controls.extend((
            ("try", t("試遊", "Play test"), lambda: self._report(self._play), True, True, None),
            ("exit", t("戻る", "Back"), self.on_exit, True, False, "Esc"),
        ))
        widths = [max(78, skin.font(17, primary).size(label)[0] + 24)
                  for _, label, _, _, primary, _ in controls]
        height = skin.control_height(min_height=44)
        area = self._workspace
        x = area.right - sum(widths) - 8 * (len(widths) - 1)
        title_width = x - area.x - 20
        skin.text(surface, t("盤面作成", "Board editor"), (area.x, 24),
                  size=31, bold=True, width=title_width)
        if self.draft.dirty:
            skin.status(surface, t("未保存の変更", "Unsaved changes"),
                        (area.x, 72, title_width, 28))
        tips = {
            "save": t("名前を付けて盤面をライブラリに保存します。", "Name this board and save it in the library."),
            "try": t("作った盤面で対局を試します。試遊を始める前の原稿にはあとで戻れます。",
                     "Test a match on this board. You can return to your draft afterward."),
        }
        for (key, label, action, enabled, primary, shortcut), width in zip(controls, widths):
            skin.button(surface, key, label, (x, 29, width, height), action, enabled=enabled,
                        primary=primary, shortcut=shortcut, tooltip=tips.get(key))
            x += width + 8

    def _draw_board_panel(self, surface: pygame.Surface, pane: pygame.Rect,
                          pointer: tuple[int, int]) -> None:
        skin = self.skin
        t = skin.language
        panel(surface, pane, color=palette.PANEL)
        self.board.area, nav = self._board_layout(pane)
        self.board.minimap_area = pygame.Rect(nav.right - 94, nav.y + 3, 88, nav.height - 6)
        preview = self._dialog.size() if self._dialog is not None else None
        if preview is not None and min(preview) < 4:
            preview = None
        geometry = self.board.geometry
        hover = pointer if self._dialog is None else (-1, -1)
        focus = self._focus if skin.focus == "board" and self._dialog is None else None
        self.board.draw(surface, hover, self._paint, focus, preview)
        sx = nav.x
        height = skin.control_height(size=16, min_height=36)
        for key, label, action, width, tip in (
            ("editor-zoom-out", "−", lambda: self.board.zoom(self.board.area.center, -1), 45, t("縮小", "Zoom out")),
            ("editor-zoom-in", "+", lambda: self.board.zoom(self.board.area.center, 1), 45, t("拡大", "Zoom in")),
            ("fit", t("全体", "Fit board"), self.board.fit, 116, None),
            ("editor-panel", t("パネルを隠す", "Hide panel") if self._panel_open else
             t("パネルを表示", "Show panel"), self._toggle_panel, 156, None),
        ):
            width = max(width, skin.font(16, False).size(label)[0] + 18)
            skin.button(surface, key, label, (sx, nav.centery - height // 2, width, height),
                        action, tooltip=tip, text_size=16)
            sx += width + 8
        square = geometry.square_at(hover) or focus
        topology = geometry.topology
        if topology.contains(square):
            caption = square_name(square)
        elif geometry.visible_rect != geometry.rect:
            shown = geometry.visible_cells(self.board.area)
            caption = f"{square_name(shown.topleft)}–{square_name((shown.right - 1, shown.bottom - 1))}" if shown else ""
        else:
            caption = f"{topology.width} × {topology.height}"
        skin.text(surface, caption, (sx + 6, nav.centery), size=17, align="midleft",
                  color=palette.TEXT_MUTED, width=self.board.minimap_area.x - sx - 10)

    def _draw_tools(self, surface: pygame.Surface, area: pygame.Rect) -> None:
        skin = self.skin
        t = skin.language
        height = skin.control_height(min_height=42)
        y = area.y
        skin.text(surface, t("石と地形", "Stones and terrain"), (area.x, y), size=18, bold=True)
        y += skin.font(18, True).get_height() + 8
        for index, (paint, ja, en) in enumerate(_PAINTS):
            row = pygame.Rect(area.x, y + index // 2 * (height + 8), area.width, height)
            skin.button(surface, f"paint-{paint.name.lower()}", t(ja, en), distribute(row, 2)[index % 2],
                        lambda paint=paint: setattr(self, "_paint", paint), selected=self._paint is paint)
        y += 2 * (height + 8) + 14
        skin.text(surface, t("描画方式", "Drawing method"), (area.x, y), size=18, bold=True)
        y += skin.font(18, True).get_height() + 8
        for index, (mode, ja, en) in enumerate(_MODES):
            row = pygame.Rect(area.x, y + index // 2 * (height + 8), area.width, height)
            skin.button(surface, str(mode), t(ja, en), distribute(row, 2)[index % 2],
                        lambda mode=mode: setattr(self, "_mode", mode), selected=self._mode is mode)
        y += 2 * (height + 8) + 14
        skin.text(surface, t("対称配置", "Mirror strokes"), (area.x, y), size=18, bold=True)
        y += skin.font(18, True).get_height() + 8
        left, right = distribute((area.x, y, area.width, height), 2)
        skin.button(surface, "mirror-x", t("左右", "Across"), left,
                    lambda: setattr(self, "_mirror_x", not self._mirror_x), selected=self._mirror_x,
                    tooltip=t("左右対称で描く", "Mirror left to right"))
        skin.button(surface, "mirror-y", t("上下", "Vertical"), right,
                    lambda: setattr(self, "_mirror_y", not self._mirror_y), selected=self._mirror_y,
                    tooltip=t("上下対称で描く", "Mirror top to bottom"))
        y += height + 18
        skin.button(surface, "stamp", t("初期配置スタンプ", "Stamp opening"), (area.x, y, area.width, height),
                    self.draft.stamp_opening, tooltip=t("中央に初期配置の4石を置く", "Place the four opening discs in the center"))
        y += height + 10
        skin.paragraph(surface, t("ホイールで拡大 · 中ドラッグで移動 · 矢印とEnterで描画",
                                  "Wheel to zoom · Middle-drag to pan · Arrows and Enter to paint"),
                       pygame.Rect(area.x, y, area.width, max(0, area.bottom - y)), size=14)

    def _draw_settings(self, surface: pygame.Surface, area: pygame.Rect) -> None:
        skin = self.skin
        t = skin.language
        state = self.draft.state
        topology = state.position.topology
        colors = {None: t("担当色から", "Player color"), Cell.BLACK: t("黒", "Black"), Cell.WHITE: t("白", "White")}
        next_first = {None: Cell.BLACK, Cell.BLACK: Cell.WHITE, Cell.WHITE: None}
        most = state.position.victory is Victory.MOST
        y = area.y
        height = skin.control_height(min_height=42)
        turn_tip = t("「担当色から」を選ぶと、試遊では自分が担当する色から始まります。",
                     "Choose Player color to give that color the first turn in the test match.")
        for key, label, value, action in (
            ("resize", t("盤面サイズ", "Dimensions"), f"{topology.width} × {topology.height}", self._resize_dialog),
            ("player", t("試遊での担当色", "Player color in trial"), colors[state.player_color],
             lambda: self.draft.set_player_color(opponent(state.player_color))),
            ("turn", t("開始手番", "First turn"), colors[state.starting_color],
             lambda: self.draft.set_starting_color(next_first[state.starting_color])),
            ("victory", t("勝利条件", "Victory rule"), t("石が多い方", "Most discs") if most
             else t("石が少ない方", "Fewest discs"), lambda: self.draft.set_victory(Victory.LEAST if most else Victory.MOST)),
        ):
            skin.text(surface, label, (area.x, y), size=18, bold=True)
            y += skin.font(18, True).get_height() + 8
            skin.button(surface, key, value, (area.x, y, area.width, height), action,
                        tooltip=turn_tip if key == "turn" else None)
            y += height + 16

    def _draw_records(self, surface: pygame.Surface, area: pygame.Rect) -> None:
        skin = self.skin
        t = skin.language
        height = skin.control_height(size=16, min_height=38)
        y = area.y
        skin.text(surface, t("保存した盤面", "Saved boards"), (area.x, y), size=18, bold=True)
        y += skin.font(18, True).get_height() + 8
        start = self._page * _PAGE_SIZE
        records = self._records[start:start + _PAGE_SIZE]
        for record in records:
            bounds = pygame.Rect(area.x, y, area.width, 52)
            skin.button(surface, f"record-{record.record_id}", "", bounds,
                        lambda record=record: setattr(self, "_selected", record.record_id),
                        selected=record.record_id == self._selected, tooltip=record.name)
            thumb = board_thumbnail(record.state.position)
            surface.blit(thumb, thumb.get_rect(center=(bounds.x + 40, bounds.centery)))
            skin.text(surface, record.name, (bounds.x + 76, bounds.centery), size=17,
                      align="midleft", width=bounds.width - 90)
            y += bounds.height + 7
        if not records:
            skin.text(surface, t("保存した盤面はありません", "No saved boards"), (area.x, y),
                      size=16, color=palette.TEXT_MUTED)
            y += height
        if len(self._records) > _PAGE_SIZE:
            left, count, right = distribute((area.x, y, area.width, height), 3)
            skin.button(surface, "boards-prev", t("前へ", "Prev"), left,
                        lambda: setattr(self, "_page", self._page - 1), enabled=self._page > 0, text_size=16)
            skin.button(surface, "boards-next", t("次へ", "Next"), right,
                        lambda: setattr(self, "_page", self._page + 1),
                        enabled=start + _PAGE_SIZE < len(self._records), text_size=16)
            pages = (len(self._records) + _PAGE_SIZE - 1) // _PAGE_SIZE
            skin.text(surface, f"{self._page + 1} / {pages}", count.center, size=16, align="center")
            y += height + 8
        selected = next((record for record in records if record.record_id == self._selected), None)
        if records:
            left, right = distribute((area.x, y, area.width, height), 2)
            skin.button(surface, "load", t("開く", "Open"), left, lambda: self.open_saved_board(selected),
                        enabled=selected is not None, text_size=16)
            skin.button(surface, "delete", t("削除", "Delete"), right,
                        lambda: self._set_dialog(_Dialog("delete", record=selected)), enabled=selected is not None,
                        danger=True, text_size=16)
            y += height + 8
        y += 12
        skin.text(surface, t("旧EX形式", "Legacy EX text"), (area.x, y), size=18, bold=True)
        y += skin.font(18, True).get_height() + 8
        left, right = distribute((area.x, y, area.width, height), 2)
        skin.button(surface, "paste", t("貼り付け", "Paste"), left, lambda: self._report(self._import_board,
                    t("旧盤面を読み込めません。", "Could not import the EX board.")), text_size=16)
        skin.button(surface, "copy", t("コピー", "Copy"), right, lambda: self._report(self._copy_board,
                    t("盤面をコピーできません。", "Could not copy the board.")), text_size=16)
        skin.button(surface, "export", t("テキストファイルを書出", "Export text file"),
                    (area.x, y + height + 8, area.width, height),
                    lambda: self._set_dialog(_Dialog("export")), text_size=16)

    def _draw_sidebar(self, surface: pygame.Surface, sidebar: pygame.Rect) -> None:
        skin = self.skin
        t = skin.language
        area = sidebar.inflate(-32, -32)
        tab_area, content = split_layout(area, skin.control_height(size=16), vertical=True)
        tabs = (("tools", t("描画", "Tools")), ("board", t("設定", "Board")), ("files", t("ファイル", "Files")))
        for (key, label), bounds in zip(tabs, distribute(tab_area, len(tabs))):
            skin.tab(surface, f"editor-{key}", label, bounds, lambda key=key: self._set_tab(key),
                     selected=self._tab == key, text_size=15)
        if self._tab == "tools":
            self._draw_tools(surface, content)
        elif self._tab == "board":
            self._draw_settings(surface, content)
        else:
            self._draw_records(surface, content)

    def _draw_dialog(self, surface: pygame.Surface, sidebar: pygame.Rect) -> None:
        dialog = self._dialog
        skin = self.skin
        t = skin.language
        titles = {"resize": t("盤面サイズ", "Board size"), "save": t("名前付き保存", "Save named board"),
                  "delete": t("盤面を削除しますか？", "Delete this board?"),
                  "load": t("保存盤面を開きますか？", "Open saved board?"),
                  "export": t("旧EXテキストを書出", "Export EX text")}
        skin.begin_modal(("editor", dialog.kind))
        area = sidebar.inflate(-32, -32)
        skin.paragraph(surface, titles[dialog.kind], pygame.Rect(area.x, area.y + 3, area.width, 77),
                       size=24, color=palette.LIGHT_STONE)
        for index, field in enumerate(dialog.fields):
            bounds = self._dialog_field(index)
            field.draw(surface, skin, bounds, focused=dialog.focused == index)
            skin.buttons.append(Button(f"dialog-field-{index}", bounds, lambda index=index: self._set_field(index)))
        if dialog.record is not None:
            skin.paragraph(surface, dialog.record.name, pygame.Rect(area.x, area.y + 80, area.width, 78), size=17,
                           color=palette.LIGHT_STONE)
            thumb = board_thumbnail(dialog.record.state.position, (184, 112))
            surface.blit(thumb, thumb.get_rect(midtop=(area.centerx, area.y + 167)))
            if dialog.kind == "load":
                skin.paragraph(surface, t("未保存の編集は取り消し操作で復元できます。",
                                          "Undo restores the unsaved edits."),
                               pygame.Rect(area.x, area.y + 299, area.width, 68), size=16)
        if dialog.kind == "resize" and dialog.confirm_size is None:
            skin.text(surface, t("幅・高さはそれぞれ 4〜64", "4–64 squares per side"),
                      (area.x, area.y + 174), size=16, color=palette.TEXT_MUTED)
        if dialog.kind == "export":
            skin.paragraph(surface, legacy_board_format_note(skin),
                           pygame.Rect(area.x, area.y + 88, area.width, 230), size=16)
        actions = {"resize": t("適用", "Apply"), "save": t("保存", "Save"), "delete": t("削除", "Delete"),
                   "load": t("開く", "Open"), "export": t("保存", "Save file")}
        if dialog.confirm_size is not None:
            actions["resize"] = t("切り取る", "Crop")
        danger = dialog.kind == "delete" or dialog.confirm_size is not None
        height = skin.control_height(min_height=44)
        left, right = distribute((area.x, area.bottom - height, area.width, height), 2)
        skin.button(surface, "dialog-cancel", t("取消", "Cancel"), left, self._cancel_dialog)
        skin.button(surface, "dialog-confirm", actions[dialog.kind], right,
                    lambda: self._report(self._confirm_dialog), primary=not danger, danger=danger, text_size=16)
        skin.status(surface, self.notice, (area.x, left.top - 83, area.width, 77), size=15)

    def draw(self, surface: pygame.Surface, pointer: tuple[int, int] = (-1, -1), *, finish: bool = True) -> None:
        """Draw the editor and register controls for the next input frame."""
        self._pointer = pointer
        self._resize_workspace(surface.get_size())
        self.skin.begin(pointer)
        surface.fill(palette.BACKGROUND)
        self._draw_toolbar(surface)
        board, sidebar = self._panes()
        self._draw_board_panel(surface, board, pointer)
        if sidebar:
            panel(surface, sidebar)
            if self._dialog is None:
                self._draw_sidebar(surface, sidebar)
            else:
                self._draw_dialog(surface, sidebar)
        if self._dialog is None:
            area = self._workspace
            self.skin.status(surface, self.notice, (area.x, area.bottom + 7, area.width, 52))
        if finish:
            self.skin.finish(surface)
