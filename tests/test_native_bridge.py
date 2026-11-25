"""RX10 integration tests. See native/egaroucid_bridge/README.md to build and opt in."""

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

from reversi_ex.ai import native


BRIDGE_DIR = Path(__file__).resolve().parents[1] / "native" / "egaroucid_bridge"
BUILD = Path(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_BUILD", BRIDGE_DIR / "build")).resolve()
BRIDGE = BUILD / "egaroucid-bridge-generic.exe"
CONSOLE = BUILD / "egaroucid-console-generic.exe"
AVX2_BRIDGE = BUILD / "egaroucid-bridge-avx2.exe"
AVX2_CONSOLE = BUILD / "egaroucid-console-avx2.exe"
INITIAL = "." * 27 + "WB......BW" + "." * 27
WHITE_TRANSCRIPT = ("f5", "f6", "e6", "f4", "g6", "d7", "c3")
WHITE = "..................B........BWW.....BBW......WBB....W............"
SLOW = ".WWWW...WWWW.....WBWW...W.WBW....WWWBB...BWBW...WBBBBB..WB.BW..."
MIXED_BOOK = "...........................WB......WB......WB..................."


class BridgeProbe:
    """Exercise the local subprocess protocol without introducing an application worker."""

    def __init__(self, executable):
        self.messages = Queue()
        self.child = subprocess.Popen(
            [executable], cwd=BUILD, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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


def console(executable, commands, *options):
    run = subprocess.run(
        [executable, "-t", "1", *options], input="\n".join([*commands, "quit", ""]),
        cwd=BUILD, encoding="utf-8", capture_output=True, timeout=15, check=True,
    )
    if "[ERROR]" in run.stderr:
        raise AssertionError(run.stderr)
    return run.stdout.strip()


def gtp(executable, commands):
    stdout = console(
        executable, [f"{index} {command}" for index, command in enumerate(commands, start=1)],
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


def console_hints(executable, commands, *options):
    # Console's first row is a header. Use its move and score columns.
    scores = {}
    for row in console(executable, commands, "-q", "-m", "3", *options).splitlines()[1:]:
        columns = row.split("|")
        move, value = columns[3].strip(), int(columns[4])
        if move in scores:
            raise AssertionError(f"Duplicate Console hint for {move}")
        scores[move] = value
    return scores


def gtp_board(response):
    rows = response.splitlines()[1:]
    if len(rows) != 8:
        raise AssertionError(f"Expected eight GTP board rows: {response!r}")
    return "".join("".join(row.split()[1:]) for row in rows).translate(str.maketrans("XO", "BW"))


def file_sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@unittest.skipUnless(os.environ.get("REVERSI_EX_NATIVE_BRIDGE_TEST") == "1", "needs the pinned bridge builds")
class NativeBridgeTest(unittest.TestCase):
    bridge = BRIDGE
    console = CONSOLE
    cpu_target = "Generic"

    @classmethod
    def setUpClass(cls):
        manifest = json.loads((BUILD / "build-manifest.json").read_text(encoding="utf-8-sig"))
        cls.lock = json.loads((BRIDGE_DIR / "asset-lock.json").read_text(encoding="utf-8"))
        if manifest["upstream_commit"] != cls.lock["upstream"]["commit"]:
            raise AssertionError("Rebuild against the pinned Egaroucid commit")
        if manifest["assets"] != cls.lock["assets"]:
            raise AssertionError("Rebuild with the pinned assets")
        for cpu, flags in (("Generic", ["-DHAS_NO_AVX2"]), ("AVX2", ["-mavx2", "-mbmi", "-mbmi2", "-mpopcnt"])):
            build = manifest["variants"][cpu.lower()]
            if build["cpu_target"] != f"Windows x86-64 {cpu}" or not set(flags) <= set(build["flags"]):
                raise AssertionError(f"Rebuild with the pinned {cpu} target flags")
        checks = {
            BRIDGE_DIR / "bridge.cpp": manifest["bridge_source_sha256"],
            BRIDGE_DIR / "build.ps1": manifest["bridge_recipe_sha256"],
            BUILD / "upstream-src/engine/common.hpp": manifest["bridge_engine_common_sha256"],
            BRIDGE_DIR / "console_reference.cpp": manifest["console_adapter_sha256"],
            **{path: manifest["binaries"][path.name] for path in (BRIDGE, CONSOLE, AVX2_BRIDGE, AVX2_CONSOLE)},
            **{BUILD / asset: digest for asset, digest in cls.lock["assets"].items()},
        }
        for path, expected in checks.items():
            if file_sha(path) != expected:
                raise AssertionError(f"Rebuild with the current source and pinned assets: {path}")
        if cls.cpu_target == "AVX2" and not native._supports_avx2(BUILD):
            raise unittest.SkipTest("AVX2 target instructions or OS state are unavailable")

    def assert_ready(self, probe):
        self.assertEqual(probe.receive(), {
            "event": "ready", "protocol": 3, "engine_id": "egaroucid", "search_revision": "egaroucid-bridge-r2",
            "engine_version": self.lock["upstream"]["commit"], "cpu_target": self.cpu_target,
            "levels": [1, 3, 6, 10, 18], "time_iterative": True,
        })

    def start_search(self, probe, job, board, turn, level, budget_ms, book=None):
        use_book = level in (None, 18) if book is None else book
        if use_book:
            probe.send(op="prepare", job_id=job, book=True)
            self.assertEqual(probe.receive(), {"event": "prepared", "job_id": job, "book": True})
        method = "time_iterative" if level is None else "level_capped"
        profile = {"method": method, "level": level, "book": use_book,
                   "book_accuracy": 0 if use_book else None}
        probe.send(op="analyze", job_id=job, board=board, turn=turn, level=level, method=method,
                   budget_ms=budget_ms, book=use_book)
        self.assertEqual(probe.receive(), {"event": "started", "job_id": job, "profile": profile})
        return profile

    def search(self, probe, job, board, turn, level, budget_ms=4000, status="complete", book=None):
        profile = self.start_search(probe, job, board, turn, level, budget_ms, book)
        deadline = monotonic() + (budget_ms / 1000) + 1
        completed = []
        while True:
            result = probe.receive(deadline)
            self.assertEqual(result["job_id"], job)
            if result["event"] == "done":
                allowed = (status,) if isinstance(status, str) else status
                self.assertIn(result["status"], allowed)
                break
            self.assertEqual((result["event"], result["profile"]), ("completed", profile))
            completed.append(result)
        return completed

    def test_normal_preliminary_uses_pinned_one_ply_scores_on_irregular_starts(self):
        # A pass after f4, a wipeout, a both-colours early ending, and four tied moves.
        empty = "........"
        cases = (
            ([".BB.W...", "W..B....", ".WW.W..."] + [empty] * 5, {"b4": 2, "f4": -2}),
            (["BW.B...."] + [empty] * 6 + ["B......."], {"c1": 64}),
            (["BW.B...."] + [empty] * 6 + ["B......W"], {"c1": -1}),
            (["B.......", empty, empty, "...WB...", "...BW...", empty, empty, ".......B"],
             {"d3": -2, "c4": -2, "f5": -2, "e6": -2}),
        )
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            for index, (rows, expected) in enumerate(cases):
                stages = self.search(probe, f"unusual-{index}", "".join(rows), "B", 6)
                first, final = stages[0], stages[-1]
                self.assertTrue(first["preliminary"] and first["all_candidates"])
                self.assertEqual(first["score"]["bound"], "unreported")
                self.assertEqual({(c["depth"], c["mpc_percent"]) for c in first["candidates"]}, {(1, 100)})
                self.assertEqual({c["move"]: c["score"]["value"] for c in first["candidates"]}, expected)
                self.assertTrue(final["all_candidates"])
                self.assertFalse(final["preliminary"])

    def test_fixed_console_position_search_and_book(self):
        play = [f"play {('black', 'white')[index % 2]} {move}" for index, move in enumerate(WHITE_TRANSCRIPT)]
        replies = gtp(self.console, [
            "gogui-rules_legal_moves", *play, "showboard",
            "gogui-rules_legal_moves", "gogui-rules_side_to_move",
        ])
        first = replies[0]
        white_state, white_legal, white_turn = replies[-3:]
        self.assertEqual(gtp_board(white_state), WHITE)
        self.assertEqual(white_turn, "white")
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            for board, turn, expected in ((INITIAL, "B", first), (WHITE, "W", white_legal)):
                probe.send(op="inspect", job_id=turn, board=board, turn=turn)
                position = probe.receive()
                self.assertEqual((position["event"], position["job_id"]), ("position", turn))
                self.assertEqual(set(position["legal_moves"]), set(expected.lower().split()))
            for level in (1, 3, 6, 10):
                with self.subTest(level=level):
                    stages = self.search(probe, f"level-{level}", WHITE, "W", level)
                    if level == 6:
                        shallow, result, comparison = stages
                        self.assertTrue(shallow["preliminary"])
                        self.assertEqual((shallow["depth"], shallow["all_candidates"]), (1, True))
                        self.assertEqual({item["move"]: item["score"]["value"] for item in shallow["candidates"]},
                                         console_hints(self.console, [f"setboard {WHITE} W", "hint 64"], "-nobook", "-l", "1"))
                    else:
                        result, comparison = stages
                    self.assertEqual(result["depth"], level)
                    self.assertEqual(result["mpc_percent"], 100)
                    self.assertTrue(comparison["all_candidates"])
                    self.assertEqual({item["move"] for item in comparison["candidates"]},
                                     set(white_legal.lower().split()))
                    self.assertEqual({(item["depth"], item["mpc_percent"]) for item in comparison["candidates"]},
                                     {(level, 100)})
                    if level == 1:
                        self.assertEqual(
                            {item["move"]: item["score"]["value"] for item in comparison["candidates"]},
                            console_hints(self.console, [f"setboard {WHITE} W", "hint 64"], "-nobook", "-l", "1"),
                        )
                    expected_move, expected_value = console(
                        self.console, [f"setboard {WHITE} W", "go"],
                        "-q", "-showvalue", "-m", "3", "-nobook", "-l", str(level),
                    ).split()
                    self.assertEqual(result["move"], expected_move)
                    self.assertIn(result["move"], white_legal.lower().split())
                    self.assertEqual(result["score"], {
                        "kind": "egaroucid_disc_difference", "unit": "disc", "policy": "winner_gets_empties",
                        "perspective": "side_to_move", "source": "search", "bound": "unreported",
                        "value": int(expected_value),
                    })
                    after, side = gtp(self.console, [*play, f"play white {result['move']}", "showboard",
                                       "gogui-rules_side_to_move"])[-2:]
                    self.assertEqual(result["after_board"], gtp_board(after))
                    self.assertEqual((result["after_turn"], side), ("B", "black"))

            [book] = self.search(probe, "book", INITIAL, "B", 18)
            expected_move, expected_value = console(
                self.console, ["go"], "-q", "-showvalue", "-m", "3", "-l", "18",
            ).split()
            # The reference may choose any symmetric opening book move.
            self.assertIn(expected_move, first.lower().split())
            self.assertIn(book["move"], first.lower().split())
            self.assertEqual(book["score"]["value"], int(expected_value))
            self.assertEqual(book["score"]["source"], "book")
            self.assertEqual((book["depth"], book["mpc_percent"]), (None, None))
            self.assertTrue(all(item["score"]["source"] == "book" for item in book["candidates"]))
            self.assertEqual(
                {item["move"]: item["score"]["value"] for item in book["candidates"]},
                console_hints(self.console, ["hint 4"], "-l", "18"),
            )
            self.assertTrue(any(len(item["pv"]) > 1 for item in book["candidates"]))
            [master_book] = self.search(probe, "master-book", INITIAL, "B", None)
            self.assertEqual(master_book["score"], book["score"])
            self.assertEqual(probe.shutdown(), 0)

    def test_rejects_invalid_search_without_losing_protocol_sync(self):
        cases = [
            ({"board": "#" + INITIAL[1:]}, "invalid_position"),
            ({"turn": "?"}, "invalid_position"),
            ({"board": INITIAL[:-1]}, "invalid_position"),
            ({"level": 2}, "unsupported_level"),
            ({"level": 1.0}, "unsupported_level"),
            ({"method": "time_iterative"}, "unsupported_level"),
            ({"budget_ms": 0}, "invalid_budget"),
            ({"book": 1}, "invalid_request"),
            ({"book": True}, "unsupported_book_policy"),
            ({"score_policy": "actual_disc_difference"}, "invalid_request"),
            ({"board": "BW" + "." * 62}, "outside_eval_domain"),
            ({"board": ".B" + "W" * 62}, "pass_required"),
            ({"board": "B" * 63 + "."}, "terminal_position"),
        ]
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            probe.child.stdin.write("{malformed\n")
            probe.child.stdin.flush()
            self.assertEqual(probe.receive(), {"event": "error", "job_id": None, "code": "invalid_request"})
            for index, (changes, code) in enumerate(cases):
                with self.subTest(code=code, changes=changes):
                    job = f"rejected-{index}"
                    request = {"op": "analyze", "job_id": job, "board": INITIAL, "turn": "B",
                               "level": 1, "method": "level_capped", "budget_ms": 100, "book": False}
                    probe.send(**(request | changes))
                    self.assertEqual(probe.receive(), {"event": "error", "job_id": job, "code": code})
            self.search(probe, "valid-after-errors", INITIAL, "B", 1)
            self.assertEqual(probe.shutdown(), 0)

    def test_book_accuracy_zero_compares_outside_matches(self):
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            shallow, result = self.search(probe, "mixed", MIXED_BOOK, "B", 18, budget_ms=9000)
            self.assertTrue(shallow["preliminary"])
            self.assertFalse(result["preliminary"])
            expected_move, expected_value = console(
                self.console, [f"setboard {MIXED_BOOK} B", "go"], "-q", "-showvalue", "-m", "3", "-l", "18",
            ).split()
            self.assertEqual((result["move"], result["score"]["value"]), (expected_move, int(expected_value)))
            self.assertEqual(result["score"]["source"], "book")
            outside = [item for item in result["candidates"] if item["score"]["source"] == "search"]
            self.assertGreater(len(outside), 1)
            self.assertEqual({(item["depth"], item["mpc_percent"]) for item in outside}, {(18, 74)})

    def test_level18_deadline_preserves_a_shallow_comparison(self):
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            stages = self.search(probe, "capped", SLOW, "W", 18, budget_ms=250, status="timeout")
            self.assertTrue(stages[0]["preliminary"])
            self.assertTrue(stages[0]["all_candidates"])
            self.assertEqual(stages[0]["depth"], 1)
            self.assertTrue(all(stage["profile"]["level"] == 18 for stage in stages))

    def test_book_off_never_uses_loaded_book_for_either_high_profile(self):
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            booked = self.search(probe, "book", INITIAL, "B", None)[0]
            self.assertEqual(booked["score"]["source"], "book")
            for level in (18, None):
                with self.subTest(level=level):
                    stages = self.search(probe, "bookless", INITIAL, "B", level, budget_ms=500,
                                         status=("complete", "timeout"), book=False)
                    self.assertTrue(stages)
                    self.assertTrue(all(candidate["score"]["source"] == "search"
                                        for stage in stages for candidate in stage["candidates"]))

    def test_missing_eval_and_hash_fail_before_ready_and_book_fails_on_request(self):
        stages = [
            ("hash_initialization_failed", ["resources/hash/hash25.eghs"]),
            ("eval_initialization_failed", ["resources/eval.egev2", "resources/eval_move_ordering_end.egev"]),
        ]
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            for code, add_assets in stages:
                with self.subTest(code=code):
                    run = subprocess.run(
                        [self.bridge], cwd=directory, input="", capture_output=True,
                        encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertNotEqual(run.returncode, 0)
                    self.assertEqual(json.loads(run.stdout), {"event": "error", "job_id": None, "code": code})
                for asset in add_assets:
                    destination = Path(directory) / asset
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(BUILD / asset, destination)
            run = subprocess.run(
                [self.bridge], cwd=directory, input='{"op":"prepare","job_id":"book","book":true}\n',
                capture_output=True, encoding="utf-8", timeout=10, check=True,
            )
            ready, missing = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(ready["event"], "ready")
            self.assertEqual(missing, {"event": "error", "job_id": "book", "code": "book_initialization_failed"})

    def test_master_deadline_cooperative_cancel_and_tt_isolation(self):
        with BridgeProbe(self.bridge) as probe:
            self.assert_ready(probe)
            baseline = self.search(probe, "baseline", SLOW, "W", 3)[-1]
            iterations = self.search(probe, "deadline", SLOW, "W", None, budget_ms=700, status="timeout")
            depths = [item["depth"] for item in iterations]
            self.assertEqual(depths, sorted(set(depths)))
            self.assertGreater(depths[-1], 1)
            self.assertTrue(all(item["all_candidates"] for item in iterations))

            self.start_search(probe, "cancel", SLOW, "W", None, 5000)
            checkpoint = probe.receive()
            self.assertEqual((checkpoint["event"], checkpoint["job_id"]), ("completed", "cancel"))
            probe.send(op="analyze", job_id="overlap", board=INITIAL, turn="B", level=1,
                       method="level_capped", budget_ms=1000, book=False)
            while (event := probe.receive())["event"] == "completed":
                self.assertEqual(event["job_id"], "cancel")
            self.assertEqual(event, {"event": "error", "job_id": "overlap", "code": "busy"})
            probe.send(op="cancel", job_id="unrelated")
            probe.send(op="cancel", job_id="cancel")
            stop_started = monotonic()
            while (event := probe.receive(stop_started + 1))["event"] == "completed":
                self.assertEqual(event["job_id"], "cancel")
            self.assertEqual(event, {"event": "done", "job_id": "cancel", "status": "cancelled"})
            print(f"RX10 cooperative cancel ack_ms={(monotonic() - stop_started) * 1000:.0f} depth={depths[-1]}")
            self.assertIsNone(probe.child.poll())
            recovered = self.search(probe, "after", SLOW, "W", 3)[-1]
            self.assertEqual(recovered, baseline | {"job_id": "after"})
            self.assertEqual(probe.shutdown(), 0)


class Avx2NativeBridgeTest(NativeBridgeTest):
    bridge = AVX2_BRIDGE
    console = AVX2_CONSOLE
    cpu_target = "AVX2"


if __name__ == "__main__":
    unittest.main()
