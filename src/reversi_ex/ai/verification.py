"""Headless EX check for the Windows freeze and its source snapshot."""

from pathlib import Path
from time import monotonic, sleep

from ..domain import Position, Victory
from ..storage.json_files import write_json
from ..storage.legacy_board import parse_legacy_board
from .ex_core import available_core
from .profiles import DifficultyId, EngineId, EngineProfile, ex_evaluation_asset, resolve_profile, set_ex_experiment
from .result import CandidateRange, EngineResult
from .runtime import SearchKind, SearchRequest, SearchRuntime


def _verify_request(
    runtime: SearchRuntime, position: Position, profile: EngineProfile, kind: SearchKind,
) -> EngineResult:
    request = SearchRequest(kind, "distribution", 0, 0, position, profile, 0, position.side_to_move)
    if not runtime.submit(request):
        raise RuntimeError(f"Could not queue EX {kind.name}.")
    deadline = monotonic() + 8
    while (reply := runtime.poll(request)) is None and monotonic() < deadline:
        sleep(0.01)
    if reply is None or reply.result is None:
        raise RuntimeError(f"No EX result for {kind.name}: {reply!r}")

    result = reply.result
    game = kind is SearchKind.GAME
    scope = CandidateRange.BEST_MOVE if game else CandidateRange.ALL_CANDIDATES
    if (result.candidate_range != scope or result.legal_count != 3
            or len(result.candidates) != (1 if game else 3) or result.candidates[0].move != (3, 4)
            or result.value_kind != "exact_disc_difference" or result.score != -4):
        raise RuntimeError(f"Unexpected EX {kind.name} result: {result!r}")
    return result


def write_ex_verification(path: Path) -> None:
    profiles = {difficulty: resolve_profile(EngineId.EX, difficulty) for difficulty in DifficultyId}
    profile = profiles[DifficultyId.VERY_HARD]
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
    })
