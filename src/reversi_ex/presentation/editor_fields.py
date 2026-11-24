"""Single-line editor fields with SDL text input and IME composition."""

from dataclasses import dataclass, field

import pygame

from . import palette
from .widgets import CANVAS_SIZE, Skin, Viewport


def position_text_input(bounds: pygame.Rect, viewport: Viewport | None) -> None:
    if viewport is not None:
        view = viewport.window_rect
        bounds = pygame.Rect(
            view.x + bounds.x * view.width // CANVAS_SIZE[0],
            view.y + bounds.y * view.height // CANVAS_SIZE[1],
            max(1, bounds.width * view.width // CANVAS_SIZE[0]),
            max(1, bounds.height * view.height // CANVAS_SIZE[1]),
        )
    pygame.key.set_text_input_rect(bounds)


@dataclass(slots=True)
class EditorField:
    label: str
    limit: int | None
    text: str = ""
    numeric: bool = False
    composition: str = ""
    cursor: int = field(init=False)
    selected: bool = True
    multiline: bool = False

    def __post_init__(self) -> None:
        self.cursor = len(self.text)

    def insert(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if self.numeric:
            filtered = "".join(char for char in text if char in "0123456789")
        else:
            filtered = "".join(char for char in text if char.isprintable() or (self.multiline and char == "\n"))
        if not filtered:
            return
        before = self.text[:self.cursor] if not self.selected else ""
        after = self.text[self.cursor:] if not self.selected else ""
        available = None if self.limit is None else max(0, self.limit - len(before) - len(after))
        inserted = filtered[:available]
        self.text = before + inserted + after
        self.cursor = len(before) + len(inserted)
        self.selected = False

    def key(self, event: pygame.event.Event) -> None:
        if self.composition:
            return
        key = event.key
        if getattr(event, "mod", 0) & pygame.KMOD_CTRL:
            if key == pygame.K_a:
                self.selected = True
            elif key == pygame.K_v:
                self.insert(pygame.scrap.get_text())
            return
        if key in (pygame.K_BACKSPACE, pygame.K_DELETE):
            if self.selected:
                self.text, self.cursor = "", 0
            elif key == pygame.K_BACKSPACE and self.cursor:
                self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
                self.cursor -= 1
            elif key == pygame.K_DELETE:
                self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
        elif key in (pygame.K_LEFT, pygame.K_RIGHT, pygame.K_HOME, pygame.K_END):
            if key == pygame.K_HOME or (self.selected and key == pygame.K_LEFT):
                self.cursor = 0
            elif key == pygame.K_END or (self.selected and key == pygame.K_RIGHT):
                self.cursor = len(self.text)
            elif key == pygame.K_LEFT:
                self.cursor = max(0, self.cursor - 1)
            else:
                self.cursor = min(len(self.text), self.cursor + 1)
        else:
            return
        self.selected = False

    def draw(self, surface: pygame.Surface, skin: Skin, bounds: pygame.Rect, *, focused: bool) -> None:
        if self.label:
            label_y = bounds.y - skin.font(15, False).get_height() - 3
            skin.text(surface, self.label, (bounds.x, label_y), size=15, color=palette.TEXT_MUTED)
        pygame.draw.rect(surface, palette.CONTROL_HOVER if focused and self.selected else palette.CONTROL,
                         bounds, border_radius=6)
        pygame.draw.rect(surface, palette.ACCENT if focused else palette.EDGE, bounds,
                         width=2 if focused else 1, border_radius=6)
        left = self.text[:self.cursor].replace("\n", " ")
        right = self.text[self.cursor:].replace("\n", " ")
        composition = self.composition if focused else ""
        if composition and self.selected:
            left = right = ""
        font = skin.font(17, False)
        while left and font.size(left + composition)[0] > bounds.width - 18:
            left = left[1:]
        while composition and font.size(composition)[0] > bounds.width - 18:
            composition = composition[1:]
        point = bounds.x + 8, bounds.centery
        previous_clip = surface.get_clip()
        surface.set_clip(previous_clip.clip(bounds.inflate(-8, -2)))
        skin.text(surface, left, point, size=17, align="midleft")
        x = point[0] + font.size(left)[0]
        if composition:
            skin.text(surface, composition, (x, point[1]), size=17, align="midleft", color=palette.ACCENT)
            x += font.size(composition)[0]
        if focused and (composition or not self.selected):
            pygame.draw.line(surface, palette.ACCENT, (x, bounds.y + 6), (x, bounds.bottom - 6))
        skin.text(surface, right, (x + 1, point[1]), size=17, align="midleft")
        surface.set_clip(previous_clip)
