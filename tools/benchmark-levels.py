"""Play RX09 adjacent difficulty matches with the app's configured game budgets.

From the repository root, set PYTHONPATH=src and run this script with the
project Python. Redirect stdout to a JSON Lines file under build/ for evidence.
The default runs every adjacent matchup on every applicable scenario.
"""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import file_digest, sha256
import json
from math import ceil, log, sqrt
import os
from pathlib import Path
import platform
from random import Random
from statistics import median
from subprocess import check_output
from time import perf_counter, sleep

from reversi_ex.ai import native
from reversi_ex.ai.profiles import DifficultyId, EngineId
from reversi_ex.ai.runtime import SearchRuntime
from reversi_ex.application.configuration import AiSeatConfig, MatchSettings
from reversi_ex.application.game import GameSession
from reversi_ex.application.match import MoveApplied, TurnPassed
from reversi_ex.domain import Cell, Mode, apply_move, initial_position, legal_moves, opponent, resolve_turn


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = {
    "ex-standard": (EngineId.EX, Mode.NORMAL, 8, 8),
    "ex-walls": (EngineId.EX, Mode.CORNER_WALLS, 7, 9),
    "ex-least": (EngineId.EX, Mode.LEAST, 8, 8),
    "egaroucid-standard": (EngineId.EGAROUCID, Mode.NORMAL, 8, 8),
}
LEVELS = tuple(DifficultyId)
SEATS = (Cell.BLACK, Cell.WHITE)
SOURCE_PATHS = ("src", "native/egaroucid_bridge", "tools/benchmark-levels.py")


def report(event, **fields):
    print(json.dumps(dict(event=event, **fields)), flush=True)


def digest(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def source_snapshot(bridge):
    def git(*args):
        return check_output(["git", "--no-optional-locks", *args], cwd=ROOT, encoding="utf-8")

    paths = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SOURCE_PATHS)
    files = {}
    for name in sorted(set(paths.split("\0")) - {""}):
        path = ROOT / name
        files[name] = digest(path) if path.is_file() else None
    source = dict(
        head=git("rev-parse", "HEAD").strip(),
        dirty=git("status", "--porcelain", "--untracked-files=all", "--", *SOURCE_PATHS).splitlines(),
        source_tree_sha256=sha256(json.dumps(files).encode("ascii")).hexdigest(),
        tool_sha256=files["tools/benchmark-levels.py"],
    )
    if bridge is not None:
        bridge_digest = digest(bridge)
        native_dir = ROOT / "native/egaroucid_bridge"
        manifest_path = bridge.with_name("build-manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig")) if manifest_path.is_file() else {}
        source["bridge"] = dict(
            path=str(bridge), sha256=bridge_digest,
            manifest_matches=(
                manifest.get("binaries", {}).get(bridge.name) == bridge_digest
                and manifest.get("bridge_source_sha256") == digest(native_dir / "bridge.cpp")
                and manifest.get("bridge_recipe_sha256") == digest(native_dir / "build.ps1")
            ),
        )
    return source


def accepted_starts(case, opening, seed, count, empties):
    """Sample reachable snapshots before any benchmark search or result is observed."""
    moves_to_play = opening.stones.count(Cell.EMPTY) - sum(opening.topology.wall_mask) - empties
    starts = []
    seen = set()
    for attempt in range(count * 100):
        prefix_seed = f"{seed}/{case}/{attempt}"
        rng = Random(prefix_seed)
        position = opening
        prefix = []
        for _ in range(moves_to_play):
            turn = resolve_turn(position)
            if turn.result is not None:
                break
            move = rng.choice(legal_moves(turn.position)).coordinate
            position, _ = apply_move(turn.position, move)
            prefix.append(move)
        if len(prefix) != moves_to_play or any(len(legal_moves(position, color)) < 2 for color in SEATS):
            continue
        position_hash = position.position_hash
        if position_hash in seen:
            continue
        seen.add(position_hash)
        starts.append((prefix_seed, position, prefix))
        if len(starts) == count:
            return starts
    raise RuntimeError(f"{case}: accepted only {len(starts)} of {count} requested starts")


class MeasuredRuntime(SearchRuntime):
    """Observe replies consumed by GameSession without choosing or submitting moves."""

    last_reply = None

    def poll(self, request):
        reply = super().poll(request)
        if reply is not None:
            self.last_reply = reply
        return reply


@dataclass(frozen=True)
class Decision:
    wall_ms: float
    depth: int | None
    status: str
    source: str
    asset_id: str | None
    chose_nonfirst: bool


def play(runtime, mode, position, lower, higher, higher_color, pair_id):
    black, white = (higher, lower) if higher_color is Cell.BLACK else (lower, higher)
    match_id = f"{pair_id}/{higher_color.name}"
    game = GameSession.start(position, mode=mode, settings=MatchSettings(black, white),
                             match_id=match_id, animate=False)
    decisions = {seat.profile.difficulty_id: [] for seat in (lower, higher)}
    preparation_ms = 0.0
    passes = 0
    while game.latest.result is None:
        current = game.latest.position
        profile = game.settings.seat(current.side_to_move).profile
        context = f"{match_id} ply {game.latest.sequence + 1} ({profile.difficulty_id})"
        if profile.engine_id is EngineId.EGAROUCID:
            started = perf_counter()
            while (status := runtime.prepare_native(current, profile)) == "native_preparing":
                if perf_counter() - started > 12:
                    raise RuntimeError(f"{context}: native readiness watchdog expired")
                sleep(0.005)
            if status is not None:
                raise RuntimeError(f"{context}: native readiness failed ({status})")
            preparation_ms += (perf_counter() - started) * 1000

        runtime.last_reply = None
        started = perf_counter()
        events = game.update(runtime)
        while runtime.last_reply is None:
            if perf_counter() - started > profile.budget_ms / 1000 + 5:
                raise RuntimeError(f"{context}: search reply watchdog expired")
            sleep(0.005)
            events = game.update(runtime)
        elapsed = (perf_counter() - started) * 1000
        reply = runtime.last_reply
        if not events or not isinstance(events[0], MoveApplied) or reply.result is None:
            raise RuntimeError(f"{context}: no game move ({reply.status}, {reply.error})")
        result = reply.result
        selected = next(candidate for candidate in result.candidates if candidate.move == events[0].move.coordinate)
        decisions[profile.difficulty_id].append(Decision(
            elapsed, getattr(selected, "depth", result.depth), result.status,
            getattr(selected, "source", result.source), result.asset_id, selected != result.candidates[0],
        ))
        passes += sum(isinstance(event, TurnPassed) for event in events)

    terminal = game.latest.result
    outcome = "draw" if terminal.winner is None else "win" if terminal.winner is higher_color else "loss"
    report("game", game_id=match_id, pair_id=pair_id, higher_color=higher_color.name,
           outcome=outcome, discs=asdict(terminal.counts), passes=passes,
           native_readiness_ms=round(preparation_ms, 2), decisions={
               level: summarize(samples) for level, samples in decisions.items()
           })
    return outcome, decisions


def summarize(decisions):
    if not decisions:
        return {"moves": 0}
    elapsed = sorted(move.wall_ms for move in decisions)
    depths = [move.depth for move in decisions if move.depth is not None]
    return dict(
        moves=len(decisions), wall_ms_p50=round(median(elapsed), 2),
        wall_ms_p95=round(elapsed[ceil(0.95 * len(elapsed)) - 1], 2),
        selected_depth=dict(samples=len(depths), min=min(depths), median=median(depths), max=max(depths)) if depths else None,
        statuses=Counter(move.status for move in decisions), sources=Counter(move.source for move in decisions),
        asset_ids=sorted({move.asset_id for move in decisions if move.asset_id is not None}),
        selected_nonfirst=sum(move.chose_nonfirst for move in decisions),
    )


def compare(runtime, case, mode, starts, lower, higher):
    lower_level, higher_level = lower.profile.difficulty_id, higher.profile.difficulty_id
    outcomes = Counter()
    decisions = {lower_level: [], higher_level: []}
    report("comparison_started", scenario=case, lower=lower_level, higher=higher_level,
           profiles=[asdict(seat.profile) for seat in (lower, higher)])
    for index, (prefix_seed, position, _) in enumerate(starts):
        pair_id = f"{prefix_seed}/{lower_level}/{higher_level}"
        first = SEATS[index % 2]
        for higher_color in (first, opponent(first)):
            outcome, game_decisions = play(runtime, mode, position, lower, higher, higher_color, pair_id)
            outcomes[outcome] += 1
            for level, samples in game_decisions.items():
                decisions[level].extend(samples)

    # The mean of mirrored pair fractions equals the pooled rate for both metrics.
    # Each bounded observation for Hoeffding is one independently sampled pair.
    pairs = len(starts)
    games = 2 * pairs
    win_rate = outcomes["win"] / games
    score_rate = (outcomes["win"] + 0.5 * outcomes["draw"]) / games
    radius = sqrt(log(2 / 0.05) / (2 * pairs))

    def interval(rate):
        return [max(0, rate - radius), min(1, rate + radius)]

    report("comparison", scenario=case, lower=lower_level, higher=higher_level,
           pairs=pairs, games=games, higher_wdl=[outcomes[key] for key in ("win", "draw", "loss")],
           higher_win_rate=win_rate, higher_win_rate_95_ci=interval(win_rate),
           higher_score_rate=score_rate, higher_score_rate_95_ci=interval(score_rate),
           decisions={level: summarize(samples) for level, samples in decisions.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS, help="Repeat to select scenarios.")
    parser.add_argument("--higher", action="append", choices=LEVELS[1:],
                        help="Repeat to select upper levels. Each plays the level immediately below it.")
    parser.add_argument("--starts", type=int, default=2, help="Accepted starts per scenario (default: 2).")
    parser.add_argument("--empties", type=int, default=24, choices=range(4, 41), metavar="[4-40]",
                        help="Playable empty squares at the start (default: 24).")
    parser.add_argument("--seed", type=int, default=905317, help="Prefix seed namespace (default: 905317).")
    parser.add_argument("--expect-head", help="Require this exact Git SHA, clean benchmark inputs and matching bridge build.")
    args = parser.parse_args()
    if args.starts < 1:
        parser.error("--starts must be positive")
    if not Path(native.__file__).resolve().is_relative_to(ROOT / "src"):
        parser.error("Set PYTHONPATH=src to use the checkout's app source.")

    cases = {name: value for name, value in SCENARIOS.items() if not args.scenario or name in args.scenario}
    bridge = native.select_native_bridge() if any(case[0] is EngineId.EGAROUCID for case in cases.values()) else None
    if bridge is not None and not bridge.is_file():
        parser.error(f"Build the native bridge before running Egaroucid scenarios. Missing {bridge}")
    source = source_snapshot(bridge)
    if args.expect_head and (source["head"] != args.expect_head or source["dirty"]
                            or (bridge is not None and not source["bridge"]["manifest_matches"])):
        parser.error("Expected a clean checkout at --expect-head and a matching native build manifest.")
    report("run_started", source=source, os=platform.platform(), python=platform.python_version(),
           cpu=os.environ.get("PROCESSOR_IDENTIFIER") or platform.processor() or platform.machine(),
           arguments=vars(args),
           interval="95% Hoeffding on higher-level win and score fractions per mirrored start pair. "
                    "Score counts a draw as half a win.",
           caveat="Tiny samples yield wide exploratory intervals. Inference assumes independent sampled pairs "
                  "within a comparison. Colors within a pair and comparisons reusing starts are dependent. "
                  "Coverage is conditional on the reachable late-start generator and configured budgets. "
                  "Timed search may vary despite fixed start and move-selection seeds. No release verdict.",
           timing="Wall time from game update/submission through move application, including worker overhead. "
                  "Native readiness is measured separately. Book and fallback choices may have no depth.")
    runtime = MeasuredRuntime(bridge_path=bridge)
    try:
        for case, (engine, mode, width, height) in cases.items():
            opening = initial_position(mode, width, height)
            starts = accepted_starts(case, opening, args.seed, args.starts, args.empties)
            for seed, position, prefix in starts:
                report("start", scenario=case, seed=seed, position_hash=position.position_hash,
                       width=width, height=height, mode=mode, victory=position.victory,
                       turn=position.side_to_move.name, prefix=prefix)
            for lower, higher in zip(LEVELS, LEVELS[1:]):
                if not args.higher or higher in args.higher:
                    compare(runtime, case, mode, starts, AiSeatConfig.choose(engine, lower),
                            AiSeatConfig.choose(engine, higher))
    finally:
        runtime.close()
        if not runtime.wait_closed(15):
            raise RuntimeError("Search runtime did not close")

    final_source = source_snapshot(bridge)
    if final_source != source:
        report("source_changed", source=final_source)
        if args.expect_head:
            raise RuntimeError("Benchmark inputs changed during the run")
    report("run_finished", source_unchanged=final_source == source)


if __name__ == "__main__":
    main()
