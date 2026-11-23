import hashlib
import json
import os
import subprocess
import unittest
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from time import monotonic, sleep

from py_mini_racer import JSEvalException

from reversi_ex.ai.worker import ProbeWorker
from reversi_ex.generation._runtime import generation_runtime
from reversi_ex.generation.probe import run_probe


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = "465c38e74a9cd9450c31bc2f9a09e75082e7ff6f"
# SHA-256 of LF-joined pre-opening terrain, plus (x, y, walls replaced) and RNG count.
# Recorded with --oracle using the original mixed dispatch and stage generation.
EXPECTED = {
    "field": ("079040e01f6baece1d21efb662b8e4813d7a1cf13ca9455c69bd01f261100d02", (5, 4, 0), 50),
    "rooms": ("e11202c0ecf2fc361a8a005e214536a45fb4ab83a088a306b3d70424c2724a0e", (2, 11, 0), 886),
    "grid": ("fdb8083bfcb922820d0a679ec870c5d0b0ffdd02e5508a598cf0e8431d62d426", (4, 3, 1), 2),
    "structure-mosaic": (
        "8c804d2ea2d06c543e4d720427dffb72cc251dfaac2ff3b52e27ad5964db5c51", (2, 9, 0), 76
    ),
    "geo-fixed-labyrinth": (
        "44202ee82c54479a2091c7d2adabab9f9a7773081bbc8b58dd840162d5a444d2", (1, 2, 0), 13
    ),
    "axis-gallery": (
        "5ef7c5697dfe8ff4a6a2a918027aa9989a0c5f6b4ead8f4068557047d772021b", (6, 5, 0), 120
    ),
}


def _floor_conversion():
    with generation_runtime(probe=True) as js:
        row, all_floors = js.execute("""
            (() => {
                function normalize(tiles) {
                    let terrain;
                    const dungeon = { generateStage: () => ({ tiles }) };
                    setupDungeon({ settings: { width: 8, height: 8 }, opts: { dungeon } },
                        (board) => { terrain = board.map((row) => row.slice()); });
                    return terrain;
                }
                return [normalize([[0, ' Room ', '00', { walkable: false, passable: true },
                    { solid: false }, { type: { id: 'hallway' } }, true, null]])[0], normalize([[1]])];
            })()
        """, timeout_sec=2)
        try:
            js.call("runSeededCase", {"generator_id": "cave", "width": 8, "height": 8, "seed": 1739}, timeout_sec=2)
        except JSEvalException as error:
            return row, all_floors, str(error)
        return row, all_floors, ""


class GenerationProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        worker = ProbeWorker("generation")
        try:
            deadline = monotonic() + 15
            while (reply := worker.poll()) is None:
                if monotonic() >= deadline:
                    raise AssertionError("No terminal generation probe reply")
                sleep(0.01)
            if reply["error"]:
                raise AssertionError(reply["error"])
            cls.report = reply["result"]
        finally:
            worker.close()
        cls.cases = {case["generator_id"]: case for case in cls.report["cases"]}

    def test_reference_terrain_and_opening(self):
        self.assertTrue(self.report["ok"])
        self.assertEqual(self.report["generator_version"], REFERENCE)
        self.assertEqual(self.report["profile"], "normalMixed")
        self.assertEqual(self.report["first_player"], "black")
        self.assertEqual(list(self.cases), list(EXPECTED))
        for generator, (expected_digest, expected_opening, draws) in EXPECTED.items():
            with self.subTest(generator=generator):
                case = self.cases[generator]
                terrain = case["terrain"]
                digest = hashlib.sha256("\n".join(terrain).encode("ascii")).hexdigest()
                self.assertEqual(digest, expected_digest)
                self.assertEqual(len(terrain), case["height"])
                self.assertEqual({len(row) for row in terrain}, {case["width"]})
                self.assertEqual(case["random_draws"], draws)
                x, y, walls = expected_opening
                self.assertEqual(case["opening"], {"x": x, "y": y, "walls_overwritten": walls})
                board = terrain.copy()
                board[y] = terrain[y][:x] + "WB" + terrain[y][x + 2:]
                board[y + 1] = terrain[y + 1][:x] + "BW" + terrain[y + 1][x + 2:]
                self.assertEqual(case["board"], board)

    def test_fixed_map_is_cropped_and_padded(self):
        case = self.cases["geo-fixed-labyrinth"]
        self.assertEqual(case["source_size"], [13, 7])
        self.assertEqual(case["terrain"][1], "#..........")
        self.assertEqual(case["terrain"][-2:], ["###########"] * 2)

    def test_floor_metadata_is_read_during_generation(self):
        self.assertEqual(self.cases["axis-gallery"]["meta_samples"], [
            {"floorColor": "#63e6be", "floorType": "vertical"},
            {"floorColor": "#ffa94d", "floorType": "horizontal"},
            {"floorColor": "#dee2ff"},  # The intersection cleared the earlier vertical type.
        ])

    def test_floor_conversion_and_unsupported_ticket(self):
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
            row, all_floors, error = pool.submit(_floor_conversion).result(timeout=15)
        self.assertEqual(row, [0, 0, 0, 2, 0, 0, 2, 2])
        self.assertEqual(all_floors, [[0] * 8 for _ in range(8)])
        self.assertIn("Unsupported normalMixed ticket 1", error)

    def test_spawn_runs_the_same_probe(self):
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
            self.assertEqual(pool.submit(run_probe).result(timeout=15), self.report)

    @unittest.skipUnless(os.environ.get("REVERSI_GENERATION_REFERENCE"), "pinned checkout not supplied")
    def test_matches_live_reference_oracle(self):
        output = subprocess.check_output([
            "node", str(ROOT / "tools" / "build-generation-pack.cjs"),
            os.environ["REVERSI_GENERATION_REFERENCE"], "--oracle",
        ], encoding="utf-8", timeout=45)
        self.assertEqual(json.loads(output), self.report["cases"])
