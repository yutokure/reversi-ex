"""Score the two frozen rule heads once on every D1-B test root, without training."""
import argparse
from collections import Counter, defaultdict
import ctypes as ct
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
from time import monotonic

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import Cell, Victory
from reversi_ex.storage.legacy_board import parse_legacy_board

ASSET = "exf02-664a2c7bea67bb6039a18773ed89c68b9ea9c36b95600a60f8f33e60d330b436"
BASE = "c1e341641be8c32d2553e1a85683284dc032ff9dbc800a950b3a6e33a6c60f75"
FIT = "7c20ff620b71a2f5d3c7875e7bd51dae360c752fad864966ef668a39927d3927"
COHORT = "7c7c1f09c09561f46a971761f89a25bf1a5d2fb6c2b37fbc3665547841a7d0fc"
WEIGHTS = "49783ab1fc55533ebcdd01b463c2d5d209ae330516761fc0ec1076eb263200ac"


class Pair(ct.Structure):
    _fields_ = [("key", ct.c_int32), ("weight", ct.c_int32)]


def apply_head(core, weights):
    weights = {int(k): v for k, v in weights.items()}
    glob = (ct.c_double * 8)(*(weights.get(i, 0) for i in range(8)))
    pairs = [(k, round(16 * v)) for k, v in sorted(weights.items()) if k >= 8 and round(16 * v)]
    local = (Pair * len(pairs))(*(Pair(k, v) for k, v in pairs))
    set_head = core._library.rex_exf_set_head
    set_head.argtypes = (ct.POINTER(ct.c_double), ct.POINTER(Pair), ct.c_int)
    if set_head(glob, local, len(local)) != 1:
        raise RuntimeError("Frozen model installation failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "base", "fit", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    deadline = monotonic() + 720
    if len(os.sched_getaffinity(0)) != 1:
        parser.error("Pin this single-threaded validation to one logical CPU")
    asset = Path(__file__).resolve().parents[1] / "assets/experiments/exf02-selection.json.gz"
    for path, digest in ((asset, WEIGHTS), (args.base, BASE), (args.fit, FIT), (args.data, COHORT)):
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected frozen input: {path}")
    model = json.loads(gzip.decompress(asset.read_bytes()))
    rows = [r for line in args.data.read_text().splitlines() if (r := json.loads(line))["split"] == "test"]
    if model["asset_id"] != ASSET or len(rows) != len({r["game_id"] for r in rows}) or len(rows) != 904:
        raise ValueError("Frozen asset or test cohort differs")
    cores = {name: NativeExCore(path) for name, path in (("base", args.base), ("fit", args.fit))}
    summary = defaultdict(Counter)
    with args.output.open("x") as out:
        for i, row in enumerate(rows):
            rule, quality, family = (row[key] for key in ("rule", "quality", "family"))
            if (quality, row["scale"]) not in {("A", "rule-disc-margin"), ("B", "v3-fixed-depth-points")} or (quality == "B" and row["depth"] != 6):
                raise ValueError("Unexpected teacher scale or depth")
            root = parse_legacy_board("\n".join(row["root"]), side_to_move=Cell[row["turn"]], victory=Victory(rule))
            teacher = {tuple(c["move"]): c["teacher_score"] for c in row["candidates"]}
            expected = sum(1 << root.topology.index_at(move) for move in teacher)
            if expected != cores["base"].legal_bits(root) or len(teacher) != len(row["candidates"]):
                raise ValueError("Teacher scope differs from legal moves")
            best = max(teacher.values())
            for name in (("fit", "base") if i % 2 else ("base", "fit")):
                core, frames = cores[name], []
                stop = min(monotonic() + 2, deadline)
                status = "global_limit"
                if monotonic() < stop:
                    if name == "fit":
                        apply_head(core, model["rules"][rule]["model"]["weights"])
                    status = core.search_midgame(root, deadline=stop, depth_limit=2, fixed=True, all_candidates=True,
                                                 on_snapshot=lambda _, frame: frames.append(frame))
                frame = frames[-1] if frames else None
                valid = (status == "complete" and frame and frame.depth == 2 and not frame.selective
                         and {c.move for c in frame.candidates} == teacher.keys())
                move = frame.candidates[0].move if valid else None
                loss = best - teacher[move] if valid else None
                missed = (best > 0 >= teacher[move]) if valid and quality == "A" else None
                record = dict(index=row["index"], game=row["game_id"], family=family, rule=rule, quality=quality,
                              arm=name, status=status, depth=frame.depth if frame else None, move=move, loss=loss,
                              missed_win=missed, fallback=False, candidates=len(teacher))
                print(json.dumps(record, separators=(",", ":")), file=out, flush=True)
                for scope in ("ALL", family):
                    summary[rule, quality, scope, name].update(roots=1, complete=int(bool(valid)),
                        candidates=len(teacher), optimal=int(loss == 0), loss=loss or 0, missed=int(bool(missed)),
                        incomplete=int(not valid), fallback=0)
    for (rule, quality, family, arm), counts in summary.items():
        if quality == "B":
            counts["missed"] = None  # This teacher supplies EX scores, without proved wins.
    print(json.dumps([dict(rule=r, quality=q, family=f, arm=a, **n) for (r, q, f, a), n in sorted(summary.items())]))


if __name__ == "__main__":
    main()
