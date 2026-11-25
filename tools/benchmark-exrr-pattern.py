"""Time native incremental and leaf-rebuilt D0 on the same full-width tree."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
from runpy import run_path
from statistics import median
from time import monotonic

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.ai.pattern_native import search_pattern
from reversi_ex.ai.pattern_v6 import PatternModel

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = (
    ("tuning-standard-mid-most-mid-1", 4), ("tuning-rect-most-mid-1", 3),
    ("tuning-dungeon-most-mid-1", 3), ("tuning-sandbox-sparse-most-mid-1", 2),
    ("tuning-sandbox-dense-most-mid-1", 1), ("tuning-rect-least-mid-1", 3),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("--asset", type=Path, default=ROOT / "assets/experiments/exr-pattern-d0.json")
    parser.add_argument("--repeats", type=int, choices=range(1, 32), default=5)
    args = parser.parse_args()
    core = NativeExCore(args.library)
    model = PatternModel.load(args.asset)
    load = run_path(str(ROOT / "tools/benchmark-exai.py"))["load_case"]
    tuning = json.loads((ROOT / "tests/fixtures/exai/tuning.json").read_bytes())
    cases = {record["id"]: record for record in tuning}
    deadline = monotonic() + 90
    for name, depth in DEFAULT_CASES:
        position = load(cases[name])
        modes = {False: defaultdict(list), True: defaultdict(list)}
        for repeat in range(args.repeats):
            reference = None
            order = (True, False) if repeat % 2 else (False, True)
            for rebuild in order:
                start = monotonic()
                result = search_pattern(core, model, position, depth=depth, deadline=min(deadline, start + 3),
                                        rebuild=rebuild)
                elapsed = 1000 * (monotonic() - start)
                metrics = modes[rebuild]
                metrics["wall_ms"].append(elapsed)
                metrics["status"].append(result.status)
                if result.status == "complete":
                    current = result.root_evaluation, result.candidates, result.nodes
                    if reference is not None and current != reference:
                        raise ValueError(f"Native leaf reconstruction disagrees on {name}")
                    reference = current
                    metrics["search_ms"].append(result.search_us / 1000)
                    metrics["prep_ms"].append(result.preparation_us / 1000)
                    metrics["nodes"].append(result.nodes)
                    metrics["window_visits"].append(result.window_updates)
                    metrics["window_count"].append(result.windows)
                    metrics["pattern_bytes"].append(result.pattern_bytes)
            if monotonic() >= deadline:
                break
        print(json.dumps({
            "case": name, "depth": depth, "asset": model.asset_id,
            **{mode: {k: v if k == "status" else median(v) for k, v in modes[rebuild].items()}
               for mode, rebuild in (("incremental", False), ("rebuild", True))},
        }), flush=True)
        if monotonic() >= deadline:
            break


if __name__ == "__main__":
    main()
