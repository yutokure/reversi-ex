"""Shared drawing and input for the desktop game's logical canvas."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import pygame

from . import palette

CANVAS_SIZE = (1280, 800)
Action = Callable[[], None]


@dataclass(frozen=True, slots=True)
class Viewport:
    rect: pygame.Rect

    @classmethod
    def fit(cls, size: tuple[int, int]) -> "Viewport":
        width, height = size
        scale = min(width / CANVAS_SIZE[0], height / CANVAS_SIZE[1])
        fitted = pygame.Rect(0, 0, max(1, int(CANVAS_SIZE[0] * scale)), max(1, int(CANVAS_SIZE[1] * scale)))
        fitted.center = (width // 2, height // 2)
        return cls(fitted)

    def logical(self, point: tuple[int, int]) -> tuple[int, int]:
        x, y = point
        return (
            (x - self.rect.x) * CANVAS_SIZE[0] // self.rect.width,
            (y - self.rect.y) * CANVAS_SIZE[1] // self.rect.height,
        )


@dataclass(slots=True)
class Button:
    key: str
    rect: pygame.Rect
    action: Action


class Skin:
    def __init__(self) -> None:
        self.font_path = pygame.font.match_font(("meiryo", "yugothic", "msgothic", "notosanscjkjp"))
        self.buttons: list[Button] = []
        self.focus: str | None = None
        self.pointer = (-1, -1)

    def language(self, japanese: str, english: str) -> str:
        return japanese if self.font_path else english

    @lru_cache(maxsize=12)
    def font(self, size: int, bold: bool) -> pygame.font.Font:
        font = pygame.font.Font(self.font_path, size)
        font.bold = bold
        return font

    def begin(self, pointer: tuple[int, int]) -> None:
        self.pointer = pointer
        self.buttons.clear()

    def cycle_focus(self, reverse: bool) -> None:
        keys = [button.key for button in self.buttons]
        if keys:
            if self.focus in keys:
                index = keys.index(self.focus) + (-1 if reverse else 1)
            else:
                index = -1 if reverse else 0
            self.focus = keys[index % len(keys)]

    def activate_focused(self) -> bool:
        for button in self.buttons:
            if button.key == self.focus:
                button.action()
                return True
        self.focus = None
        return False

    def click(self, point: tuple[int, int]) -> bool:
        self.focus = None
        for button in reversed(self.buttons):
            if button.rect.collidepoint(point):
                button.action()
                return True
        return False

    def text(
        self, surface: pygame.Surface, label: str, point: tuple[int, int], *,
        size: int = 19, color: str = palette.LIGHT_STONE, bold: bool = False,
        align: str = "topleft", width: int | None = None,
    ) -> None:
        font = self.font(size, bold)
        if width is not None and font.size(label)[0] > width:
            end = len(label)
            while end > 0 and font.size(label[:end] + "…")[0] > width:
                end -= 1
            label = label[:end] + "…"
        image = font.render(label, True, color)
        surface.blit(image, image.get_rect(**{align: point}))

    def paragraph(
        self, surface: pygame.Surface, label: str, rect: pygame.Rect, *,
        size: int = 17, color: str = palette.TEXT_MUTED,
    ) -> None:
        font = self.font(size, False)
        line_height = font.get_linesize() + 1
        limit = max(1, rect.height // line_height)
        lines = []
        while label and len(lines) < limit - 1:
            if font.size(label)[0] <= rect.width:
                break
            end = 1
            while end < len(label) and font.size(label[:end + 1])[0] <= rect.width:
                end += 1
            space = label.rfind(" ", 0, end)
            if space > end // 2:
                end = space
            lines.append(label[:end])
            label = label[end:].lstrip()
        if label:
            lines.append(label)
        for index, line in enumerate(lines):
            self.text(surface, line, (rect.x, rect.y + index * line_height), size=size, color=color, width=rect.width)

    def button(
        self, surface: pygame.Surface, key: str, label: str, bounds: tuple[int, int, int, int],
        action: Action, *, enabled: bool = True, primary: bool = False, selected: bool = False,
    ) -> None:
        rect = pygame.Rect(bounds)
        hover = enabled and rect.collidepoint(self.pointer)
        focus = enabled and key == self.focus
        if enabled:
            self.buttons.append(Button(key, rect, action))
        fill = palette.CONTROL if enabled else palette.PANEL
        stroke = palette.EDGE if enabled else palette.SEPARATOR
        color = palette.LIGHT_STONE if enabled else palette.TEXT_DIM
        if primary and enabled:
            fill = palette.ACCENT if hover else palette.ACCENT_SOFT
            color = palette.BACKGROUND
        elif hover or selected:
            fill = palette.CONTROL_HOVER
        if focus or selected:
            stroke = palette.ACCENT
        pygame.draw.rect(surface, fill, rect, border_radius=8)
        pygame.draw.rect(surface, stroke, rect, width=2 if focus else 1, border_radius=8)
        self.text(surface, label, rect.center, size=17, color=color, bold=primary, align="center", width=rect.width - 12)


def panel(surface: pygame.Surface, bounds: tuple[int, int, int, int], *, color: str = palette.PANEL) -> None:
    pygame.draw.rect(surface, color, bounds, border_radius=14)
    pygame.draw.rect(surface, palette.SEPARATOR, bounds, width=1, border_radius=14)
