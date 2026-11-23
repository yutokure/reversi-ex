"""Load the pinned generation pack inside a dedicated spawn child."""

import sys
from collections.abc import Iterator
from contextlib import chdir, contextmanager
from pathlib import Path

from py_mini_racer import MiniRacer


def initialize_windows_v8() -> None:
    if sys.platform != "win32":
        return

    import py_mini_racer

    bundle_root = getattr(sys, "_MEIPASS", None)
    asset_root = Path(bundle_root) if bundle_root else Path(py_mini_racer.__file__).parent.parent
    if str(asset_root).isascii():
        return

    # MiniRacer 0.14.1 passes V8's ICU filename as a narrow string.
    # In the child, initialize using a relative filename and restore its cwd.
    with chdir(asset_root):
        sys._MEIPASS = "."
        try:
            py_mini_racer.init_mini_racer(ignore_duplicate_init=True)
        finally:
            if bundle_root is None:
                del sys._MEIPASS
            else:
                sys._MEIPASS = bundle_root


@contextmanager
def generation_runtime(*, probe: bool = False) -> Iterator[MiniRacer]:
    root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[3]
    pack = root / "vendor" / "yu_roguelike_generation"
    initialize_windows_v8()
    with MiniRacer() as runtime:
        for name in ("upstream.js", "generation.js", "dungeontypes/manifest.json.js"):
            runtime.eval((pack / name).read_text(encoding="utf-8"), timeout_sec=2)
        for name in runtime.call("generationAddonEntries", timeout_sec=2):
            runtime.eval((pack / name).read_text(encoding="utf-8"), timeout_sec=2)
        if probe:
            runtime.eval((pack / "probe.js").read_text(encoding="utf-8"), timeout_sec=2)
        yield runtime
