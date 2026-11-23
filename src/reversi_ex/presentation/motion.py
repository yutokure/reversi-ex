"""Time the visual feedback for a move that has already been committed."""

from dataclasses import dataclass

from reversi_ex.application.match import MoveApplied
from reversi_ex.domain import BoardTopology, Coordinate
from reversi_ex.storage.view_preferences import MotionMode


_MAX_STAGGER_STEPS = 6


@dataclass(frozen=True, slots=True)
class MoveAnimation:
    event: MoveApplied
    opened_ms: int
    placement_ms: int = 120
    flip_ms: int = 200
    stagger_ms: int = 18
    reduced: bool = False

    def delay(self, coordinate: Coordinate) -> int:
        x, y = self.event.move.coordinate
        distance = max(abs(coordinate[0] - x), abs(coordinate[1] - y))
        return min(_MAX_STAGGER_STEPS, max(0, distance - 1)) * self.stagger_ms

    @property
    def duration_ms(self) -> int:
        longest_ray = max((len(capture.indices) for capture in self.event.move.captures), default=0)
        if longest_ray == 0:
            return self.placement_ms
        delay = min(_MAX_STAGGER_STEPS, longest_ray - 1) * self.stagger_ms
        return self.placement_ms + self.flip_ms + delay

    def finished(self, now_ms: int, topology: BoardTopology) -> bool:
        """Keep the board renderer's signature. Capture lengths give the last delay."""
        return now_ms - self.opened_ms >= self.duration_ms


def make_move_animation(
    event: MoveApplied, now_ms: int, mode: MotionMode = MotionMode.NORMAL, *,
    reduce_motion: bool = False, research: bool = False,
) -> MoveAnimation | None:
    """In study, use for a single forward move. Snap to the target on jumps or rewind."""
    mode = MotionMode(mode)
    if mode is MotionMode.NONE:
        return None
    if reduce_motion or mode is MotionMode.REDUCED:
        flip_ms = 45 if research else 80
        if mode is MotionMode.FAST:
            flip_ms = 30 if research else 55
        return MoveAnimation(event, now_ms, placement_ms=0, flip_ms=flip_ms, stagger_ms=0, reduced=True)
    if research:
        if mode is MotionMode.FAST:
            return MoveAnimation(event, now_ms, placement_ms=25, flip_ms=55, stagger_ms=0)
        return MoveAnimation(event, now_ms, placement_ms=40, flip_ms=85, stagger_ms=4)
    if mode is MotionMode.FAST:
        return MoveAnimation(event, now_ms, placement_ms=65, flip_ms=100, stagger_ms=8)
    return MoveAnimation(event, now_ms)
