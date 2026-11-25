"""Time a two-AI spectator window using the ordinary update, draw and worker paths."""

import argparse
from collections import defaultdict
import json
from math import ceil
import os
from pathlib import Path
from runpy import run_path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, sleep, thread_time

import pygame

from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import Mode
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import Viewport


class ObservedRuntime(SearchRuntime):
    def __init__(self):
        self.submitted = {}
        self.observations = []
        super().__init__()

    def submit(self, request):
        started = monotonic()
        accepted = super().submit(request)
        if accepted:
            self.submitted[request.job_id] = started
        return accepted

    def poll(self, request):
        reply = super().poll(request)
        if reply is not None and (start := self.submitted.pop(request.job_id, None)) is not None:
            result = reply.result
            self.observations.append(dict(ms=round((monotonic() - start) * 1000, 3), status=reply.status,
                                          source=result.source if result else None, backend=result.backend if result else None,
                                          depth=result.depth if result else None, kind=request.kind.name,
                                          move=result.candidates[0].move if result and result.candidates else None))
        return reply


def stats(values):
    ordered = sorted(values)
    return [round(v, 3) for v in (median(ordered), ordered[ceil(.95 * len(ordered)) - 1], ordered[-1])]


def spectator(position, case, level, size, folder, *, samples=False):
    seat = AiSeatConfig.choose("ex", level)
    engine = ObservedRuntime()
    game = GameUI(engine, folder, session=GameSession.start(position, settings=MatchSettings(black=seat, white=seat),
                                                             mode=Mode.SANDBOX, match_id=f"exf-{case}-{level}"))
    window = pygame.display.set_mode(size)
    view = Viewport.responsive(size)
    canvas = pygame.Surface(view.canvas_size).convert(window)
    game.update_layout(view)
    frames = defaultdict(list)
    moves = last_sequence = 0
    start = frame_start = previous_frame = monotonic()
    deadline = start + (seat.profile.budget_ms / 1000 + 2) * 2 + 4
    try:
        while frame_start < deadline:
            frame_start = monotonic()
            cpu = thread_time()
            pointer = view.window_bounds(game.geometry.visible_rect).center
            pygame.event.pump()
            game.handle(pygame.event.Event(pygame.MOUSEMOTION, pos=pointer, rel=(0, 0), buttons=(0, 0, 0)), view)
            update_now = int((frame_start - start) * 1000)
            game.update(update_now)
            if game.session.latest.sequence != last_sequence:
                last_sequence = game.session.latest.sequence
                if game.session.latest.last_move is not None:
                    moves += 1
            with engine._condition:
                active = engine._active is not None
            if game.animation is None:
                name = "search" if active else "dispatch"
            else:
                name = "animation_with_job" if active else "animation"
            draw_game(canvas, game, view.logical(pointer), update_now)
            if window.size == canvas.size:
                window.blit(canvas, (0, 0))
            else:
                pygame.transform.scale(canvas, window.size, window)
            pygame.display.flip()
            end = monotonic()
            frames[name].append(((end - frame_start) * 1000, (thread_time() - cpu) * 1000, (frame_start - previous_frame) * 1000))
            previous_frame = frame_start
            if moves >= 2:
                break
            sleep(max(0, 1 / 60 - (monotonic() - frame_start)))
        elapsed = (monotonic() - start) * 1000
        summary = {}
        for name, rows in frames.items():
            work, cpu, interval = zip(*rows)
            summary[name] = dict(n=len(rows), frame_ms=stats(work), cpu_ms=stats(cpu),
                                 interval_ms=stats(interval), over100=sum(v > 100 for v in work))
        print(json.dumps(dict(case=case, level=level, moves=moves, window=size, budget=seat.profile.budget_ms,
                              startup_ms=getattr(engine, "ex_startup_ms", None), elapsed_ms=round(elapsed, 3),
                              replies=engine.observations, frames=summary, samples=frames if samples else None,
                              affinity=sorted(os.sched_getaffinity(0)))),
              flush=True)
    finally:
        start = monotonic()
        engine.close()
        print(json.dumps(dict(case=case, level=level, closed=engine.wait_closed(5),
                              close_ms=round((monotonic() - start) * 1000, 3))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--level", required=True)
    parser.add_argument("--cases", nargs="+", default=["standard", "wall-least", "dense64"])
    parser.add_argument("--samples", action="store_true", help="Include all frame samples for pooled quantiles.")
    args = parser.parse_args()
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    pygame.display.init()
    pygame.font.init()
    try:
        boards = run_path(str(Path(__file__).with_name("benchmark-exf-runtime.py")))["boards"]()
        with TemporaryDirectory() as folder:
            for case in args.cases:
                spectator(boards[case], case, args.level, (3840, 2160) if case == "dense64" else (1280, 800), Path(folder), samples=args.samples)
    finally:
        pygame.quit()
