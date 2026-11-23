"""Play short synthesized stone sounds from confirmed move events."""

from array import array
from io import BytesIO
from math import exp, sin, tau
from sys import byteorder
import wave

import pygame

from reversi_ex.application.match import MoveApplied
from reversi_ex.storage.view_preferences import ViewPreferences


_SAMPLE_RATE = 44_100


def _stone_wave(*, flip: bool) -> BytesIO:
    # The flip cluster is one clip with two quieter contacts, even on large boards.
    contacts = ((0.0, 780, 0.10), (0.017, 970, 0.07)) if flip else ((0.0, 480, 0.24),)
    duration = 0.052 if flip else 0.040
    samples = array("h")
    for frame in range(round(_SAMPLE_RATE * duration)):
        time = frame / _SAMPLE_RATE
        sample = 0.0
        for onset, frequency, strength in contacts:
            age = time - onset
            if age >= 0:
                envelope = min(1, age / 0.0009) * exp(-age / 0.006)
                body = sin(tau * frequency * age) + 0.33 * sin(tau * frequency * 2.37 * age)
                sample += strength * envelope * body
        tail = min(1, (duration - time) / 0.004)
        samples.append(round(32767 * sample * tail))
    if byteorder != "little":
        samples.byteswap()
    stream = BytesIO()
    with wave.open(stream, "wb") as output:
        output.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())
    stream.seek(0)
    return stream


class FeedbackController:
    """Own at most two cues per move. The screen owns animation tokens and lifetime."""

    def __init__(self, volume: float = ViewPreferences().volume) -> None:
        self._sounds: tuple[pygame.mixer.Sound, pygame.mixer.Sound] | None = None
        self._format: tuple[int, int, int] | None = None
        self._init_failed = False
        self._last_move: tuple[str, int] | None = None
        self._flip_at: int | None = None
        self.set_volume(volume)

    def prepare(self) -> None:
        """Optionally warm up the device and clips during screen initialization."""
        if self._volume > 0:
            self._prepare_sounds()

    def set_volume(self, volume: float) -> None:
        if type(volume) not in (int, float) or not 0 <= volume <= 1:
            raise ValueError("volume must be between 0 and 1.")
        self._volume = volume
        if volume == 0:
            self.clear()
        elif self._sounds is not None:
            for sound in self._sounds:
                sound.set_volume(volume)

    def _prepare_sounds(self) -> tuple[pygame.mixer.Sound, pygame.mixer.Sound] | None:
        mixer_format = pygame.mixer.get_init()
        try:
            if mixer_format is None and not self._init_failed:
                pygame.mixer.init()
                mixer_format = pygame.mixer.get_init()
            if mixer_format is None:
                return None
            if self._sounds is None or mixer_format != self._format:
                self._sounds = (
                    pygame.mixer.Sound(file=_stone_wave(flip=False)),
                    pygame.mixer.Sound(file=_stone_wave(flip=True)),
                )
                self._format = mixer_format
                self.set_volume(self._volume)
        except pygame.error:
            self._init_failed = True
            self._sounds = None
        return self._sounds

    def start_move(self, event: MoveApplied, now_ms: int, *, flip_delay_ms: int = 0) -> None:
        """Start a confirmed live move. Use the animation placement time for the flip cue."""
        if self._last_move is not None:
            match_id, sequence = self._last_move
            if event.match_id == match_id and event.sequence <= sequence:
                return
        self._last_move = (event.match_id, event.sequence)
        self.clear()
        if self._volume == 0:
            return
        sounds = self._prepare_sounds()
        if sounds is None:
            return
        sounds[0].play()
        if event.move.captures:
            self._flip_at = now_ms + max(0, flip_delay_ms)
            self.update(now_ms)

    def update(self, now_ms: int) -> None:
        if self._flip_at is not None and now_ms >= self._flip_at:
            self._flip_at = None
            if self._sounds is not None and pygame.mixer.get_init() is not None:
                self._sounds[1].play()

    def clear(self, *, reset_move: bool = False) -> None:
        """Drop the pending sound. Reset move tracking when replacing or loading a session."""
        self._flip_at = None
        if reset_move:
            self._last_move = None
        if self._sounds is not None and pygame.mixer.get_init() is not None:
            for sound in self._sounds:
                sound.stop()
