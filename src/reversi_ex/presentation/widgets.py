"""Shared drawing and input for the desktop game's logical canvas."""

from collections.abc import Callable, Hashable
from dataclasses import dataclass

import pygame

from . import palette
from .fonts import get_font

CANVAS_SIZE = (1280, 800)
Action = Callable[[], None]
Bounds = pygame.Rect | tuple[int, int, int, int]
CONTROL_GAP = 8
PANEL_GAP = 12
CONTROL_RADIUS = 8
PANEL_RADIUS = 14
CONTROL_PADDING = 7


def split_layout(bounds: Bounds, first: int, *, gap: int = PANEL_GAP,
                 vertical: bool = False) -> tuple[pygame.Rect, pygame.Rect]:
    """Reserve a leading pane and give the rest of the available space to its neighbor."""
    area = pygame.Rect(bounds)
    length = max(0, area.height if vertical else area.width)
    gap = max(0, min(gap, length))
    first = max(0, min(first, length - gap))
    if vertical:
        return (pygame.Rect(area.x, area.y, area.width, first),
                pygame.Rect(area.x, area.y + first + gap, area.width, length - first - gap))
    return (pygame.Rect(area.x, area.y, first, area.height),
            pygame.Rect(area.x + first + gap, area.y, length - first - gap, area.height))


def distribute(bounds: Bounds, count: int, *, gap: int = CONTROL_GAP,
               vertical: bool = False) -> tuple[pygame.Rect, ...]:
    """Fit equal controls into a row or column, including any rounding pixels."""
    if count < 1:
        return ()
    area = pygame.Rect(bounds)
    length = max(0, area.height if vertical else area.width)
    gap = max(0, min(gap, length // max(1, count - 1)))
    spread = length - gap * (count - 1)
    result = []
    for index in range(count):
        start = spread * index // count
        extent = spread * (index + 1) // count - start
        offset = start + gap * index
        if vertical:
            result.append(pygame.Rect(area.x, area.y + offset, area.width, extent))
        else:
            result.append(pygame.Rect(area.x + offset, area.y, extent, area.height))
    return tuple(result)


def _prefix_width(font: pygame.font.Font, label: str, width: int, suffix: str = "") -> int:
    lower, upper = 0, len(label)
    while lower < upper:
        middle = (lower + upper + 1) // 2
        if font.size(label[:middle] + suffix)[0] <= width:
            lower = middle
        else:
            upper = middle - 1
    return lower


def _fit_label(font: pygame.font.Font, label: str, width: int | None) -> str:
    if width is None or font.size(label)[0] <= width:
        return label
    if font.size("…")[0] > width:
        return ""
    return label[:_prefix_width(font, label, width, "…")] + "…"


def _wrap(font: pygame.font.Font, label: str, width: int, lines: int) -> tuple[str, ...]:
    wrapped = []
    while label and len(wrapped) < lines:
        line, _, remainder = label.partition("\n")
        if len(wrapped) == lines - 1:
            wrapped.append(_fit_label(font, label.replace("\n", " "), width))
            break
        if font.size(line)[0] <= width:
            wrapped.append(line)
            label = remainder
            continue
        end = _prefix_width(font, line, width)
        if end == 0:
            wrapped.append(_fit_label(font, line, width))
            break
        space = line.rfind(" ", 0, end + 1)
        if space > end // 2:
            end = space
        wrapped.append(line[:end])
        label = label[end:].lstrip(" ")
    return tuple(wrapped)


@dataclass(frozen=True, slots=True)
class Viewport:
    rect: pygame.Rect
    window_rect: pygame.Rect
    canvas_size: tuple[int, int] = CANVAS_SIZE
    adaptive: bool = False

    @classmethod
    def fit(cls, size: tuple[int, int], *, window_size: tuple[int, int] | None = None) -> "Viewport":
        return cls._fit(size, window_size, CANVAS_SIZE, adaptive=False)

    @classmethod
    def responsive(cls, size: tuple[int, int], *, window_size: tuple[int, int] | None = None) -> "Viewport":
        """Use window points to choose the canvas and drawable pixels to present it."""
        width, height = window_size or size
        # A readable minimum keeps the full controls available on smaller screens.
        # Enlarged desktops get a larger layout without allocating a 4K canvas.
        scale = min(1.0, max(1, width) / 1100, max(1, height) / 800)
        canvas_size = (min(1920, round(max(1, width) / scale)), min(1080, round(max(1, height) / scale)))
        return cls._fit(size, window_size, canvas_size, adaptive=True)

    @classmethod
    def _fit(
        cls, size: tuple[int, int], window_size: tuple[int, int] | None,
        canvas_size: tuple[int, int], *, adaptive: bool,
    ) -> "Viewport":
        width, height = size
        scale = min(width / canvas_size[0], height / canvas_size[1])
        size_of = round if adaptive else int
        fitted = pygame.Rect(0, 0, max(1, size_of(canvas_size[0] * scale)), max(1, size_of(canvas_size[1] * scale)))
        fitted.center = (width // 2, height // 2)
        if window_size is None or min(size) <= 0:
            return cls(fitted, fitted.copy(), canvas_size, adaptive)
        window_width, window_height = window_size
        left, right = (round(x * window_width / width) for x in (fitted.left, fitted.right))
        top, bottom = (round(y * window_height / height) for y in (fitted.top, fitted.bottom))
        return cls(fitted, pygame.Rect(left, top, max(1, right - left), max(1, bottom - top)), canvas_size, adaptive)

    @property
    def integer_upscale(self) -> bool:
        width, height = self.canvas_size
        factor, remainder = divmod(self.rect.width, width)
        return factor > 1 and remainder == 0 and self.rect.height == height * factor

    def logical(self, point: tuple[int, int]) -> tuple[int, int]:
        x, y = point
        rect = self.window_rect
        width, height = self.canvas_size
        return (
            (x - rect.x) * width // rect.width,
            (y - rect.y) * height // rect.height,
        )

    def window_bounds(self, bounds: pygame.Rect) -> pygame.Rect:
        """Map logical controls to window points for SDL input and IME."""
        view = self.window_rect
        width, height = self.canvas_size
        return pygame.Rect(
            view.x + bounds.x * view.width // width,
            view.y + bounds.y * view.height // height,
            max(1, bounds.width * view.width // width),
            max(1, bounds.height * view.height // height),
        )


@dataclass(slots=True)
class Button:
    key: str
    rect: pygame.Rect
    action: Action


class Skin:
    def __init__(self, *, language: str = "ja", text_scale: float = 1.0) -> None:
        self.language_id = language
        self.text_scale = text_scale
        self.buttons: list[Button] = []
        self.focus: str | None = None
        self.pointer = (-1, -1)
        self._pressed_key: str | None = None
        self._press_scope: tuple[Hashable, ...] | None = None
        self._activated_key: str | None = None
        self._scope: tuple[Hashable, ...] = ()
        self._drawing_scope: tuple[Hashable, ...] = ()
        self._return_focus: dict[tuple[Hashable, ...], str | None] = {}
        self._hover_tip: tuple[str, pygame.Rect] | None = None
        self._focus_tip: tuple[str, pygame.Rect] | None = None
        self._watched_tip: tuple[str, pygame.Rect] | None = None
        self._watched_since = 0

    def language(self, japanese: str, english: str) -> str:
        return japanese if self.language_id == "ja" else english

    def font(self, size: int, bold: bool) -> pygame.font.Font:
        return get_font(round(size * self.text_scale), bold=bold)

    def control_height(self, size: int = 17, *, min_height: int = 34) -> int:
        return max(min_height, self.font(size, True).get_height() + 2 * CONTROL_PADDING)

    def begin(self, pointer: tuple[int, int]) -> None:
        self.pointer = pointer
        self._drawing_scope = ()
        self._clear_controls()

    def _clear_controls(self) -> None:
        self.buttons.clear()
        self._hover_tip = self._focus_tip = None

    def begin_modal(self, identifier: Hashable) -> None:
        self._drawing_scope += (identifier,)
        self._clear_controls()

    def finish(self, surface: pygame.Surface) -> None:
        """Resolve visible keyboard focus and overlay help once the top layer is drawn."""
        if self._drawing_scope != self._scope:
            if self._drawing_scope[:len(self._scope)] == self._scope:
                self._return_focus[self._scope] = self._activated_key or self.focus
            else:
                self.focus = self._return_focus.pop(self._drawing_scope, None)
                self._return_focus = {scope: key for scope, key in self._return_focus.items()
                                      if self._drawing_scope[:len(scope)] == scope}
                self._focus_tip = None
            self._scope = self._drawing_scope
        if (self.focus != "board" or self._scope) and not any(b.key == self.focus for b in self.buttons):
            self.focus = None
        self._activated_key = None
        self.tooltip(surface)

    def press(self, point: tuple[int, int]) -> bool:
        self._press_scope = self._scope
        button = self._at(point)
        self._pressed_key = button.key if button is not None else None
        return button is not None

    def cancel_press(self) -> None:
        self._press_scope = self._pressed_key = None

    def _at(self, point: tuple[int, int]) -> Button | None:
        return next((button for button in reversed(self.buttons) if button.rect.collidepoint(point)), None)

    def cycle_focus(self, reverse: bool, *, board: bool = False) -> None:
        keys = [button.key for button in self.buttons]
        if board and not self._scope:
            keys.append("board")
        if keys:
            if self.focus in keys:
                index = keys.index(self.focus) + (-1 if reverse else 1)
            else:
                index = -1 if reverse else 0
            self.focus = keys[index % len(keys)]

    def focus_direction(self, delta: tuple[int, int]) -> bool:
        """Move from a focused control to a nearby visible control in the given direction."""
        current = next((button for button in self.buttons if button.key == self.focus), None)
        if current is None:
            return False
        dx, dy = delta
        candidates = []
        for button in self.buttons:
            x = button.rect.centerx - current.rect.centerx
            y = button.rect.centery - current.rect.centery
            along = x * dx + y * dy
            if along > 0:
                across = abs(x * dy - y * dx)
                candidates.append((along ** 2 + 4 * across ** 2, across, along, button.key))
        if candidates:
            self.focus = min(candidates)[-1]
        return True

    def activate_focused(self) -> bool:
        for button in self.buttons:
            if button.key == self.focus:
                self._activated_key = button.key
                button.action()
                return True
        self.focus = None
        return False

    def click(self, point: tuple[int, int]) -> bool:
        button = self._at(point)
        pressed, scope = self._pressed_key, self._press_scope
        self.cancel_press()
        self.focus = None
        if scope is not None and (scope != self._scope or pressed != (button.key if button else None)):
            return pressed is not None or button is not None
        if button is None:
            return False
        self._activated_key = button.key
        button.action()
        return True

    def text(
        self, surface: pygame.Surface, label: str, point: tuple[int, int], *,
        size: int = 19, color: str = palette.LIGHT_STONE, bold: bool = False,
        align: str = "topleft", width: int | None = None,
    ) -> None:
        font = self.font(size, bold)
        label = _fit_label(font, label, width)
        if not label:
            return
        image = font.render(label, True, color)
        surface.blit(image, image.get_rect(**{align: point}))

    def paragraph(
        self, surface: pygame.Surface, label: str, rect: pygame.Rect, *,
        size: int = 17, color: str = palette.TEXT_MUTED,
    ) -> None:
        font = self.font(size, False)
        line_height = font.get_linesize() + 1
        lines = _wrap(font, label, rect.width, max(1, rect.height // line_height))
        previous_clip = surface.get_clip()
        surface.set_clip(previous_clip.clip(rect))
        for index, line in enumerate(lines):
            self.text(surface, line, (rect.x, rect.y + index * line_height), size=size, color=color, width=rect.width)
        surface.set_clip(previous_clip)

    def paragraph_height(self, label: str, width: int, *, size: int = 17) -> int:
        font = self.font(size, False)
        return len(_wrap(font, label, width, len(label) + 1)) * (font.get_linesize() + 1)

    def button(
        self, surface: pygame.Surface, key: str, label: str, bounds: Bounds,
        action: Action, *, enabled: bool = True, primary: bool = False, selected: bool = False,
        danger: bool = False, text_size: int = 17, tooltip: str | None = None, shortcut: str | None = None,
    ) -> None:
        self._control(surface, key, label, bounds, action, enabled=enabled, primary=primary,
                      selected=selected, danger=danger, text_size=text_size, tooltip=tooltip, shortcut=shortcut)

    def tab(self, surface: pygame.Surface, key: str, label: str, bounds: Bounds, action: Action, *,
            selected: bool, enabled: bool = True, text_size: int = 17, tooltip: str | None = None,
            shortcut: str | None = None) -> None:
        self._control(surface, key, label, bounds, action, enabled=enabled, selected=selected,
                      text_size=text_size, tooltip=tooltip, shortcut=shortcut, tab=True)

    def _control(
        self, surface: pygame.Surface, key: str, label: str, bounds: Bounds,
        action: Action, *, enabled: bool, selected: bool, text_size: int,
        tooltip: str | None, shortcut: str | None, primary: bool = False, danger: bool = False,
        tab: bool = False,
    ) -> None:
        rect = pygame.Rect(bounds)
        visible = rect.clip(surface.get_clip())
        if not visible:
            return
        pointed = visible.collidepoint(self.pointer)
        hover = enabled and pointed
        focus = enabled and key == self.focus
        pressed = hover and key == self._pressed_key and self._press_scope == self._drawing_scope
        if enabled:
            self.buttons.append(Button(key, visible, action))
        fill = palette.CONTROL if enabled else palette.PANEL
        stroke = palette.DANGER if danger else palette.EDGE
        color = palette.LIGHT_STONE if enabled else palette.TEXT_DIM
        if primary and enabled:
            fill = palette.ACCENT_PRESSED if pressed else palette.ACCENT if hover else palette.ACCENT_SOFT
            color = palette.BACKGROUND
        elif pressed:
            fill = palette.BACKGROUND
        elif enabled and (hover or selected):
            fill = palette.CONTROL_HOVER
        pygame.draw.rect(surface, fill, rect, border_radius=CONTROL_RADIUS)
        pygame.draw.rect(surface, stroke if enabled else palette.SEPARATOR, rect,
                         width=2 if pressed else 1, border_radius=CONTROL_RADIUS)
        if danger and enabled and rect.width >= 28 and rect.height >= 24:
            x, y = rect.right - 5, rect.top + 5
            pygame.draw.polygon(surface, palette.DANGER, ((x, y), (x - 7, y), (x, y + 7)))
        elif not enabled and rect.width >= 28 and rect.height >= 24:
            y = rect.bottom - 3
            for x in (rect.centerx - 8, rect.centerx, rect.centerx + 8):
                pygame.draw.line(surface, palette.BORDER, (x - 2, y), (x + 2, y))
        if selected and enabled:
            marker_width = rect.width - 16 if tab else min(22, rect.width - 12)
            if marker_width > 0:
                y = rect.bottom - (2 if tab else 4)
                pygame.draw.line(surface, palette.ACCENT, (rect.centerx - marker_width // 2, y),
                                 (rect.centerx + marker_width // 2, y), width=3)
        if focus:
            pygame.draw.rect(surface, palette.FOCUS, rect.inflate(-4, -4), width=2, border_radius=6)
        elif hover and not pressed and rect.width > 16:
            pygame.draw.line(surface, stroke if primary else palette.ACCENT, (rect.left + 8, rect.top + 1),
                             (rect.right - 8, rect.top + 1))

        font = self.font(text_size, primary)
        text_area = rect.inflate(-2 * CONTROL_PADDING, -4)
        line_height = font.get_linesize()
        lines = _wrap(font, label, text_area.width, max(1, text_area.height // line_height))
        text_top = rect.centery - len(lines) * line_height // 2 + int(pressed)
        previous_clip = surface.get_clip()
        surface.set_clip(previous_clip.clip(text_area))
        for index, line in enumerate(lines):
            self.text(surface, line, (rect.centerx, text_top + index * line_height), size=text_size,
                      color=color, bold=primary, align="midtop")
        surface.set_clip(previous_clip)

        truncated = not any(lines) or (lines[-1].endswith("…") and not label.endswith("…"))
        if text_area.height < font.get_height():
            truncated = True
        tip = tooltip or (label if truncated or shortcut else None)
        if tip and shortcut:
            tip = f"{tip}  ·  {shortcut}"
        if tip and pointed:
            self._hover_tip = tip, visible
        if tip and focus:
            self._focus_tip = tip, visible

    def tooltip(self, surface: pygame.Surface) -> None:
        now = pygame.time.get_ticks()
        if self._hover_tip != self._watched_tip:
            self._watched_tip, self._watched_since = self._hover_tip, now
        tip = self._hover_tip if now - self._watched_since >= 450 else None
        tip = self._focus_tip or tip
        if tip is None:
            return
        label, anchor = tip
        font = self.font(15, False)
        width = min(font.size(label)[0] + 20, 460, surface.get_width() - 24)
        lines = _wrap(font, label, width - 20, 3)
        box = pygame.Rect(anchor.left, anchor.bottom + 7, width, len(lines) * (font.get_linesize() + 1) + 12)
        if box.bottom > surface.get_height() - 8:
            box.bottom = anchor.top - 7
        box.clamp_ip(surface.get_rect().inflate(-16, -16))
        panel(surface, box, color=palette.BACKGROUND)
        self.paragraph(surface, label, box.inflate(-20, -12), size=15, color=palette.LIGHT_STONE)

    def status(self, surface: pygame.Surface, label: str, bounds: Bounds, *, size: int = 15) -> None:
        rect = pygame.Rect(bounds)
        if not label or rect.width <= 16:
            return
        pygame.draw.line(surface, palette.NOTICE, (rect.x + 2, rect.y + 4), (rect.x + 2, rect.bottom - 4), width=3)
        self.paragraph(surface, label, pygame.Rect(rect.x + 12, rect.y, rect.width - 12, rect.height),
                       size=size, color=palette.NOTICE)


def panel(surface: pygame.Surface, bounds: Bounds, *, color: str = palette.PANEL) -> None:
    pygame.draw.rect(surface, color, bounds, border_radius=PANEL_RADIUS)
    pygame.draw.rect(surface, palette.SEPARATOR, bounds, width=1, border_radius=PANEL_RADIUS)


def dialog_panel(surface: pygame.Surface, skin: Skin, bounds: Bounds, *, identifier: Hashable | None = None) -> None:
    skin.begin_modal(tuple(bounds) if identifier is None else identifier)
    shade = pygame.Surface(surface.get_size(), pygame.SRCALPHA)
    shade.fill((5, 11, 21, 179))
    surface.blit(shade, (0, 0))
    panel(surface, bounds)
