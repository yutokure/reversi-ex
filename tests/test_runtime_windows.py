"""Opt-in desktop smoke tests. Set REVERSI_EX_SMOKE to source or an exe path."""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path
from time import monotonic, sleep

SMOKE_TARGET = os.environ.get("REVERSI_EX_SMOKE")
REPO = Path(__file__).resolve().parents[1]


if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    window_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (window_callback, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)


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
        if status == -1:
            raise ctypes.WinError(ctypes.get_last_error())
        return status == 258  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


@unittest.skipUnless(sys.platform == "win32" and SMOKE_TARGET, "opt-in Windows desktop smoke")
class WindowsRuntimeTests(unittest.TestCase):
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
        command = [sys.executable, "-m", "reversi_ex"] if source else [str(Path(SMOKE_TARGET).resolve())]
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("SDL_VIDEODRIVER", None)
        if source:
            env["PYTHONPATH"] = str(REPO / "src")
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory, "probe.json")
            process = subprocess.Popen(
                [*command, "--probe", kind, "--probe-report", str(report)],
                cwd=directory, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            window = None
            try:
                ready = self.wait_for_state(process, report, {"ready"})
                self.assertEqual(ready["video_driver"], "windows")
                self.assertEqual(ready["frozen"], not source)
                windows = visible_windows(ready["ui_pid"])
                self.assertEqual(len(windows), 1)
                window = windows[0]
                if mouse:
                    location = (290 << 16) | 155
                    post(window, 0x0200, 0, location)  # WM_MOUSEMOVE
                    post(window, 0x0201, 1, location)  # WM_LBUTTONDOWN
                    post(window, 0x0202, 0, location)  # WM_LBUTTONUP
                else:
                    post(window, 0x0100, 0x0D, 0x001C0001)  # WM_KEYDOWN, Return
                    post(window, 0x0101, 0x0D, 0xC01C0001)  # WM_KEYUP, Return

                states = {"running"} if close_pending else {"finished", "failed"}
                reply = self.wait_for_state(process, report, states)
                self.assertNotEqual(reply["ui_pid"], reply["worker_pid"])
                if close_pending:
                    self.assertTrue(process_is_alive(reply["worker_pid"]))
                else:
                    self.assertEqual(reply["state"], "finished", reply)
                post(window, 0x0010)  # WM_CLOSE
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertFalse(process_is_alive(reply["worker_pid"]))
                self.assertFalse(process_is_alive(reply["ui_pid"]))
                print(f"Desktop {kind} ({reply['state']}), UI {reply['ui_pid']}, worker {reply['worker_pid']}")
                return reply.get("result")
            finally:
                if process.poll() is None:
                    if window is not None:
                        user32.PostMessageW(window, 0x0010, 0, 0)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)

    def test_close_during_work_then_relaunch_and_complete(self):
        self.exercise("spawn", close_pending=True)
        self.assertEqual(self.exercise("spawn"), {"value": 338350})

    def test_mouse_drives_embedded_miniracer(self):
        self.assertEqual(self.exercise("miniracer", mouse=True), {"value": 42})

    @unittest.skipUnless(os.environ.get("REVERSI_EX_SMOKE_GENERATION"), "opt-in generation integration")
    def test_explicit_generation_probe(self):
        self.assertIsInstance(self.exercise("generation"), dict)
