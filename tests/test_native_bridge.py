"""RX01 integration tests. See native/egaroucid_bridge/README.md to build and opt in."""

import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import tempfile
from threading import Thread
from time import monotonic
import unittest


BRIDGE_DIR = Path(__file__).resolve().parents[1] / "native" / "egaroucid_bridge"
BUILD = BRIDGE_DIR / "build"
BRIDGE = BUILD / "egaroucid-bridge-generic.exe"
CONSOLE = BUILD / "egaroucid-console-generic.exe"
INITIAL = "." * 27 + "WB......BW" + "." * 27
WHITE_TRANSCRIPT = ("f5", "f6", "e6", "f4", "g6", "d7", "c3")
WHITE = "..................B........BWW.....BBW......WBB....W............"
SLOW = ".WWWW...WWWW.....WBWW...W.WBW....WWWBB...BWBW...WBBBBB..WB.BW..."


class BridgeProbe:
    """Exercise the local subprocess protocol without introducing an application worker."""

    def __init__(self):
        self.messages = Queue()
        self.child = subprocess.Popen(
            [BRIDGE], cwd=BUILD, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        self.reader = Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def read_stdout(self):
        for line in self.child.stdout:
            self.messages.put((monotonic(), line))
        self.messages.put((monotonic(), None))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.reap()
        self.reader.join(timeout=5)
        self.child.stdin.close()
        self.child.stdout.close()

    def reap(self):
        if self.child.poll() is None:
            self.child.kill()
        return self.child.wait(timeout=5)

    def send(self, **request):
        self.child.stdin.write(json.dumps(request) + "\n")
        self.child.stdin.flush()

    def receive(self, deadline=None):
        if deadline is None:
            deadline = monotonic() + 10
        received_at, line = self.messages.get(timeout=max(0, deadline - monotonic()))
        if received_at > deadline:
            raise Empty
        if line is None:
            raise AssertionError(f"Bridge closed stdout, process status {self.child.poll()}")
        return json.loads(line)

    def shutdown(self):
        self.send(op="shutdown")
        if self.receive() != {"event": "bye"}:
            raise AssertionError("Bridge failed to acknowledge shutdown")
        return self.child.wait(timeout=5)


def console(commands, *options):
    run = subprocess.run(
        [CONSOLE, "-t", "1", *options], input="\n".join([*commands, "quit", ""]),
        cwd=BUILD, encoding="utf-8", capture_output=True, timeout=15, check=True,
    )
    if "[ERROR]" in run.stderr:
        raise AssertionError(run.stderr)
    return run.stdout.strip()


def gtp(commands):
    stdout = console(
        [f"{index} {command}" for index, command in enumerate(commands, start=1)],
        "-gtp", "-nobook",
    )
    replies = {}
    for block in re.split(r"\n\s*\n", stdout):
        match = re.fullmatch(r"=(\d+)(.*)", block, re.DOTALL)
        if match:
            replies[int(match[1])] = match[2].strip()
        elif block != "=":  # Unnumbered quit.
            raise AssertionError(f"Unexpected GTP reply: {block!r}")
    return [replies[index] for index in range(1, len(commands) + 1)]


def gtp_board(response):
    rows = response.splitlines()[1:]
    if len(rows) != 8:
        raise AssertionError(f"Expected eight GTP board rows: {response!r}")
    return "".join("".join(row.split()[1:]) for row in rows).translate(str.maketrans("XO", "BW"))


def file_sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@unittest.skipUnless(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned Generic build")
class NativeBridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = json.loads((BUILD / "build-manifest.json").read_text(encoding="utf-8-sig"))
        cls.lock = json.loads((BRIDGE_DIR / "asset-lock.json").read_text(encoding="utf-8"))
        if manifest["upstream_commit"] != cls.lock["upstream"]["commit"]:
            raise AssertionError("Rebuild against the pinned Egaroucid commit")
        if manifest["cpu_target"] != "Windows x86-64 Generic" or manifest["assets"] != cls.lock["assets"]:
            raise AssertionError("Rebuild with the pinned Generic build recipe")
        checks = {
            BRIDGE_DIR / "bridge.cpp": manifest["bridge_source_sha256"],
            BRIDGE_DIR / "console_reference.cpp": manifest["console_adapter_sha256"],
            BRIDGE: manifest["binaries"][BRIDGE.name],
            CONSOLE: manifest["binaries"][CONSOLE.name],
            **{BUILD / asset: digest for asset, digest in cls.lock["assets"].items()},
        }
        for path, expected in checks.items():
            if file_sha(path) != expected:
                raise AssertionError(f"Rebuild with the current source and pinned assets: {path}")

    def assert_ready(self, probe):
        self.assertEqual(probe.receive(), {
            "event": "ready", "protocol": 1, "engine_id": "egaroucid",
            "engine_version": self.lock["upstream"]["commit"], "cpu_target": "Generic",
            "levels": [1, 3, 18], "book_loaded": True,
        })

    def search(self, probe, job, board, turn, level):
        deadline = monotonic() + 8
        probe.send(op="analyze", job_id=job, board=board, turn=turn, level=level)
        completed = []
        for stage in ([1, 18] if level == 18 else [level]):
            self.assertEqual(probe.receive(deadline), {
                "event": "started", "job_id": job, "level": stage, "book": stage == 18,
            })
            result = probe.receive(deadline)
            self.assertEqual((result["event"], result["job_id"]), ("completed", job))
            self.assertEqual(result["profile"], {
                "method": "level_capped", "level": stage, "book": stage == 18,
            })
            completed.append(result)
        self.assertEqual(probe.receive(deadline), {"event": "done", "job_id": job})
        return completed

    def test_fixed_console_position_search_and_book(self):
        play = [f"play {('black', 'white')[index % 2]} {move}" for index, move in enumerate(WHITE_TRANSCRIPT)]
        replies = gtp([
            "gogui-rules_legal_moves", *play, "showboard",
            "gogui-rules_legal_moves", "gogui-rules_side_to_move",
        ])
        first = replies[0]
        white_state, white_legal, white_turn = replies[-3:]
        self.assertEqual(gtp_board(white_state), WHITE)
        self.assertEqual(white_turn, "white")
        with BridgeProbe() as probe:
            self.assert_ready(probe)
            for board, turn, expected in ((INITIAL, "B", first), (WHITE, "W", white_legal)):
                probe.send(op="inspect", job_id=turn, board=board, turn=turn)
                position = probe.receive()
                self.assertEqual((position["event"], position["job_id"]), ("position", turn))
                self.assertEqual(set(position["legal_moves"]), set(expected.lower().split()))
            for level in (1, 3):
                with self.subTest(level=level):
                    [result] = self.search(probe, f"level-{level}", WHITE, "W", level)
                    self.assertEqual(result["depth"], level)
                    self.assertEqual(result["mpc_percent"], 100)
                    expected_move, expected_value = console(
                        [f"setboard {WHITE} W", "go"],
                        "-q", "-showvalue", "-m", "3", "-nobook", "-l", str(level),
                    ).split()
                    self.assertEqual(result["move"], expected_move)
                    self.assertIn(result["move"], white_legal.lower().split())
                    self.assertEqual(result["score"], {
                        "kind": "egaroucid_disc_difference", "unit": "disc", "policy": "winner_gets_empties",
                        "perspective": "side_to_move", "source": "search", "bound": "unreported",
                        "value": int(expected_value),
                    })
                    after, side = gtp([*play, f"play white {result['move']}", "showboard",
                                       "gogui-rules_side_to_move"])[-2:]
                    self.assertEqual(result["after_board"], gtp_board(after))
                    self.assertEqual((result["after_turn"], side), ("B", "black"))

            shallow, book = self.search(probe, "book", INITIAL, "B", 18)
            expected_move, expected_value = console(
                ["go"], "-q", "-showvalue", "-m", "3", "-l", "18",
            ).split()
            # The reference may choose any symmetric opening book move.
            self.assertIn(expected_move, first.lower().split())
            self.assertIn(book["move"], first.lower().split())
            self.assertEqual(book["score"]["value"], int(expected_value))
            self.assertEqual((shallow["score"]["source"], book["score"]["source"]), ("search", "book"))
            self.assertIsNone(book["depth"])
            [after_book] = self.search(probe, "clear-after-book", INITIAL, "B", 1)
            self.assertEqual(after_book["depth"], 1)
            self.assertEqual(after_book["score"], shallow["score"])
            self.assertEqual(probe.shutdown(), 0)

    def test_rejects_invalid_search_without_losing_protocol_sync(self):
        cases = [
            ({"board": "#" + INITIAL[1:]}, "invalid_position"),
            ({"turn": "?"}, "invalid_position"),
            ({"board": INITIAL[:-1]}, "invalid_position"),
            ({"level": 2}, "unsupported_level"),
            ({"level": 1.0}, "unsupported_level"),
            ({"score_policy": "actual_disc_difference"}, "invalid_request"),
            ({"board": "BW" + "." * 62}, "outside_eval_domain"),
            ({"board": ".B" + "W" * 62}, "pass_required"),
            ({"board": "B" * 63 + "."}, "terminal_position"),
        ]
        with BridgeProbe() as probe:
            self.assert_ready(probe)
            probe.child.stdin.write("{malformed\n")
            probe.child.stdin.flush()
            self.assertEqual(probe.receive(), {"event": "error", "job_id": None, "code": "invalid_request"})
            for index, (changes, code) in enumerate(cases):
                with self.subTest(code=code, changes=changes):
                    job = f"rejected-{index}"
                    request = {"op": "analyze", "job_id": job, "board": INITIAL, "turn": "B", "level": 1}
                    probe.send(**(request | changes))
                    self.assertEqual(probe.receive(), {"event": "error", "job_id": job, "code": code})
            self.search(probe, "valid-after-errors", INITIAL, "B", 1)
            self.assertEqual(probe.shutdown(), 0)

    def test_missing_assets_fail_before_ready(self):
        stages = [
            ("hash_initialization_failed", ["resources/hash/hash25.eghs"]),
            ("eval_initialization_failed", ["resources/eval.egev2", "resources/eval_move_ordering_end.egev"]),
            ("book_initialization_failed", []),
        ]
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            for code, add_assets in stages:
                with self.subTest(code=code):
                    run = subprocess.run(
                        [BRIDGE], cwd=directory, input="", capture_output=True,
                        encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertNotEqual(run.returncode, 0)
                    self.assertEqual(json.loads(run.stdout), {"event": "error", "job_id": None, "code": code})
                for asset in add_assets:
                    destination = Path(directory) / asset
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(BUILD / asset, destination)

    def test_deadline_and_cancel_reap_and_resync(self):
        for reason in ("deadline", "cancel"):
            with self.subTest(reason=reason), BridgeProbe() as probe:
                self.assert_ready(probe)
                start = monotonic()
                deadline = start + 1
                probe.send(op="analyze", job_id=reason, board=SLOW, turn="W", level=18)
                self.assertEqual(probe.receive(deadline), {
                    "event": "started", "job_id": reason, "level": 1, "book": False,
                })
                checkpoint = probe.receive(deadline)
                self.assertEqual((checkpoint["event"], checkpoint["job_id"]), ("completed", reason))
                self.assertEqual(checkpoint["profile"]["level"], 1)
                self.assertEqual(probe.receive(deadline), {
                    "event": "started", "job_id": reason, "level": 18, "book": True,
                })
                if reason == "deadline":
                    with self.assertRaises(Empty):
                        probe.receive(deadline)
                old_pid = probe.child.pid
                stop_start = monotonic()
                self.assertIsNone(probe.child.poll())
                self.assertNotEqual(probe.reap(), 0)
                print(f"RX01 {reason} pid={old_pid} checkpoint={checkpoint['move']}"
                      f" total_ms={(monotonic() - start) * 1000:.0f}"
                      f" reap_ms={(monotonic() - stop_start) * 1000:.0f}")

                with BridgeProbe() as restarted:
                    self.assert_ready(restarted)
                    self.assertNotEqual(restarted.child.pid, old_pid)
                    [result] = self.search(restarted, f"after-{reason}", WHITE, "W", 3)
                    self.assertEqual(result["depth"], 3)
                    self.assertEqual(result["after_turn"], "B")
                    self.assertNotEqual(result["after_board"], checkpoint["after_board"])
                    self.assertEqual(restarted.shutdown(), 0)


if __name__ == "__main__":
    unittest.main()
