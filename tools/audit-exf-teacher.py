"""Audit D1 partitions, replay its PVs, and compare training-only teachers at higher depth."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from runpy import run_path
from time import monotonic

from reversi_ex.ai.ex_core import NativeExCore
from reversi_ex.domain import Cell, Victory, apply_move, legal_moves, opponent, resolve_turn
from reversi_ex.storage.legacy_board import parse_legacy_board

GEN = run_path(str(Path(__file__).with_name("generate-exf-teacher.py")))


def load_root(row):
    return parse_legacy_board(
        "\n".join(row["root"]), side_to_move=Cell[row["turn"]], victory=Victory(row["rule"])
    )


def validate_domain(row):
    """Use the immutable rules to inspect every candidate and every supplied PV of this root."""
    root = load_root(row)
    assert {m.coordinate for m in legal_moves(root)} == {tuple(c["move"]) for c in row["candidates"]}
    if row["pass_before"]:
        assert not legal_moves(root, opponent(root.side_to_move))
    for candidate in row["candidates"]:
        position = root
        for ply, move in enumerate(candidate["pv"]):
            turn = resolve_turn(apply_move(position, tuple(move))[0])
            position = turn.position
            if ply == 0:
                assert candidate["move"] == move and candidate["pass_after"] == (turn.passed is not None)
        assert candidate["leaf_turn"] == (None if turn.result else position.side_to_move.name)
        assert candidate["pv_depth_complete"] == (
            turn.result is not None or len(candidate["pv"]) == row["depth"]
        )
        if row["quality"] == "A":
            assert turn.result and candidate["pv_complete"]
            score = GEN["OLD"]["rule_utility"](
                position.stones.count(Cell.BLACK) - position.stones.count(Cell.WHITE),
                root.side_to_move,
                root.victory,
            )
            if score != candidate["teacher_score"]:
                raise ValueError(("PV margin mismatch", row["index"], move, score))


def summarize(dataset, match_cohort):
    fields = ("quality", "scale", "family", "rule", "split", "stage")
    counts = {key: Counter() for key in fields}
    totals = Counter()
    by_split = Counter()
    by_quality = Counter()
    owners = {}
    seen = set()
    seeds = set()
    ids = []
    label_hash = sha256()
    sample_counts = Counter()
    excluded = GEN["protected"]()
    product_openings = set()
    if match_cohort is not None:
        openings = run_path(str(match_cohort))["openings"]
        for position in (*openings(), next(openings(2026112813))):
            product_openings.add(GEN["orbit"](GEN["rows_for"](position), position.side_to_move))
        excluded.update(product_openings)
    fixtures = GEN["TOOLS"].parent / "tests/fixtures/exai"
    old_game_seeds = set(GEN["OLD"]["held_out_fixtures"]()[1])
    old_game_seeds.update(item["sequence_seed"] for item in GEN["final_openings"](fixtures))
    for fixture in fixtures.glob("*.json"):
        cases = json.loads(fixture.read_bytes())
        for case in cases if isinstance(cases, list) else (cases,):
            if isinstance(case.get("sequence_seed"), int):
                old_game_seeds.add(case["sequence_seed"])
    with dataset.open("rb") as stream:
        for raw in stream:
            row = json.loads(raw)
            index = row["index"]
            if (
                ids
                and index <= ids[-1]
                or row["seed"] in seeds
                or row["seed"] in old_game_seeds
                or row["orbit"] in seen
            ):
                raise ValueError(("Duplicate or unordered independent root", index))
            ids.append(index)
            seeds.add(row["seed"])
            seen.add(row["orbit"])
            family, split, seed, rule, _ = GEN["schedule"](index)
            assert (row["family"], row["split"], row["seed"], row["rule"]) == (
                family,
                split,
                seed,
                rule.value,
            )
            calculated = GEN["orbit"](row["root"], Cell[row["turn"]])
            assert row["orbit"] == calculated and calculated in row["partition_keys"]
            for key in row["partition_keys"]:
                if key in excluded or owners.setdefault(key, split) != split:
                    raise ValueError(("Cross-split leakage", index, key))
            targets = [c["teacher_score"] for c in row["candidates"]]
            for c in row["candidates"]:
                assert c["rank"] == 1 + sum(value > c["teacher_score"] for value in targets)
                assert c["loss"] == max(targets) - c["teacher_score"]
                totals["candidate_passes"] += c["pass_after"]
                totals["pv_reaches_depth_or_end"] += c["pv_depth_complete"]
            totals["roots"] += 1
            totals["candidates"] += len(targets)
            totals["root_passes"] += row["pass_before"]
            totals["tied_best"] += targets.count(max(targets)) > 1
            by_split[split] += len(targets)
            by_quality[row["quality"]] += len(targets)
            for key in fields:
                counts[key][row[key]] += 1
            if row["quality"] == "A" or sample_counts[family, row["rule"]] < 2:
                validate_domain(row)
                sample_counts[family, row["rule"]] += 1
                totals["independent_pv_replays"] += len(targets)
            row.pop("elapsed_ms")
            label_hash.update(GEN["json_line"](row).encode())
    return dict(
        **totals,
        independent_product_starts_checked=len(product_openings),
        **counts,
        candidates_by_split=by_split,
        candidates_by_quality=by_quality,
        labels_sha256=label_hash.hexdigest(),
        accepted_ids=ids,
    )


def deeper(dataset, library):
    """Select the first two B training roots per family and rule before reading scores."""
    core = NativeExCore(library)
    selected = Counter()
    totals = Counter()
    for raw in dataset.open():
        row = json.loads(raw)
        key = (row["family"], row["rule"])
        if row["split"] != "train" or row["quality"] != "B" or selected[key] >= 2:
            continue
        selected[key] += 1
        comparable = False
        root = load_root(row)
        snapshots = []
        status = core.search_midgame(
            root,
            depth_limit=8,
            fixed=True,
            all_candidates=True,
            deadline=monotonic() + 6,
            on_snapshot=lambda _, snap: snapshots.append(snap),
        )
        if status == "complete" and snapshots:
            snapshot = snapshots[-1]
            comparable = (
                not snapshot.selective
                and snapshot.depth == 8
                and not any(c.terminal or c.solved for c in snapshot.candidates)
            )
        if not comparable:
            totals["unavailable_" + status] += 1
            continue
        by_move = {c.move: c.utility for c in snapshot.candidates}
        pick = tuple(row["candidates"][0]["move"])
        assert set(by_move) == {tuple(c["move"]) for c in row["candidates"]}
        loss = max(by_move.values()) - by_move[pick]
        totals["roots"] += 1
        totals["shared_best"] += loss == 0
        totals["total_deeper_point_loss"] += loss
        for i, left in enumerate(row["candidates"]):
            for right in row["candidates"][i + 1 :]:
                d6 = left["teacher_score"] - right["teacher_score"]
                d8 = by_move[tuple(left["move"])] - by_move[tuple(right["move"])]
                if d6 and d8:
                    totals["strict_pairs"] += 1
                    totals["strict_agreement"] += (d6 > 0) == (d8 > 0)
    totals["attempts"] = sum(selected.values())
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--core-sha256", help="Teacher binary used to produce the cohort.")
    parser.add_argument("--depth8", type=Path, metavar="NATIVE_CORE")
    cohort = Path(__file__).with_name("benchmark-exf-matches.py")
    parser.add_argument(
        "--match-cohort",
        type=Path,
        default=cohort if cohort.is_file() else None,
        help="Check product acceptance openings against all D1 partition keys.",
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("The independent rule audit requires Python assertions to be enabled.")
    if args.depth8:
        print(json.dumps(deeper(args.dataset, args.depth8), sort_keys=True))
    else:
        summary = summarize(args.dataset, args.match_cohort)
        indices = summary.pop("accepted_ids")
        if args.manifest:
            if not args.core_sha256 or len(bytes.fromhex(args.core_sha256)) != 32:
                parser.error("--manifest requires the 64-character --core-sha256")
            summary["native_sha256"] = args.core_sha256
            mask = bytearray(indices[-1] // 8 + 1)
            for index in indices:
                mask[index // 8] |= 1 << (index % 8)
            args.manifest.write_text(
                json.dumps(dict(**summary, accepted_index_mask_lsb=mask.hex()), indent=2) + "\n"
            )
        print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
