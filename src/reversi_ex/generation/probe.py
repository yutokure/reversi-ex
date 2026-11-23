"""Run representative pinned dungeon-generation paths in a fresh V8 isolate."""

from ._runtime import generation_runtime


def run_probe() -> dict:
    """Return JSON-compatible RX01 evidence, including terrain and opening coordinates.

    This module-level function can run in a multiprocessing spawn child. Missing
    assets, runtime errors and unexpected generator selections propagate to the caller.
    """
    with generation_runtime(probe=True) as js:
        return js.call("runGenerationProbe", timeout_sec=2)
