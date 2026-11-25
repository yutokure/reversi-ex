"""EXRR dense-board frame timing. Run with PYTHONPATH=src on either revision."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path
from random import Random
from statistics import median
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, perf_counter_ns, process_time_ns
import cProfile
import json
import os
import pstats

import pygame

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.configuration import MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import BoardTopology, Cell, Mode, Position, legal_moves
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import Viewport


def distribution(samples):
    ordered = sorted(samples)
    return [round(median(ordered), 2), round(ordered[ceil(len(ordered) * .95) - 1], 2)]


def measure(directory, native, samples, name, profile):
    rng = Random(8163)
    walls = bytes(rng.random() < .025 for _ in range(4096))
    stones = bytes(0 if wall else rng.choice((0, 1, 1, 2, 2)) for wall in walls)
    position = Position(BoardTopology(64, 64, walls), stones)
    runtime = SearchRuntime()
    game = GameUI(runtime, directory, session=GameSession.start(
        position, settings=MatchSettings(white=None), mode=Mode.SANDBOX,
    ))
    window = pygame.display.get_surface()
    viewport = Viewport.responsive(window.size)
    game.update_layout(viewport)
    canvas = pygame.Surface(viewport.canvas_size).convert(window)
    if name == "animation":
        game.play_square(legal_moves(position)[0].coordinate)
        game.update(0)
        assert game.animation is not None
    stop = Event()

    def run_search():
        core = NativeExCore(native)
        while not stop.is_set():
            core.search_midgame(position, deadline=monotonic() + 2.4, depth_limit=32, all_candidates=False,
                                on_snapshot=lambda *_: None, cancelled=stop.is_set)

    timings = [[], [], [], []]
    profiler = cProfile.Profile()
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            future = workers.submit(run_search) if name == "ai" else None
            try:
                for index in range(samples + 5):
                    start = perf_counter_ns()
                    cpu = process_time_ns()
                    if name == "zoom":
                        phase = index % 8
                        point = game.geometry.visible_rect.center
                        event = pygame.event.Event(pygame.MOUSEWHEEL, y=1 if phase < 4 else -1,
                                                   pos=viewport.window_bounds(pygame.Rect(point, (1, 1))).topleft)
                        game.handle(event, viewport)
                    elif name == "input":
                        game.handle(pygame.event.Event(pygame.KEYDOWN, key=game.key_for("legal_move"), mod=0), viewport)
                    if profile and index >= 5:
                        profiler.enable()
                    now = game.animation.opened_ms + index * 7 % 350 if game.animation else 0
                    draw_game(canvas, game, (-1, -1), now)
                    end_draw = perf_counter_ns()
                    pygame.transform.scale(canvas, window.size, window)
                    pygame.display.flip()
                    stop_frame = perf_counter_ns()
                    profiler.disable()
                    if index == 0:
                        first_frame_ms = (stop_frame - start) / 1e6
                    if index >= 5:
                        for series, elapsed in zip(timings, (end_draw - start, stop_frame - end_draw,
                                                            stop_frame - start, process_time_ns() - cpu)):
                            series.append(elapsed / 1e6)
            finally:
                stop.set()
            if future:
                future.result()
        record = dict(mode=name, frames=samples, board=list(game.geometry.rect.size),
                      canvas=list(canvas.size), window=list(window.size), video=pygame.display.get_driver())
        for key, values in zip(("draw", "scale_flip", "total", "process_cpu"), timings):
            record[key + "_p50_p95_ms"] = distribution(values)
        record["first_frame_ms"] = round(first_frame_ms, 2)
        record["mean_cpu_cores"] = round(sum(timings[3]) / sum(timings[2]), 2)
        if profile:
            record["profile_cumulative_ms_per_frame"] = {
                key[2]: round(row[3] * 1000 / samples, 3) for key, row in pstats.Stats(profiler).stats.items()
                if key[2] in {"draw_board", "draw_grid", "_draw_coordinates", "_draw_pieces", "draw_wall",
                              "draw_board_stone", "_draw_last_marker", "draw_square_cursor", "draw_minimap",
                              "draw_candidate_overlay", "index_at", "bounds", "cell_at"}
            }
        print(json.dumps(record), flush=True)
    finally:
        runtime.close()
        runtime.wait_closed(4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=int, default=60)
    parser.add_argument("--native", type=Path, help="Include concurrent native v6 search.")
    parser.add_argument("--profile", action="store_true", help="Profile in a separate run from timings.")
    options = parser.parse_args()
    if options.frames < 1:
        parser.error("--frames must be positive")
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    pygame.display.init()
    pygame.font.init()
    pygame.display.set_mode((3840, 2160))
    try:
        with TemporaryDirectory() as temp:
            for mode in ["static", "animation", "zoom", "input"] + (["ai"] if options.native else []):
                measure(Path(temp), options.native, options.frames, mode, options.profile)
    finally:
        pygame.quit()
