"""Small RX08 benchmark for the real workers and Pygame loop on Windows."""

import argparse
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
import ctypes
from ctypes import wintypes
from hashlib import file_digest
from importlib.metadata import version
import json
from math import ceil
from multiprocessing import get_context
import os
from pathlib import Path
import platform
from random import Random
from statistics import median, mean
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from unittest.mock import patch

from reversi_ex.ai import native, runtime as ai
from reversi_ex.ai.profiles import resolve_profile
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.dungeon import DungeonRequest, DungeonRuntime
from reversi_ex.application.game import GameSession
from reversi_ex.domain import Mode, Victory, apply_move, initial_position, legal_moves, resolve_turn


SEED = 5886
SAMPLES = 5
UI_SAMPLES = 3
FRAMES = 120
BRIDGE = Path("dist/ReversiEX/_internal/native/egaroucid_bridge/build/egaroucid-bridge-generic.exe")


def ms(seconds):
    return round(seconds * 1000, 2)


def summary(seconds):
    ordered = sorted(seconds)
    return {"n": len(ordered), "p50_ms": ms(median(ordered)),
            "p95_ms": ms(ordered[ceil(0.95 * len(ordered)) - 1])}


def report(label, **data):
    print(label, json.dumps(data, sort_keys=True), flush=True)


def await_value(poll, timeout=15):
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if value := poll():
            return value
        sleep(0.001)
    raise RuntimeError("No reply before benchmark watchdog")


def prefix(position, placements):
    rng = Random(SEED)
    for _ in range(placements):
        turn = resolve_turn(position)
        if turn.result is not None:
            raise RuntimeError("Fixture reached a terminal position")
        position, _ = apply_move(turn.position, rng.choice(legal_moves(turn.position)).coordinate)
    return resolve_turn(position).position


def generate():
    worker = DungeonRuntime()
    samples = []
    try:
        for _ in range(SAMPLES):
            request = DungeonRequest(16, 16, SEED, Victory.MOST)
            start = perf_counter()
            worker.submit(request)
            reply = await_value(lambda: worker.poll(request), timeout=20)
            samples.append(perf_counter() - start)
            if reply.error or reply.position is None:
                raise RuntimeError(reply.error)
    finally:
        worker.close()
        worker.wait_closed()
    report("dungeon-generation", **summary(samples), seed=SEED,
           generator=reply.source.generator_id, generation_version=reply.source.generator_version,
           board=reply.position.position_hash, miniracer=version("mini-racer"))
    return reply


def timed_ex_worker(request, resolution, ready, stopped, connection, stamps):
    original = ai._guarded_search

    def search(*args):
        stamps[0] = perf_counter()
        try:
            return original(*args)
        finally:
            stamps[1] = perf_counter()

    with patch.object(ai, "_guarded_search", search):
        ai._ex_worker(request, resolution, ready, stopped, connection)


class SearchTrace:
    """Observe existing worker boundaries without replacing IPC or results."""

    def __init__(self):
        context = get_context("spawn")
        self.ex_stamps = context.RawArray("d", 2)
        self.native = {}
        self.context = context

    def install(self, stack):
        start_bridge, send, reap, read = native._start_bridge, native._send, native._reap, native._read_stdout
        spawn = self.context.Process

        def process(*, target, args):
            if target is not ai._ex_worker:
                raise RuntimeError("EX worker boundary changed")
            self.ex_stamps[:] = (0, 0)
            return spawn(target=timed_ex_worker, args=(*args, self.ex_stamps))

        def start(path):
            self.native = {"launch": perf_counter()}
            child = start_bridge(path)
            self.native["pid"] = child.pid
            kill = child.kill

            def mark_kill():
                self.native["kill"] = perf_counter()
                return kill()

            child.kill = mark_kill
            return child

        def write(child, payload):
            op = payload["op"]
            if op in ("analyze", "cancel"):
                self.native[op] = perf_counter()
            if op == "analyze":
                self.native["sent_ms"] = payload["budget_ms"]
            return send(child, payload)

        def read_with_trace(stream, inbox):
            traces = self.native

            class ObservedInbox:
                def put(self, item):
                    stamp, line = item
                    if line:
                        try:
                            message = json.loads(line)
                        except ValueError:
                            pass
                        else:
                            if message.get("event") in ("ready", "started", "done"):
                                event = message["event"]
                                traces[event] = stamp
                                if event == "done":
                                    traces["done_status"] = message.get("status")
                    inbox.put(item)

            return read(stream, ObservedInbox())

        def reap_with_trace(child, job_id, done):
            self.native["reap_start"] = perf_counter()
            reap(child, job_id, done)
            self.native["reaped"] = perf_counter()
            self.native["exit_code"] = child.returncode

        stack.enter_context(patch.object(self.context, "Process", process))
        stack.enter_context(patch.object(ai, "get_context", return_value=self.context))
        stack.enter_context(patch.multiple(native, _start_bridge=start, _send=write,
                                           _read_stdout=read_with_trace, _reap=reap_with_trace))


def jobs(bridge, trace, dungeon):
    normal = prefix(initial_position(), 16)
    cases = (
        ("8x8 EX Normal", normal, "ex", "normal"),
        ("64x32 river EX Normal", prefix(initial_position(Mode.RIVER64), 16), "ex", "normal"),
        ("16x16 dungeon EX Normal", prefix(dungeon.position, 6), "ex", "normal"),
        ("8x8 Egaroucid Normal", normal, "egaroucid", "normal"),
        ("8x8 Egaroucid MASTER", normal, "egaroucid", "master"),
    )
    runtime = ai.SearchRuntime(bridge_path=bridge)
    try:
        for label, position, engine, difficulty in cases:
            profile = resolve_profile(engine, difficulty)
            legal = {move.coordinate for move in legal_moves(position)}
            total, startup, work, sent_ms = [], [], [], []
            statuses, depths, done_statuses = Counter(), Counter(), Counter()
            for index in range(SAMPLES):
                request = ai.SearchRequest(ai.SearchKind.GAME, label, 0, 0, position, profile,
                                           0, position.side_to_move, SEED)
                start = perf_counter()
                if not runtime.submit(request):
                    raise RuntimeError("Search was not submitted")
                try:
                    reply = await_value(lambda: runtime.poll(request))
                except RuntimeError as error:
                    raise RuntimeError((label, trace.native)) from error
                total.append(perf_counter() - start)
                statuses[reply.status] += 1
                if not reply.result or not reply.result.candidates:
                    raise RuntimeError((label, reply.status, reply.error))
                if not {c.move for c in reply.result.candidates} <= legal:
                    raise RuntimeError("Search returned an illegal candidate")
                depths[str(reply.result.depth)] += 1
                if engine == "ex":
                    entered, returned = trace.ex_stamps
                    startup.append(entered - start)
                    work.append(returned - entered)
                else:
                    events = trace.native
                    startup.append(events["ready"] - events["launch"])
                    work.append(events["reap_start"] - events["ready"])
                    sent_ms.append(events["sent_ms"])
                    done_statuses[str(events.get("done_status"))] += 1
                    if index == 0:
                        report(label + " first native job", cold_ms=ms(startup[-1]), total_ms=ms(total[-1]))
            report(label, board=position.position_hash, turn=position.side_to_move.name, budget_ms=profile.budget_ms,
                   total=summary(total), startup=summary(startup), work=summary(work), sent_ms=sent_ms,
                   statuses=statuses, depths=depths, native_done=done_statuses)
    finally:
        runtime.close()
        if not runtime.wait_closed(15):
            raise RuntimeError("Search supervisor did not close")


class UiProbe:
    def __init__(self, pg, trace, label, engine=None, resume=False):
        self.pg, self.trace = pg, trace
        self.label, self.engine, self.resume = label, engine, resume
        self.frames, self.work = [], []
        self.count = 0
        self.previous_flip = None
        self.last_tick = None
        self.active_frames = 0
        self.arrow_at = self.arrow_ms = self.pause_at = self.pause_ms = None
        self.child_stop = None
        self.resume_at = None
        self.end_by = perf_counter() + 20
        self.window = None

    def open_display(self):
        pg = self.pg
        self.driver = pg.display.get_driver()
        if self.driver == "windows":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
            user32.IsWindowVisible.argtypes = (wintypes.HWND,)
            user32.GetDpiForWindow.argtypes = (wintypes.HWND,)
            self.window = pg.display.get_wm_info()["window"]
            if not user32.IsWindowVisible(self.window):
                raise RuntimeError("SDL window is not visible")
            self.send = user32.PostMessageW
            self.dpi = user32.GetDpiForWindow(self.window)
        else:
            self.dpi = None
        self.display = dict(driver=self.driver, dpi=self.dpi, desktops=pg.display.get_desktop_sizes(),
                            window=pg.display.get_window_size(), surface=pg.display.get_surface().get_size())

    def key(self, code):
        pg = self.pg
        if self.window is None:
            pg.event.post(pg.event.Event(pg.KEYDOWN, key=code, mod=0))
        else:
            virtual_key, scan = {pg.K_RETURN: (0x0D, 0x1C), pg.K_ESCAPE: (0x1B, 0x01),
                                 pg.K_RIGHT: (0x27, 0x14D)}[code]
            pressed = (scan << 16) | 1
            if not self.send(self.window, 0x0100, virtual_key, pressed):
                raise ctypes.WinError(ctypes.get_last_error())
            if not self.send(self.window, 0x0101, virtual_key, pressed | 0xC0000000):
                raise ctypes.WinError(ctypes.get_last_error())

    def tick(self, clock, fps):
        elapsed = clock.tick(fps)
        self.last_tick = perf_counter()
        return elapsed

    def capture(self, stamp):
        if self.previous_flip is not None:
            self.frames.append(stamp - self.previous_flip)
            self.work.append(stamp - self.last_tick)
        self.previous_flip = stamp

    def quit(self):
        self.pg.event.post(self.pg.event.Event(self.pg.QUIT))

    def flip(self, flip):
        flip()
        stamp = perf_counter()
        self.count += 1
        if self.count == 1:
            self.open_display()
        if stamp > self.end_by:
            raise RuntimeError(f"UI watchdog: {self.label}, frames={self.count}, trace={self.trace.native}")
        if self.engine:
            self.measure_search(stamp)
        elif self.count >= 16:
            self.capture(stamp)
            elapsed_frames = self.count - 16
            if self.label == "64x64 editor" and elapsed_frames % 8 == 2:
                self.key(self.pg.K_RIGHT)
                self.key(self.pg.K_RETURN)
            if elapsed_frames == FRAMES:
                if self.label == "64x64 editor" and not self.game.editor.draft.dirty:
                    raise RuntimeError("No editor input changed the draft")
                self.quit()

    def measure_search(self, stamp):
        trace = self.trace.native
        is_native = self.engine == "egaroucid"
        if self.pause_at is not None:
            if self.pause_ms is None and self.game.paused:
                self.pause_ms = stamp - self.pause_at
            if self.child_stop is None:
                if is_native and "reaped" in trace:
                    self.child_stop = trace.copy()
                elif not is_native and self.game.runtime._active is None:
                    self.child_stop = {"reaped": stamp}
            if self.pause_ms is None or self.child_stop is None:
                return
            if self.resume_at is None and self.game.session.events:
                raise RuntimeError("An AI move committed before pause cleanup")
            if not self.resume:
                self.quit()
            elif self.resume_at is None:
                self.resume_at = perf_counter()
                self.key(self.pg.K_ESCAPE)
            elif self.game.session.latest.last_move is not None:
                if self.child_stop["pid"] == trace["pid"] or trace["exit_code"] != 0:
                    raise RuntimeError("Native resume did not complete with a new child")
                self.resume_ms = stamp - self.resume_at
                self.quit()
            return

        running = ("started" in trace and "done" not in trace) if is_native else (
            self.trace.ex_stamps[0] > 0 and self.trace.ex_stamps[1] == 0
        )
        if not running:
            if self.game.session.latest.last_move is not None:
                raise RuntimeError("Search finished before the timed input")
            return
        self.active_frames += 1
        self.capture(stamp)
        focus = self.game.skin.focus, self.game.board_focus
        if self.active_frames == 6:
            self.original_focus = focus
            self.arrow_at = perf_counter()
            self.key(self.pg.K_RIGHT)
        elif self.arrow_at is not None and self.arrow_ms is None and focus != self.original_focus:
            self.arrow_ms = stamp - self.arrow_at
        if self.active_frames == 26:
            if self.arrow_ms is None:
                raise RuntimeError("Arrow did not update the visible focus")
            self.pause_at = perf_counter()
            self.key(self.pg.K_ESCAPE)


def ui(bridge, trace, dungeon, driver):
    os.environ["SDL_VIDEODRIVER"] = driver
    os.environ["SDL_AUDIODRIVER"] = "dummy"
    os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
    import pygame as pg
    from reversi_ex.presentation import game as app

    def run(label, mode, position, engine=None, resume=False):
        trace.native = {}
        trace.ex_stamps[:] = (0, 0)
        probe = UiProbe(pg, trace, label, engine, resume)
        clock, flip = pg.time.Clock, pg.display.flip

        def create(runtime, path, *, dungeon, start_home):
            seat = AiSeatConfig.choose(engine, "master") if engine else None
            source = generated_source if mode is Mode.DUNGEON else None
            session = GameSession.start(position, settings=MatchSettings(black=seat, white=None),
                                        mode=mode, dungeon_source=source)
            probe.game = create_game(runtime, path, session=session, dungeon=dungeon)
            if label == "64x64 editor":
                setup = probe.game.mode_setups[Mode.SANDBOX]
                probe.game.mode_setups[Mode.SANDBOX] = replace(setup, width=64, height=64)
                probe.game.open_editor()
            return probe.game

        with TemporaryDirectory(prefix="reversi-rx08-") as path, ExitStack() as stack:
            create_game = app.GameUI
            stack.enter_context(patch.multiple(app, GameUI=create, _frozen_bridge=lambda: bridge,
                                               data_directory=lambda: Path(path)))

            def traced_clock():
                original = clock()

                class FrameClock:
                    def tick(self, fps):
                        return probe.tick(original, fps)

                return FrameClock()

            stack.enter_context(patch.object(pg.time, "Clock", traced_clock))
            stack.enter_context(patch.object(pg.display, "flip", lambda: probe.flip(flip)))
            if app.run_game() != 0:
                raise RuntimeError("Unexpected game exit")
        if probe.driver != driver:
            raise RuntimeError(f"Expected SDL driver {driver}, got {probe.driver}")
        return probe

    def frame_stats(probes):
        frames = [frame for probe in probes for frame in probe.frames]
        return dict(fps=round(1 / mean(frames), 2), frame=summary(frames),
                    work=summary([work for probe in probes for work in probe.work]))

    generated_source = dungeon.source
    cases = (
        ("8x8 standard", Mode.NORMAL, prefix(initial_position(), 16)),
        ("64x32 river", Mode.RIVER64, prefix(initial_position(Mode.RIVER64), 16)),
        ("64x64 editor", Mode.NORMAL, initial_position()),
        ("16x16 dungeon", Mode.DUNGEON, prefix(dungeon.position, 6)),
    )
    for index, (label, mode, position) in enumerate(cases):
        probe = run(label, mode, position)
        if index == 0:
            report("display", **probe.display, pygame=pg.version.ver, sdl=pg.get_sdl_version(),
                   compiled_sdl=pg.get_sdl_version(linked=False), audio=os.environ["SDL_AUDIODRIVER"],
                   dpi_awareness=os.environ.get("SDL_WINDOWS_DPI_AWARENESS"))
        report(label, **frame_stats([probe]))

    for engine in ("ex", "egaroucid"):
        probes = [run(engine, Mode.NORMAL, cases[0][2], engine, resume=(engine == "egaroucid" and i == 0))
                  for i in range(UI_SAMPLES)]
        report(engine + " MASTER", **frame_stats(probes),
               budget_ms=resolve_profile(engine, "master").budget_ms,
               input_to_flip=summary([p.arrow_ms for p in probes]),
               pause_to_flip=summary([p.pause_ms for p in probes]),
               pause_to_reap=summary([p.child_stop["reaped"] - p.pause_at for p in probes]))
        if engine == "egaroucid":
            for probe in probes:
                native_stop = probe.child_stop
                report("native-stop", pid=native_stop["pid"], exit_code=native_stop["exit_code"],
                       kill_called="kill" in native_stop, status=native_stop.get("done_status"),
                       cancel_to_done_ms=(ms(native_stop["done"] - native_stop["cancel"])
                                          if "cancel" in native_stop and "done" in native_stop else None),
                       cancel_to_reap_ms=(ms(native_stop["reaped"] - native_stop["cancel"])
                                          if "cancel" in native_stop else None),
                       resume_to_move_ms=ms(probe.resume_ms) if probe.resume else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("jobs", "windows", "dummy"))
    parser.add_argument("--bridge", type=Path, default=BRIDGE)
    args = parser.parse_args()
    bridge = args.bridge.resolve(strict=True)
    with bridge.open("rb") as executable:
        digest = file_digest(executable, "sha256").hexdigest()
    report("host", os=platform.platform(), windows_version=platform.win32_ver(), machine=platform.machine(),
           logical_cpu=os.cpu_count(), python=platform.python_version(),
           pygame_ce=version("pygame-ce"), bridge=bridge.name, bridge_sha256=digest)
    dungeon = generate()
    trace = SearchTrace()
    with ExitStack() as stack:
        trace.install(stack)
        if args.mode == "jobs":
            jobs(bridge, trace, dungeon)
        else:
            ui(bridge, trace, dungeon, args.mode)


if __name__ == "__main__":
    main()
