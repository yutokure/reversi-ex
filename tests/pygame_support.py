"""Pygame setup shared by the desktop tests."""

import os

import pygame


def init_dummy_display() -> None:
    key = "SDL_VIDEODRIVER"
    previous_driver = os.environ.get(key)
    os.environ[key] = "dummy"
    try:
        pygame.display.init()
    finally:
        # Restoring the whole environment can drop empty inherited values on Windows.
        if previous_driver is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous_driver
