"""Run representative pinned dungeon-generation paths in a fresh V8 isolate."""

import sys
from pathlib import Path

from py_mini_racer import MiniRacer


def run_probe() -> dict:
    """Return JSON-compatible RX01 evidence, including terrain and opening coordinates.

    This module-level function can run in a multiprocessing spawn child. Missing
    assets, runtime errors and unexpected generator selections propagate to the caller.
    """
    root = (
        Path(sys._MEIPASS)
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[3]
    )
    pack = root / "vendor" / "yu_roguelike_generation"
    with MiniRacer() as js:
        for name in ("upstream.js", "probe.js"):
            js.eval((pack / name).read_text(encoding="utf-8"), timeout_sec=2)
        return js.call("runGenerationProbe", timeout_sec=2)
