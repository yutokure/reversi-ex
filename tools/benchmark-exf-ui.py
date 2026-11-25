"""Compare real game frames after board changes. Use PYTHONPATH to select a checkout."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from math import ceil
import os
from pathlib import Path
from random import Random
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic_ns, thread_time_ns

import pygame

from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.configuration import MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.domain import BoardTopology, Mode, Position
from reversi_ex.presentation.game import GameUI, draw_game
from reversi_ex.presentation.widgets import Viewport


def sample(size, language, seed, pixels):
    rng = Random(seed)
    walls = bytes(rng.random() < .025 for _ in range(4096))
    stones = bytes(0 if wall else rng.choice((0, 1, 1, 2, 2)) for wall in walls)
    board = Position(BoardTopology(64, 64, walls), stones)
    pygame.display.init()
    pygame.font.init()
    window = pygame.display.set_mode(size)
    view = Viewport.responsive(size)
    canvas = pygame.Surface(view.canvas_size).convert(window)
    scaled = window if view.rect == window.get_rect() else pygame.Surface(view.rect.size).convert(window)
    scale = pygame.transform.scale if view.integer_upscale else pygame.transform.smoothscale
    runtime = SearchRuntime()
    results = []
    digest = sha256()
    try:
        with TemporaryDirectory() as folder:
            game = GameUI(runtime, Path(folder), session=GameSession.start(
                board, settings=MatchSettings(white=None), mode=Mode.SANDBOX,
            ))
            game.update_layout(view)
            game.skin.text_scale = 1.5
            game.skin.language_id = language

            def frame(name, now, action=None):
                start, cpu = monotonic_ns(), thread_time_ns()
                if action:
                    action()
                game.update(now)
                draw_game(canvas, game, (-1, -1), now)
                draw_end = monotonic_ns()
                if view.rect.size == canvas.size:
                    window.blit(canvas, view.rect)
                else:
                    scale(canvas, view.rect.size, scaled)
                    if scaled is not window:
                        window.blit(scaled, view.rect)
                pygame.display.flip()
                end, cpu_end = monotonic_ns(), thread_time_ns()
                results.append((name, (draw_end - start) / 1e6, (end - start) / 1e6, (cpu_end - cpu) / 1e6))
                if pixels:
                    digest.update(pygame.image.tobytes(window, "RGB"))

            frame("first", 0)
            now = 0
            for turn in range(8):
                legal = sorted(game.markers)
                if not legal:
                    raise RuntimeError("Dense fixture stopped before the planned number of turns")
                move = rng.choice(legal)
                frame("move", now, lambda: game.play_square(move))
                animation = game.animation
                if animation is None:
                    raise RuntimeError("Expected a move animation")
                for fraction in (.15, .5, .8):
                    frame("flip", now + round(animation.duration_ms * fraction))
                now += animation.duration_ms + 1
                frame("settle", now)
                frame("static", now + 1)
                for _ in range(2):
                    key = pygame.event.Event(pygame.KEYDOWN, key=game.key_for("legal_move"), mod=0)
                    frame("input", now + 1, lambda: game.handle(key, view))
                now += 2
            for i in range(12):
                point = game.geometry.visible_rect.center
                event = pygame.event.Event(pygame.MOUSEWHEEL, y=1 if i % 6 < 3 else -1,
                                           pos=view.window_bounds(pygame.Rect(point, (1, 1))).topleft)
                frame("zoom", now, lambda: game.handle(event, view))
        print(json.dumps({"frames": results, "pixels": digest.hexdigest() if pixels else None}))
    finally:
        runtime.close()
        runtime.wait_closed(4)
        pygame.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", nargs=2, type=int, default=(3840, 2160))
    parser.add_argument("--language", choices=("ja", "en"), default="ja")
    parser.add_argument("--trials", type=int, default=8, help="Fresh processes, including a cold first frame.")
    parser.add_argument("--pixels", action="store_true", help="Hash the presented RGB buffer after each timed frame.")
    parser.add_argument("--baseline-src", type=Path, help="Alternate trials with the given checkout's src directory.")
    parser.add_argument("--sample", type=int, help=argparse.SUPPRESS)
    options = parser.parse_args()
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    if options.sample is not None:
        sample(options.size, options.language, options.sample, options.pixels)
        return
    if options.trials < 1:
        parser.error("--trials must be positive")
    if options.baseline_src and not (options.baseline_src / "reversi_ex").is_dir():
        parser.error("--baseline-src must point to a checkout's src directory")
    grouped = defaultdict(list)
    hashes = defaultdict(list)
    versions = [("candidate", os.environ.copy())]
    if options.baseline_src:
        versions.insert(0, ("baseline", os.environ | {"PYTHONPATH": str(options.baseline_src.resolve())}))
    for trial in range(options.trials):
        cmd = [sys.executable, __file__, "--size", *map(str, options.size), "--language", options.language,
               "--sample", str(8163 + trial)]
        if options.pixels:
            cmd.append("--pixels")
        for version, env in versions if trial % 2 == 0 else reversed(versions):
            output = subprocess.check_output(cmd, text=True, env=env)
            result = json.loads(output.splitlines()[-1])
            hashes[version].append(result["pixels"])
            for name, draw, total, cpu in result["frames"]:
                grouped[version, name].append((draw, total, cpu))

    def stats(samples):
        ordered = sorted(samples)
        return [round(v, 2) for v in (median(ordered), ordered[ceil(.95 * len(ordered)) - 1], ordered[-1])]

    for (version, name), rows in grouped.items():
        draw, total, cpu = zip(*rows)
        print(json.dumps(dict(version=version, phase=name, n=len(rows), draw_ms=stats(draw), total_ms=stats(total),
                              ui_cpu_ms=stats(cpu), size=options.size, language=options.language)))
    if options.pixels:
        print(json.dumps(dict(pixel_hashes=hashes)))
        if options.baseline_src and hashes["baseline"] != hashes["candidate"]:
            raise RuntimeError("The rendered frame sequences differed")


if __name__ == "__main__":
    main()
