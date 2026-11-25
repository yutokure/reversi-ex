"""Headless EX check for the Windows freeze and its source snapshot."""

from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep

from ..domain import Mode, Position, Victory, initial_position
from ..storage.json_files import write_json
from ..storage.legacy_board import parse_legacy_board
from .ex_core import available_core
from .profiles import (
    DifficultyId, EngineId, EngineProfile, ex_evaluation_asset, python_ex_profile, resolve_profile,
    set_ex_experiment, set_native_ex,
)
from .result import CandidateRange, EngineResult
from .runtime import SearchKind, SearchRequest, SearchRuntime


def _request(
    runtime: SearchRuntime, position: Position, profile: EngineProfile, kind: SearchKind, *, scoring_id: str | None = None,
) -> EngineResult:
    request = SearchRequest(kind, "distribution", 0, 0, position, profile, 0, position.side_to_move, scoring_id=scoring_id)
    if not runtime.submit(request):
        raise RuntimeError(f"Could not queue EX {kind.name}.")
    deadline = monotonic() + 8
    while (reply := runtime.poll(request)) is None and monotonic() < deadline:
        sleep(0.01)
    if reply is None or reply.result is None:
        raise RuntimeError(f"No EX result for {kind.name}: {reply!r}")

    return reply.result


def _verify_request(
    runtime: SearchRuntime, position: Position, profile: EngineProfile, kind: SearchKind,
) -> EngineResult:
    result = _request(runtime, position, profile, kind)
    game = kind is SearchKind.GAME
    scope = CandidateRange.BEST_MOVE if game else CandidateRange.ALL_CANDIDATES
    if (result.candidate_range != scope or result.legal_count != 3
            or len(result.candidates) != (1 if game else 3) or result.candidates[0].move != (3, 4)
            or result.value_kind != "exact_disc_difference" or result.score != -4):
        raise RuntimeError(f"Unexpected EX {kind.name} result: {result!r}")
    return result


def write_ex_verification(path: Path) -> None:
    profiles = {difficulty: resolve_profile(EngineId.EX, difficulty) for difficulty in DifficultyId}
    profile = python_ex_profile(profiles[DifficultyId.VERY_HARD])
    # This edited 7×9 least-discs board has five empties and three black moves.
    # The independent terminal margins are 0, 0 and -4.
    position = parse_legacy_board(
        "#######\n#######\n#BWB.##\n#BW.W##\n#WW.B##\n#W.B.##\n#######\n#######\n#######",
        victory=Victory.LEAST,
    )
    experimental = set_ex_experiment(profile, True)
    asset_id = ex_evaluation_asset(experimental)
    if asset_id is None:
        raise RuntimeError("The experimental EX evaluation asset is missing or invalid.")

    native = None
    if (core := available_core()) is not None:
        exact = core.solve_exact(position, budget_ms=500)
        if exact.status != "complete" or exact.score != -4 or not exact.pv or exact.pv[0] != (3, 4):
            raise RuntimeError(f"Unexpected native EX exact result: {exact!r}")
        native = {"backend": exact.backend, "score": exact.score, "move": exact.pv[0]}

    runtime = SearchRuntime()
    checks = {}
    backends = {}
    native_midgame = None
    native_wdl = None
    try:
        for kind in (SearchKind.GAME, SearchKind.ANALYSIS):
            result = _verify_request(runtime, position, profile, kind)
            checks[kind.name.lower()] = {
                "candidate_range": result.candidate_range, "legal_count": result.legal_count,
                "move": result.candidates[0].move, "value_kind": result.value_kind, "score": result.score,
            }

            trial = _verify_request(runtime, position, experimental, kind)
            expected_backend = native["backend"] if native is not None and kind is SearchKind.GAME else "ex-python"
            if trial.asset_id != asset_id or trial.backend != expected_backend:
                raise RuntimeError(f"Unexpected EX experimental backend or evaluation asset: {trial!r}")
            backends[kind.name.lower()] = trial.backend
        if core is not None and core.has_midgame:
            opening = initial_position(Mode.CORNER_WALLS, 7, 9, victory=Victory.LEAST)
            profile_v6 = replace(set_native_ex(profile), level=3)
            expected_backend = f"ex-native-{core.variant}-v2"
            native_midgame = {"asset_id": ex_evaluation_asset(profile_v6), "backend": expected_backend}
            for kind in (SearchKind.GAME, SearchKind.ANALYSIS):
                score = _request(runtime, opening, profile_v6, kind)
                expected_count = 1 if kind is SearchKind.GAME else 4
                if (score.backend != expected_backend or score.asset_id != native_midgame["asset_id"]
                        or score.scoring_id != "ex_pt_v6_least" or score.depth != 3 or score.score != 109
                        or len(score.candidates) != expected_count):
                    raise RuntimeError(f"Unexpected native EX middle-game result: {score!r}")
                native_midgame[kind.name.lower()] = {"depth": 3, "score": 109, "candidates": expected_count}
            if core.has_endgame_controller:
                native_wdl = {}
                for kind in (SearchKind.GAME, SearchKind.ANALYSIS):
                    proof = _request(runtime, position, profiles[DifficultyId.VERY_HARD], kind, scoring_id="wdl")
                    scope = CandidateRange.BEST_MOVE if kind is SearchKind.GAME else CandidateRange.ALL_CANDIDATES
                    scores = [candidate.score for candidate in proof.candidates]
                    if (proof.backend != expected_backend or proof.asset_id != native_midgame["asset_id"]
                            or proof.candidate_range != scope or proof.legal_count != 3 or proof.selective
                            or proof.status != "complete" or proof.bound != "exact" or proof.completeness != "exact"
                            or proof.scoring_id != "wdl" or proof.value_kind != "win_draw_loss" or proof.score != 1
                            or scores != ([1] if kind is SearchKind.GAME else [1, 0, 0])
                            or proof.candidates[0].move != (3, 4)
                            or any(c.bound != "exact" or c.completeness != "exact" for c in proof.candidates)):
                        raise RuntimeError(f"Unexpected native EX WDL proof: {proof!r}")
                    native_wdl[kind.name.lower()] = {"backend": proof.backend, "scope": scope, "scores": scores}
    finally:
        runtime.close()
        if not runtime.wait_closed(4):
            raise RuntimeError("EX supervisor did not close during distribution verification.")

    write_json(path, {
        "engine_id": profile.engine_id, "engine_version": profile.engine_version,
        "profile_version": profile.profile_version,
        "profiles": {difficulty: settings.fingerprint for difficulty, settings in profiles.items()},
        "checks": checks,
        "experimental": {"engine_version": experimental.engine_version, "asset_id": asset_id, "backends": backends},
        "native_core": native,
        "native_midgame": native_midgame,
        "native_wdl": native_wdl,
    })
