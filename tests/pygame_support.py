"""Pygame setup shared by the desktop tests."""

import pygame

from tests.env_support import temporary_env


def init_dummy_display() -> None:
    with temporary_env("SDL_VIDEODRIVER", "dummy"):
        pygame.display.init()
