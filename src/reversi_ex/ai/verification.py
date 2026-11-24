"""Headless EX check for the Windows freeze and its source snapshot."""

from pathlib import Path
from time import monotonic, sleep

from ..domain import Victory
from ..storage.json_files import write_json
from ..storage.legacy_board import parse_legacy_board
from .ex_core import available_core
from .profiles import DifficultyId, EngineId, ex_evaluation_asset, resolve_profile, set_ex_experiment
from .result import CandidateRange
from .runtime import SearchKind, SearchRequest, SearchRuntime


def write_ex_verification(path: Path) -> None:
    profiles = {difficulty: resolve_profile(EngineId.EX, difficulty) for difficulty in DifficultyId}
    profile = profiles[DifficultyId.VERY_HARD]
    # This edited 7×9 least-discs board has five empties and three black moves.
    # The independent terminal margins are 0, 0 and -4.
    position = parse_legacy_board(
        "#######\n#######\n#BWB.##\n#BW.W##\n#WW.B##\n#W.B.##\n#######\n#######\n#######",
        victory=Victory.LEAST,
    )
    runtime = SearchRuntime()
    checks = {}
    try:
        for kind, scope in (
            (SearchKind.GAME, CandidateRange.BEST_MOVE),
            (SearchKind.ANALYSIS, CandidateRange.ALL_CANDIDATES),
        ):
            request = SearchRequest(kind, "distribution", 0, 0, position, profile, 0, position.side_to_move)
            if not runtime.submit(request):
                raise RuntimeError(f"Could not queue EX {kind.name}.")
            deadline = monotonic() + 8
            reply = runtime.poll(request)
            while reply is None and monotonic() < deadline:
                sleep(0.01)
                reply = runtime.poll(request)
            if reply is None or reply.result is None:
                raise RuntimeError(f"No EX result for {kind.name}: {reply!r}")

            result = reply.result
            count = 1 if kind is SearchKind.GAME else 3
            if (result.candidate_range != scope or result.legal_count != 3
                    or len(result.candidates) != count or result.candidates[0].move != (3, 4)
                    or result.value_kind != "exact_disc_difference" or result.score != -4):
                raise RuntimeError(f"Unexpected EX {kind.name} result: {result!r}")
            checks[kind.name.lower()] = {
                "candidate_range": scope, "legal_count": result.legal_count,
                "move": result.candidates[0].move, "value_kind": result.value_kind, "score": result.score,
            }
    finally:
        runtime.close()
        if not runtime.wait_closed(4):
            raise RuntimeError("EX supervisor did not close during distribution verification.")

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
    write_json(path, {
        "engine_id": profile.engine_id, "engine_version": profile.engine_version,
        "profile_version": profile.profile_version,
        "profiles": {difficulty: settings.fingerprint for difficulty, settings in profiles.items()},
        "checks": checks,
        "experimental": {"engine_version": experimental.engine_version, "asset_id": asset_id},
        "native_core": native,
    })
