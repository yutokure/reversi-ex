"""Opt-in desktop smoke tests. Set REVERSI_EX_SMOKE to source or an exe path."""

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from time import monotonic, sleep

SMOKE_TARGET = os.environ.get("REVERSI_EX_SMOKE")
PACKAGE_ROOT = os.environ.get("REVERSI_EX_WINDOWS_PACKAGE")
REPO = Path(__file__).resolve().parents[1]


if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    window_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (window_callback, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.SetProcessDpiAwarenessContext.argtypes = (wintypes.HANDLE,)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for next_process in (kernel32.Process32FirstW, kernel32.Process32NextW):
        next_process.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        next_process.restype = wintypes.BOOL


def child_process_entries(pid):
    handle = kernel32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
    try:
        found = kernel32.Process32FirstW(handle, ctypes.byref(entry))
        children = {}
        while found:
            if entry.parent == pid:
                children[entry.pid] = (entry.name, entry.threads)
            found = kernel32.Process32NextW(handle, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
        return children
    finally:
        kernel32.CloseHandle(handle)


def child_processes(pid):
    return {pid: name for pid, (name, _) in child_process_entries(pid).items()}


def visible_windows(pid):
    windows = []

    @window_callback
    def collect(window, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(window):
            windows.append(window)
        return True

    user32.EnumWindows(collect, 0)
    return windows


def window_owner(window):
    owner = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
    return owner.value


def post(window, message, key=0, location=0):
    if not user32.PostMessageW(window, message, key, location):
        raise ctypes.WinError(ctypes.get_last_error())


def process_is_alive(pid):
    handle = kernel32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER, PID no longer exists
            return False
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = kernel32.WaitForSingleObject(handle, 0)
        if status == 0xFFFFFFFF:  # WAIT_FAILED
            raise ctypes.WinError(ctypes.get_last_error())
        return status == 258  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


@unittest.skipUnless(sys.platform == "win32" and SMOKE_TARGET, "opt-in Windows desktop smoke")
class WindowsRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2, test process only

    @contextmanager
    def launch(self, *args, force_generic=False, executable=None):
        source = SMOKE_TARGET == "source"
        command = [sys.executable, "-m", "reversi_ex"] if source else [str(Path(executable or SMOKE_TARGET).resolve(strict=True))]
        with tempfile.TemporaryDirectory(prefix="reversi-smoke-") as root:
            directory = Path(root, "日本語の作業場所")
            directory.mkdir()
            env = os.environ.copy()
            for key in tuple(env):
                if key.startswith(("PYTHON", "SDL_", "_PYI_")):
                    env.pop(key)
            env["LOCALAPPDATA"] = str(directory / "ユーザーデータ")
            env["TEMP"] = env["TMP"] = str(directory)
            if force_generic:
                env["REVERSI_EX_FORCE_GENERIC"] = "1"
            if source:
                env["PYTHONPATH"] = str(REPO / "src")
            else:
                self.assertFalse(str(Path(command[0])).isascii(), "Use a Japanese/non-ASCII install path")
                windows = Path(env["SYSTEMROOT"])
                env["PATH"] = os.pathsep.join((str(windows / "System32"), str(windows)))
                for executable in ("python", "node", "gcc", "g++", "cl"):
                    self.assertIsNone(shutil.which(executable, path=env["PATH"]))
            process = subprocess.Popen(
                [*command, *(str(directory / "probe.json") if arg == "{report}" else arg for arg in args)],
                cwd=directory, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                yield process, directory
            finally:
                if process.poll() is None:
                    for pid in (process.pid, *child_processes(process.pid)):
                        for window in visible_windows(pid):
                            user32.PostMessageW(window, 0x0010, 0, 0)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)

    def wait_for(self, process, check, message):
        deadline = monotonic() + 15
        while process.poll() is None and monotonic() < deadline:
            result = check()
            if result:
                return result
            sleep(0.01)
        self.fail(f"{message} (app PID {process.pid}, exit {process.poll()})")

    def wait_for_state(self, process, report, states):
        deadline = monotonic() + 15
        data = {}
        while process.poll() is None and monotonic() < deadline:
            try:
                data = json.loads(report.read_text(encoding="utf-8"))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                pass
            if data.get("state") in states:
                return data
            sleep(0.01)
        self.fail(f"Expected {states}, saw {data} (app exit code {process.poll()})")

    def exercise(self, kind, *, mouse=False, close_pending=False):
        source = SMOKE_TARGET == "source"
        with self.launch("--probe", kind, "--probe-report", "{report}") as (process, directory):
            report = directory / "probe.json"
            ready = self.wait_for_state(process, report, {"ready"})
            self.assertEqual(ready["video_driver"], "windows")
            self.assertEqual(ready["frozen"], not source)
            windows = visible_windows(ready["ui_pid"])
            self.assertEqual(len(windows), 1)
            window = windows[0]
            if mouse:
                self.click(window, 155, 290, canvas=(724, 376))
            else:
                self.key(window, 0x0D, 0x1C)

            states = {"running"} if close_pending else {"finished", "failed"}
            reply = self.wait_for_state(process, report, states)
            self.assertNotEqual(reply["ui_pid"], reply["worker_pid"])
            if close_pending:
                self.assertTrue(process_is_alive(reply["worker_pid"]))
            else:
                self.assertEqual(reply["state"], "finished", reply)
            self.close_app(process, window, (reply["worker_pid"], reply["ui_pid"]))
            print(f"Desktop {kind} ({reply['state']}), UI {reply['ui_pid']}, worker {reply['worker_pid']}")
            return reply.get("result")

    def close_app(self, process, window, pids):
        owner = window_owner(window)
        children = child_processes(owner)
        watched = {owner, *pids, *children}
        if hasattr(ctypes.WinDLL("ntdll"), "wine_get_version"):
            # Wine can bootstrap its session-wide desktop as a child of the first window.
            watched.difference_update(pid for pid, name in children.items() if name.lower() == "explorer.exe")
        post(window, 0x0010)  # WM_CLOSE
        self.assertEqual(process.wait(timeout=8), 0)
        deadline = monotonic() + 3
        while (alive := {pid for pid in watched if process_is_alive(pid)}) and monotonic() < deadline:
            sleep(0.025)
        self.assertFalse(alive, f"PIDs {sorted(alive)} remained after closing the window")

    @staticmethod
    def key(window, code, scan):
        location = (scan << 16) | 1
        post(window, 0x0100, code, location)  # WM_KEYDOWN
        post(window, 0x0101, code, location | 0xC0000000)  # WM_KEYUP

    @staticmethod
    def click(window, x, y, *, canvas=(1280, 800)):
        rect = wintypes.RECT()
        if not user32.GetClientRect(window, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        scale = min(rect.right / canvas[0], rect.bottom / canvas[1])
        width, height = (int(side * scale) for side in canvas)
        client_x = (rect.right - width) // 2 + round(x * scale)
        client_y = (rect.bottom - height) // 2 + round(y * scale)
        location = (client_y << 16) | client_x
        post(window, 0x0200, 0, location)  # WM_MOUSEMOVE
        post(window, 0x0201, 1, location)  # WM_LBUTTONDOWN
        post(window, 0x0202, 0, location)  # WM_LBUTTONUP

    def click_through(self, window, *points):
        for x, y in points:
            self.click(window, x, y)
            sleep(0.12)  # Allow the next screen to draw and register its new controls.

    def window(self, process):
        def find_window():
            # Windows venv python.exe can launch a separate CPython process.
            return visible_windows(process.pid) or [
                window for pid in child_processes(process.pid) for window in visible_windows(pid)
            ]

        windows = self.wait_for(process, find_window, "No visible Windows app window")
        self.assertEqual(len(windows), 1)
        return windows[0]

    def save_and_wait(self, process, window, check, message):
        next_save = 0.0

        def save_and_check():
            nonlocal next_save
            if monotonic() >= next_save:
                self.click(window, 870, 43)
                next_save = monotonic() + 0.2
            return check()

        return self.wait_for(process, save_and_check, message)

    def save_match(self, process, directory, window, predicate, message="Match did not save the expected moves or mode"):
        path = directory / "ユーザーデータ" / "ReversiEX" / "match.json"

        def check():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                return None
            return record if predicate(record) else None

        return self.save_and_wait(process, window, check, message)

    def test_close_during_work_then_relaunch_and_complete(self):
        self.exercise("spawn", close_pending=True)
        self.assertEqual(self.exercise("spawn"), {"value": 338350})

    def test_mouse_drives_embedded_miniracer(self):
        self.assertEqual(self.exercise("miniracer", mouse=True), {"value": 42})

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GENERATION"), "opt-in generation integration")
    def test_explicit_generation_probe(self):
        result = self.exercise("generation")
        self.assertEqual(len(result["cases"]), 6)
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(digest, "0e109238ed32f6b8e42a1de49970e8faf861e0d797a7e266235b6b54a9beaa10")
        print(f"Generation six-case JSON SHA-256 {digest}")

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GAME"), "opt-in full desktop game")
    def test_real_match_with_each_engine(self):
        verification = {}
        if PACKAGE_ROOT and SMOKE_TARGET != "source":
            path = Path(PACKAGE_ROOT) / "ReversiEX" / "package-manifest.json"
            verification = json.loads(path.read_text(encoding="utf-8")).get("ex_verification", {})
        expected_ex = expected_egaroucid = os.environ.get("REVERSI_EX_SMOKE_NATIVE_VARIANT")
        damaged_ex_backend = None
        cases = [("ex", "normal", None), ("egaroucid", "very_hard", None)]
        if verification.get("native_midgame"):
            cases += [("ex", "very_hard", None), ("ex", "master", None)]
        if PACKAGE_ROOT and SMOKE_TARGET != "source" and expected_egaroucid is None:
            installed = Path(SMOKE_TARGET).parent
            internal = installed / "_internal" / "native"
            bridge_dir = internal / "egaroucid_bridge" / "build"
            probe = subprocess.run([bridge_dir / "egaroucid-bridge-generic.exe", "--supports-avx2"],
                                   cwd=bridge_dir, capture_output=True, timeout=15)
            self.assertIn(probe.returncode, (0, 1), probe.stderr)
            if probe.returncode == 0:
                self.assertEqual(probe.stdout.strip(), b"egaroucid-avx2-supported")
            auto = os.environ.get("REVERSI_EX_FORCE_GENERIC") != "1"
            optimized = bridge_dir / "egaroucid-bridge-avx2.exe"
            expected_egaroucid = "avx2" if auto and optimized.exists() and probe.returncode == 0 else "generic"
            ex_dll = internal / "ex_core" / "reversi_ex_core_avx2.dll"
            expected_ex = "avx2" if auto and ex_dll.exists() and kernel32.IsProcessorFeaturePresent(40) else "generic"
            if verification.get("native_midgame"):
                # Model broken native files in a private copy of the extracted bundle.
                trial = Path(self.enterContext(tempfile.TemporaryDirectory())) / "障害テスト"
                shutil.copytree(installed, trial, ignore=shutil.ignore_patterns("sources"))
                trial_exe = trial / Path(SMOKE_TARGET).name
                if expected_egaroucid == "avx2":
                    (trial / optimized.relative_to(installed)).write_bytes(b"invalid test executable")
                    cases.append(("egaroucid", "very_hard", trial_exe))
                broken = ex_dll if expected_ex == "avx2" else ex_dll.with_name("reversi_ex_core.dll")
                (trial / broken.relative_to(installed)).write_bytes(b"invalid test DLL")
                damaged_ex_backend = "ex-native-generic-v2" if expected_ex == "avx2" else "ex-python-fallback"
                cases.append(("ex", "very_hard", trial_exe))
        for engine, difficulty, executable in cases:
            with (self.subTest(engine=engine, difficulty=difficulty, executable=executable),
                  self.launch(executable=executable) as (process, directory)):
                window = self.window(process)
                ui_pid = window_owner(window)
                setup = [(300, 200)]  # Play from home
                if difficulty != "normal":
                    setup.append((794, 505))  # White profile
                    if engine == "egaroucid":
                        setup.append((792, 218))  # Egaroucid, official book enabled
                    setup.extend(((843 if difficulty == "master" else 641, 318), (822, 650)))
                self.click_through(window, *setup, (930, 662))  # Start
                record = self.save_match(process, directory, window, lambda item: item["mode"] == "normal",
                                         "The New match dialog did not start and save a regular match")
                profile = record["initial_settings"]["white"]
                self.assertEqual((profile["engine_id"], profile["difficulty_id"]), (engine, difficulty), profile)
                if engine == "egaroucid":
                    self.assertTrue(profile["book_enabled"])
                elif verification:
                    self.assertEqual(profile["fingerprint"], verification["profiles"][difficulty])
                started = monotonic()
                self.key(window, 0x4C, 0x26)  # L, focus first legal move
                self.key(window, 0x0D, 0x1C)  # Return, play black
                children = {}
                first_bridge = None

                def find_moves(item):
                    nonlocal first_bridge
                    children.update(child_processes(ui_pid))
                    if first_bridge is None and any(name.startswith("egaroucid-bridge-") for name in children.values()):
                        first_bridge = monotonic() - started
                    return [(event["color"], event["move"]["coordinate"])
                            for event in item["events"] if event["type"] == "move"]

                first = self.save_match(process, directory, window, find_moves,
                                        "The first human move could not be saved")
                first_saved = monotonic() - started
                self.assertEqual(find_moves(first)[0][0], "black")
                record = self.save_match(process, directory, window, lambda item: len(find_moves(item)) >= 2,
                                         f"No {engine} {difficulty} reply after a saved human move")
                reply_saved = monotonic() - started
                trace = next(event.get("search", {}) for event in record["events"]
                             if event["type"] == "move" and event["color"] == "white")
                if engine == "egaroucid":
                    self.assertIsNotNone(first_bridge, children)
                    variant = "generic" if executable is not None else expected_egaroucid
                    self.assertIn(trace["backend"], ("egaroucid-generic", "egaroucid-avx2"))
                    if variant:
                        self.assertEqual(trace["backend"], f"egaroucid-{variant}")
                elif difficulty != "normal":
                    if executable is not None and damaged_ex_backend == "ex-python-fallback":
                        self.assertEqual(trace["backend"], damaged_ex_backend)
                        self.assertEqual(trace["engine_version"], "ex-v3")
                        self.assertEqual(trace["asset_id"], "ex-v3-geometry-1")
                    else:
                        self.assertEqual(trace["engine_version"], profile["engine_version"])
                        self.assertEqual(trace["asset_id"], verification["native_midgame"]["asset_id"])
                        self.assertRegex(trace["backend"], r"^ex-native-(generic|avx2)-v2$")
                        if executable is not None:
                            self.assertEqual(trace["backend"], damaged_ex_backend)
                        elif expected_ex:
                            self.assertEqual(trace["backend"], f"ex-native-{expected_ex}-v2")
                moves = find_moves(record)
                self.assertEqual([color for color, _ in moves[:2]], ["black", "white"])
                self.close_app(process, window, (*children, ui_pid))
                print(f"Desktop match {engine} {difficulty}, moves {moves}, first save {first_saved:.3f}s,"
                      f" reply save {reply_saved:.3f}s, first bridge {first_bridge}, saved trace {trace},"
                      f" child processes {children}")

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GAME"), "opt-in full desktop game")
    def test_real_dungeon(self):
        with self.launch() as (process, directory):
            window = self.window(process)
            self.click_through(window, (300, 200), (970, 189), (930, 662))  # Dungeon mode
            record = self.save_match(process, directory, window, lambda item: item["mode"] == "dungeon")
            self.assertTrue(record["dungeon_source"]["generator_id"])
            self.assertIsInstance(record["dungeon_source"]["seed"], int)
            ui_pid = window_owner(window)
            self.close_app(process, window, (*child_processes(ui_pid), ui_pid))
            print(f"Desktop dungeon generated {record['dungeon_source']}")

    @staticmethod
    def native_study_children(ui_pid, variant, *, searching):
        # The bridge starts a search worker and its deadline watcher after preparation.
        return {pid: name for pid, (name, threads) in child_process_entries(ui_pid).items()
                if name == f"egaroucid-bridge-{variant}.exe" and (threads >= 3) == searching
                and process_is_alive(pid)}

    def stop_native_study(self, process, window, phase, children):
        started = monotonic()
        self.key(window, 0x1B, 0x01)  # Esc, stop analysis in the study workspace
        self.wait_for(process, lambda: not any(process_is_alive(pid) for pid in children),
                      f"Native child did not stop during {phase}: {children}")
        print(f"Desktop native stop during {phase}: {children} reaped in {monotonic() - started:.3f}s")

    def restart_and_close_native_study(self, process, window, stopped, restarted_children):
        self.click(window, 1038, 337)  # Analyze the position again
        resumed = self.wait_for(process, restarted_children, "Native analysis did not restart")
        self.assertTrue(stopped.keys().isdisjoint(resumed))
        self.close_app(process, window, resumed)
        print(f"Desktop native analysis closed during restart: {resumed}")

    def wait_for_saved_native_study(self, process, directory, window, predicate, message):
        data_dir = directory / "ユーザーデータ" / "ReversiEX"

        def check():
            for path in data_dir.glob("study-*.analysis.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                    continue
                for entry in record["evaluations"]:
                    if entry["profile"]["engine_id"] == "egaroucid" and predicate(entry["result"]):
                        return entry
            return None

        return self.save_and_wait(process, window, check, message)

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GAME"), "opt-in full desktop game")
    def test_stop_and_close_native_study(self):
        # Use a definite bridge variant so the transient Generic CPU probe cannot satisfy the wait.
        variant = os.environ.get("REVERSI_EX_SMOKE_NATIVE_VARIANT", "generic")
        with self.launch(force_generic=variant == "generic") as (process, _):
            window = self.window(process)
            ui_pid = window_owner(window)
            self.click(window, 300, 320)  # Study from home, auto-analyzes with Egaroucid MASTER

            def preparing():
                return self.native_study_children(ui_pid, variant, searching=False)

            active = self.wait_for(process, preparing, "No cold native preparation child")
            self.stop_native_study(process, window, "cold preparation", active)
            self.restart_and_close_native_study(process, window, active, preparing)

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GAME"), "opt-in full desktop game")
    def test_stop_and_close_active_native_study(self):
        variant = os.environ.get("REVERSI_EX_SMOKE_NATIVE_VARIANT", "generic")
        with self.launch(force_generic=variant == "generic") as (process, directory):
            window = self.window(process)
            ui_pid = window_owner(window)
            self.click(window, 300, 320)  # Let the initial book lookup finish and warm the bridge.
            self.wait_for_saved_native_study(process, directory, window, lambda result: result["source"] == "book",
                                             "No saved native opening analysis")
            # Open the analysis profile, skip book and run the timed MASTER search.
            self.click_through(window, (920, 337), (640, 324), (924, 704))

            def searching():
                return self.native_study_children(ui_pid, variant, searching=True)

            active = self.wait_for(process, searching, "No active native study search")
            sleep(0.35)  # Let the initial shallow checkpoint reach the app before stopping.
            self.assertEqual(searching(), active, "Native search ended before the stop input")
            self.stop_native_study(process, window, "active search", active)
            checkpoint = self.wait_for_saved_native_study(
                process, directory, window,
                lambda result: result["source"] == "search" and result["status"] == "partial"
                and result["score"] is not None,
                "Stopped native analysis did not save a scored checkpoint",
            )
            print(f"Desktop native stop retained score {checkpoint['result']['score']}"
                  f" at depth {checkpoint['result']['depth']}")
            self.restart_and_close_native_study(process, window, active, searching)


@unittest.skipUnless(PACKAGE_ROOT, "opt-in Windows distribution integrity")
class WindowsPackageTests(unittest.TestCase):
    def test_zip_and_folder_match_their_manifest(self):
        import pefile  # Pinned by requirements-windows.lock.

        output = Path(PACKAGE_ROOT)
        folder = output / "ReversiEX"
        data = json.loads((folder / "package-manifest.json").read_text(encoding="utf-8"))
        expected = data["files"]
        self.assertEqual(data["schema"], 2)
        self.assertRegex(data["app_commit"], r"^[0-9a-f]{40}$")
        if source_commit := os.environ.get("REVERSI_EX_WINDOWS_COMMIT"):
            self.assertEqual(data["app_commit"], source_commit)
        version = data["app_version"]
        self.assertRegex(version, r"^[0-9]+\.[0-9]+\.[0-9]+$")
        product_version = tuple(map(int, version.split("."))) + (0,)
        with pefile.PE(str(folder / "ReversiEX.exe")) as executable:
            self.assertEqual(executable.FILE_HEADER.Machine, pefile.MACHINE_TYPE["IMAGE_FILE_MACHINE_AMD64"])
            strings = {}
            for group in executable.FileInfo:
                for resource in group:
                    if resource.Key == b"StringFileInfo":
                        for table in resource.StringTable:
                            strings.update(table.entries)
            self.assertEqual(strings[b"ProductName"], b"Reversi EX")
            self.assertEqual(strings[b"OriginalFilename"], b"ReversiEX.exe")
            for name in (b"ProductVersion", b"FileVersion"):
                self.assertEqual(strings[name].decode("ascii"), version)
            fixed = executable.VS_FIXEDFILEINFO[0]
            for ms, ls in ((fixed.ProductVersionMS, fixed.ProductVersionLS),
                           (fixed.FileVersionMS, fixed.FileVersionLS)):
                self.assertEqual((ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF), product_version)
            certificate = executable.OPTIONAL_HEADER.DATA_DIRECTORY[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]]
            self.assertEqual((certificate.VirtualAddress, certificate.Size), (0, 0))
        self.assertEqual(data["authenticode"], "unsigned")

        native = "_internal/native/egaroucid_bridge"
        lock = json.loads((folder / native / "asset-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(data["egaroucid_commit"], lock["upstream"]["commit"])
        self.assertEqual({f"{native}/build/{name}": digest for name, digest in lock["assets"].items()},
                         {name: digest for name, digest in expected.items() if name.startswith(f"{native}/build/resources/")})
        self.assertIn(f"{native}/build/egaroucid-bridge-generic.exe", expected)
        bridge_prefix = f"{native}/build/"
        bridges = {name.removeprefix(bridge_prefix) for name in expected
                   if name.startswith(f"{bridge_prefix}egaroucid-bridge-") and name.endswith(".exe")}
        self.assertCountEqual(data["egaroucid_binaries"], bridges)
        auto = "egaroucid-bridge-avx2.exe" in bridges
        self.assertEqual(data["distribution"], "auto" if auto else "generic")
        suffix = "" if auto else "-generic"
        archive_name = f"ReversiEX-v{version}-windows-x64{suffix}.zip"
        self.assertEqual(data["release_archive"], archive_name)
        self.assertIn("sources/bridge/build/upstream-src/engine/common.hpp", expected)
        self.assertIn("sources/egaroucid-upstream.zip", expected)
        self.assertIn("sources/pygame_ce-2.5.8.tar.gz", expected)
        self.assertIn("sources/packaging/build-windows.ps1", expected)
        self.assertIn("sources/packaging/package-windows.ps1", expected)
        for license_file in ("ReversiEX-MIT.txt", "Egaroucid-GPL-3.txt", "yu-roguelike-MIT.txt",
                             "BIZUDPGothic-OFL.txt", "CPython.txt", "pygame-ce-LGPL.txt",
                             "MiniRacer.txt", "MiniRacer-AUTHORS.md", "PyInstaller.txt", "Runtime-third-party.txt"):
            self.assertIn(f"licenses/{license_file}", expected)
        with zipfile.ZipFile(folder / "sources/egaroucid-upstream.zip") as upstream:
            self.assertEqual(upstream.comment.decode("ascii"), data["egaroucid_commit"])
            self.assertEqual(upstream.read("LICENSE"), (folder / "licenses/Egaroucid-GPL-3.txt").read_bytes())
        with zipfile.ZipFile(folder / "sources/reversi-ex.zip") as app:
            self.assertEqual(app.comment.decode("ascii"), data["app_commit"])
            source_files = set(app.namelist())
            self.assertEqual(tomllib.loads(app.read("pyproject.toml").decode("utf-8"))["project"]["version"], version)
            self.assertEqual(app.read("docs/WINDOWS_README.md"), (folder / "README.md").read_bytes())
            self.assertEqual(data["source_archive_exclusions"], ["tools/japanese-writing-toolkit"])
            self.assertFalse(any(name.startswith("tools/japanese-writing-toolkit/") for name in source_files))
            for name in ("build-windows.ps1", "package-windows.ps1"):
                self.assertEqual(app.read(f"tools/{name}"), (folder / "sources/packaging" / name).read_bytes())
            if "native/ex_core/ex_core.cpp" in source_files:
                core = data["ex_core"]
                self.assertEqual(core["source"], "native/ex_core/ex_core.cpp")
                self.assertEqual(core["binary"], "native/ex_core/reversi_ex_core.dll")
                self.assertEqual(core["compiler_target"], "x86_64-w64-mingw32")
                self.assertIn("-march=x86-64", core["flags"])
                self.assertEqual(core["binary_sha256"], expected[f"_internal/{core['binary']}"])
                with app.open(core["source"]) as handle:
                    self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), core["source_sha256"])
                with (folder / "_internal" / core["binary"]).open("rb") as handle:
                    self.assertEqual(handle.read(2), b"MZ")
                if "native/ex_core/midgame.inl" in source_files:
                    inputs = {
                        name for name in source_files if name.startswith("native/ex_core/")
                        and Path(name).suffix in {".cpp", ".cc", ".cxx", ".h", ".hpp", ".inl"}
                    }
                    self.assertEqual(set(core["sources"]), inputs)
                    for name in inputs:
                        with app.open(name) as handle:
                            self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), core["sources"][name])
                    variants = core["variants"]
                    self.assertEqual(variants["generic"], {
                        key: core[key] for key in ("binary", "binary_sha256", "flags")
                    })
                    generic_flags = core["flags"]
                    self.assertFalse(any(flag.startswith("-mavx") for flag in generic_flags))
                    if f"{native}/build/egaroucid-bridge-avx2.exe" in expected:
                        self.assertEqual(set(variants), {"generic", "avx2"})
                        optimized = variants["avx2"]
                        self.assertEqual(optimized["flags"], [*generic_flags, "-mavx2"])
                        self.assertEqual(optimized["binary"], "native/ex_core/reversi_ex_core_avx2.dll")
                        self.assertEqual(expected[f"_internal/{optimized['binary']}"], optimized["binary_sha256"])
                        with (folder / "_internal" / optimized["binary"]).open("rb") as handle:
                            self.assertEqual(handle.read(2), b"MZ")
                        info = data["ex_avx2_verification"]
                        self.assertIn(info["status"], ("verified", "host_unsupported"))
                        if info["status"] == "verified":
                            report = info["report"]
                            self.assertRegex(report["native_core"]["backend"], r"^ex-native-avx2-")
                            self.assertEqual(
                                json.dumps(report, sort_keys=True).replace("ex-native-avx2-", "ex-native-generic-"),
                                json.dumps(data["ex_verification"], sort_keys=True),
                            )
                    else:
                        self.assertEqual(set(variants), {"generic"})
                        self.assertNotIn("ex_avx2_verification", data)
            if "src/reversi_ex/ai/verification.py" in source_files:
                ex = data["ex_verification"]
                self.assertEqual(ex["engine_id"], "ex")
                self.assertCountEqual(ex["profiles"], ("very_easy", "easy", "normal", "hard", "very_hard", "master"))
                self.assertEqual(ex["checks"], {
                    "game": {"candidate_range": "best_move", "legal_count": 3, "move": [3, 4],
                             "value_kind": "exact_disc_difference", "score": -4},
                    "analysis": {"candidate_range": "all_candidates", "legal_count": 3, "move": [3, 4],
                                 "value_kind": "exact_disc_difference", "score": -4},
                })
                if "native/ex_core/ex_core.cpp" in source_files:
                    self.assertEqual(ex["native_core"], {
                        "backend": "ex-native-generic-v1", "score": -4, "move": [3, 4],
                    })
                if "native/ex_core/midgame.inl" in source_files:
                    self.assertEqual(ex["native_midgame"], {
                        "asset_id": "ex-v6-native-v3-1", "backend": "ex-native-generic-v2",
                        "game": {"depth": 3, "score": 109, "candidates": 1},
                        "analysis": {"depth": 3, "score": 109, "candidates": 4},
                    })
                if ("native/ex_core/ex_core.cpp" in source_files
                        and b"rex_core_search_endgame(" in app.read("native/ex_core/ex_core.cpp")):
                    self.assertEqual(ex["native_wdl"], {
                        "game": {"backend": "ex-native-generic-v2", "scope": "best_move", "scores": [1]},
                        "analysis": {"backend": "ex-native-generic-v2", "scope": "all_candidates", "scores": [1, 0, 0]},
                    })
                if "src/reversi_ex/ai/_learned_v4.py" in source_files:
                    experiment = ex["experimental"]
                    self.assertEqual(experiment["engine_version"], "ex-v5-experiment")
                    self.assertEqual(experiment["backends"], {
                        "game": "ex-native-generic-v1", "analysis": "ex-python",
                    })
                    self.assertRegex(experiment["asset_id"], r"^sha256:[0-9a-f]{64}$")
        native_build = json.loads((folder / "sources/bridge/build-manifest.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(native_build["upstream_source_prefix"], "egaroucid-upstream/src")
        for name, digest in native_build["binaries"].items():
            packaged = f"{native}/build/{name}"
            if packaged in expected:
                self.assertEqual(expected[packaged], digest, name)

        sums = [line.split("  ", 1) for line in (output / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()]
        self.assertCountEqual([name for _, name in sums], [
            archive_name, "ReversiEX/ReversiEX.exe", "ReversiEX/package-manifest.json",
        ])
        for digest, name in sums:
            with (output / name).open("rb") as handle:
                self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), digest, name)
            if name == "ReversiEX/package-manifest.json":
                expected["package-manifest.json"] = digest
        self.assertEqual({path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()},
                         set(expected))
        with zipfile.ZipFile(output / archive_name) as archive:
            self.assertCountEqual([info.filename for info in archive.infolist() if not info.is_dir()],
                                  [f"ReversiEX/{name}" for name in expected])
            for name, digest in expected.items():
                with (folder / name).open("rb") as handle:
                    self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), digest, name)
                with archive.open(f"ReversiEX/{name}") as handle:
                    self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), digest, name)
