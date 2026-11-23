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
from .widgets import Button, Skin, Viewport, panel

_RIGHT = (948, 134, 292, 594)
_BOARD = (284, 152, 644, 560)
_PAGE_SIZE = 3
_ARROWS = {pygame.K_LEFT: (-1, 0), pygame.K_RIGHT: (1, 0), pygame.K_UP: (0, -1), pygame.K_DOWN: (0, 1)}
_PAINTS = (
    (Cell.BLACK, "黒石", "Black stone"), (Cell.WHITE, "白石", "White stone"),
    (Cell.WALL, "壁", "Wall"), (Cell.EMPTY, "消去", "Erase"),
)
_MODES = (
    (PaintMode.BRUSH, "ブラシ", "Brush"), (PaintMode.LINE, "直線", "Line"),
    (PaintMode.RECTANGLE, "矩形の枠", "Rectangle outline"), (PaintMode.FILL, "塗りつぶし", "Fill"),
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
    kind: Literal["resize", "save", "delete", "export"]
    fields: tuple[EditorField, ...] = ()
    focused: int | None = None
    record: BoardRecord | None = None
    confirm_size: tuple[int, int] | None = None

    def field_rect(self, index: int) -> pygame.Rect:
        if self.kind == "resize":
            return pygame.Rect(964 + 132 * index, 239, 112, 38)
        return pygame.Rect(964, 239, 260, 38)

    def size(self) -> tuple[int, int] | None:
        if self.kind == "resize" and all(field.text for field in self.fields):
            return int(self.fields[0].text), int(self.fields[1].text)
        return None


class EditorScreen:
    """Render and operate a draft on the shared 1280×800 logical canvas.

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
        self.board = EditorBoard(draft, pygame.Rect(_BOARD))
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
        self.notice = self.skin.language("旧盤面を読み込みました。", "Imported an EX board.")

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
            position_text_input(dialog.field_rect(index), self._viewport)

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
            self._selected = self._loaded.record_id
        else:
            removed_id = dialog.record.record_id
            self.library.delete(removed_id)
            if self._loaded is not None and self._loaded.record_id == removed_id:
                self._loaded = None
            self._selected = None
        self._set_dialog(None)
        self._refresh()
        if dialog.kind == "save":
            self._page = next((index // _PAGE_SIZE for index, record in enumerate(self._records)
                               if record.record_id == self._selected), self._page)

    def _press_board(self, square: Coordinate, *, keyboard: bool = False) -> None:
        self.skin.focus = None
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
        return self._pressed_control is not None

    def _release_control(self, point: tuple[int, int]) -> bool:
        pressed, self._pressed_control = self._pressed_control, None
        if pressed is None:
            return False
        if any(button.key == pressed and button.rect.collidepoint(point) for button in self.skin.buttons):
            self.skin.click(point)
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
            self.skin.cycle_focus(bool(mods & pygame.KMOD_SHIFT))
            return True
        if event.key in _ARROWS:
            self.skin.focus = None
            topology = self.draft.position.topology
            x, y = self._focus or (topology.width // 2, topology.height // 2)
            dx, dy = _ARROWS[event.key]
            self._focus = (max(0, min(x + dx, topology.width - 1)), max(0, min(y + dy, topology.height - 1)))
            self.board.reveal(self._focus)
            return True
        if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if not self.skin.activate_focused() and self.draft.position.topology.contains(self._focus):
                self._press_board(self._focus, keyboard=True)
            return True
        return False

    def _dialog_event(self, event: pygame.event.Event, point: tuple[int, int]) -> bool:
        dialog = self._dialog
        field = dialog.fields[dialog.focused] if dialog.focused is not None else None
        if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            self._press_control(point)
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            if field is not None and field.composition and self._pressed_control != "dialog-cancel":
                self._pressed_control = None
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
                target = (keys.index(self.skin.focus) + step) % len(keys)
                self.skin.focus = keys[target]
                self._set_field(target if target < len(dialog.fields) else None)
            elif field is not None:
                before = field.text
                try:
                    field.key(event)
                except pygame.error as exc:
                    self.notice = str(exc)
                if field.text != before:
                    dialog.confirm_size = None
        return True

    def handle_event(self, event: pygame.event.Event, viewport: Viewport | None = None) -> bool:
        """Consume editor input. Mouse positions are logical if no viewport is supplied."""
        if self.draft.in_trial:
            return False
        if viewport != self._viewport and self._dialog is not None and self._dialog.focused is not None:
            position_text_input(self._dialog.field_rect(self._dialog.focused), viewport)
        self._viewport = viewport
        point = self._pointer
        if hasattr(event, "pos"):
            point = viewport.logical(event.pos) if viewport is not None else event.pos
            self._pointer = point
        if event.type == pygame.WINDOWFOCUSLOST:
            self.draft.cancel_stroke()
            self._stroke_point = None
            self._pressed_control = None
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

    def _draw_tools(self, surface: pygame.Surface) -> None:
        skin = self.skin
        t = skin.language
        panel(surface, (40, 134, 224, 594))
        for index, (paint, ja, en) in enumerate(_PAINTS):
            skin.button(surface, f"paint-{paint.name.lower()}", t(ja, en), (56, 153 + index * 41, 192, 35),
                        lambda paint=paint: setattr(self, "_paint", paint), selected=self._paint is paint)
        for index, (mode, ja, en) in enumerate(_MODES):
            skin.button(surface, str(mode), t(ja, en), (56, 330 + index * 37, 192, 32),
                        lambda mode=mode: setattr(self, "_mode", mode), selected=self._mode is mode)
        skin.button(surface, "mirror-x", t("左右対称", "Mirror left/right"), (56, 491, 192, 32),
                    lambda: setattr(self, "_mirror_x", not self._mirror_x), selected=self._mirror_x)
        skin.button(surface, "mirror-y", t("上下対称", "Mirror top/bottom"), (56, 528, 192, 32),
                    lambda: setattr(self, "_mirror_y", not self._mirror_y), selected=self._mirror_y)
        skin.button(surface, "stamp", t("初期配置スタンプ", "Opening stamp"), (56, 582, 192, 34), self.draft.stamp_opening)
        skin.button(surface, "fit", t("盤面全体", "Fit board"), (56, 622, 192, 34), self.board.fit)
        skin.paragraph(surface, t("ホイールで拡大 · 中ドラッグで移動 · 矢印とEnterで描画",
                                  "Wheel to zoom · Middle-drag to pan · Arrows and Enter to paint"),
                       pygame.Rect(56, 665, 192, 55), size=14)

    def _draw_records(self, surface: pygame.Surface) -> None:
        skin = self.skin
        t = skin.language
        skin.text(surface, t("保存した盤面", "Saved boards"), (964, 409), size=19, bold=True)
        start = self._page * _PAGE_SIZE
        for index, record in enumerate(self._records[start:start + _PAGE_SIZE]):
            bounds = pygame.Rect(964, 438 + index * 51, 260, 47)
            skin.button(surface, f"record-{record.record_id}", "", tuple(bounds),
                        lambda record=record: setattr(self, "_selected", record.record_id),
                        selected=record.record_id == self._selected)
            thumb = board_thumbnail(record.state.position)
            surface.blit(thumb, thumb.get_rect(center=(bounds.x + 38, bounds.centery)))
            skin.text(surface, record.name, (bounds.x + 77, bounds.centery), size=17, align="midleft", width=175)
        selected = next((record for record in self._records if record.record_id == self._selected), None)
        skin.button(surface, "boards-prev", t("前へ", "Previous"), (964, 593, 126, 31),
                    lambda: setattr(self, "_page", self._page - 1), enabled=self._page > 0)
        skin.button(surface, "boards-next", t("次へ", "Next"), (1098, 593, 126, 31),
                    lambda: setattr(self, "_page", self._page + 1), enabled=start + _PAGE_SIZE < len(self._records))
        skin.button(surface, "save", t("名前付き保存", "Save named board"), (964, 635, 260, 35), self._save_dialog)
        skin.button(surface, "load", t("開く", "Open"), (964, 679, 126, 34),
                    lambda: self._report(lambda: self._load(selected), t("盤面を開けません。", "Could not open the board.")),
                    enabled=selected is not None)
        skin.button(surface, "delete", t("削除", "Delete"), (1098, 679, 126, 34),
                    lambda: self._set_dialog(_Dialog("delete", record=selected)), enabled=selected is not None)

    def _draw_sidebar(self, surface: pygame.Surface) -> None:
        skin = self.skin
        t = skin.language
        state = self.draft.state
        topology = state.position.topology
        first = {None: t("担当色から", "Player"), Cell.BLACK: t("黒", "Black"), Cell.WHITE: t("白", "White")}
        next_first = {None: Cell.BLACK, Cell.BLACK: Cell.WHITE, Cell.WHITE: None}
        most = state.position.victory is Victory.MOST
        skin.button(surface, "resize", t(f"サイズ {topology.width}×{topology.height}", f"Size {topology.width}×{topology.height}"),
                    (964, 153, 260, 35), self._resize_dialog)
        skin.button(surface, "player", t(f"担当 {first[state.player_color]}", f"Player seat · {first[state.player_color]}"),
                    (964, 197, 260, 35), lambda: self.draft.set_player_color(opponent(state.player_color)))
        skin.button(surface, "turn", t(f"先手 {first[state.starting_color]}", f"First turn · {first[state.starting_color]}"),
                    (964, 241, 260, 35), lambda: self.draft.set_starting_color(next_first[state.starting_color]))
        skin.button(surface, "victory", t("多い方が勝ち", "Most discs wins") if most else t("少ない方が勝ち", "Fewest discs wins"),
                    (964, 285, 260, 35), lambda: self.draft.set_victory(Victory.LEAST if most else Victory.MOST))
        skin.button(surface, "paste", t("旧盤面を貼付", "Paste EX board"), (964, 331, 126, 35),
                    lambda: self._report(self._import_board, t("旧盤面を読み込めません。", "Could not import the EX board.")))
        skin.button(surface, "copy", t("盤面をコピー", "Copy EX board"), (1098, 331, 126, 35),
                    lambda: self._report(self._copy_board, t("盤面をコピーできません。", "Could not copy the board.")))
        skin.button(surface, "export", t("旧EXテキストを書出", "Export EX text"), (964, 373, 260, 29),
                    lambda: self._set_dialog(_Dialog("export")))
        self._draw_records(surface)

    def _draw_dialog(self, surface: pygame.Surface) -> None:
        dialog = self._dialog
        skin = self.skin
        t = skin.language
        titles = {"resize": t("盤面サイズ", "Board size"), "save": t("名前付き保存", "Save named board"),
                  "delete": t("盤面を削除しますか？", "Delete this board?"),
                  "export": t("旧EXテキストを書出", "Export EX text")}
        skin.buttons.clear()
        skin.text(surface, titles[dialog.kind], (964, 158), size=22, bold=True)
        for index, field in enumerate(dialog.fields):
            bounds = dialog.field_rect(index)
            field.draw(surface, skin, bounds, focused=dialog.focused == index)
            skin.buttons.append(Button(f"dialog-field-{index}", bounds, lambda index=index: self._set_field(index)))
        if dialog.record is not None:
            skin.text(surface, dialog.record.name, (964, 217), width=260)
            thumb = board_thumbnail(dialog.record.state.position, (168, 112))
            surface.blit(thumb, thumb.get_rect(center=(1094, 303)))
        if dialog.kind == "export":
            skin.paragraph(surface, legacy_board_format_note(skin), pygame.Rect(964, 211, 260, 166), size=16)
        actions = {"resize": t("適用", "Apply"), "save": t("保存", "Save"), "delete": t("削除", "Delete"),
                   "export": t("テキストを保存", "Save text file")}
        if dialog.confirm_size is not None:
            actions["resize"] = t("切り取って適用", "Crop and apply")
        skin.button(surface, "dialog-confirm", actions[dialog.kind], (964, 388, 260, 38),
                    lambda: self._report(self._confirm_dialog), primary=True)
        skin.button(surface, "dialog-cancel", t("取消", "Cancel"), (964, 437, 260, 37), self._cancel_dialog)

    def draw(self, surface: pygame.Surface, pointer: tuple[int, int] = (-1, -1)) -> None:
        """Draw the editor and register controls for the next input frame."""
        skin = self.skin
        t = skin.language
        self._pointer = pointer
        skin.begin(pointer)
        surface.fill(palette.BACKGROUND)
        skin.text(surface, t("盤面作成", "Board editor"), (40, 33), size=37, bold=True)
        if self.draft.dirty:
            skin.text(surface, t("未保存の変更", "Unsaved changes"), (44, 88), size=17, color=palette.TEXT_MUTED)
        if self.on_study is not None:
            skin.button(surface, "new-study", t("この盤面を研究", "Study this board"), (460, 43, 195, 42),
                        lambda: self._report(lambda: self.on_study(self.draft.state)))
        skin.button(surface, "undo", t("元に戻す", "Undo"), (665, 43, 110, 42), self.draft.undo, enabled=self.draft.can_undo)
        skin.button(surface, "redo", t("やり直す", "Redo"), (785, 43, 110, 42), self.draft.redo, enabled=self.draft.can_redo)
        skin.button(surface, "try", t("試す", "Play test"), (905, 43, 157, 42), lambda: self._report(self._play), primary=True)
        skin.button(surface, "exit", t("戻る", "Back"), (1072, 43, 168, 42), self.on_exit)
        self._draw_tools(surface)
        panel(surface, (276, 134, 660, 594), color=palette.PANEL)
        preview = self._dialog.size() if self._dialog is not None else None
        if preview is not None and min(preview) < 4:
            preview = None
        focus = self._focus if self.skin.focus is None and self._dialog is None else None
        self.board.draw(surface, pointer, self._paint, focus, preview)
        square = self.board.square_at(pointer) or self._focus
        if square is not None and self.draft.position.topology.contains(square):
            skin.text(surface, square_name(square), (922, 100), size=16, align="topright", color=palette.TEXT_MUTED)
        panel(surface, _RIGHT)
        if self._dialog is None:
            self._draw_sidebar(surface)
        else:
            self._draw_dialog(surface)
        if self.notice:
            skin.paragraph(surface, self.notice, pygame.Rect(42, 744, 1198, 44), size=16)
