"""Save and replay versioned study documents using the shared JSON writer."""

from dataclasses import asdict, replace
from pathlib import Path

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile
from reversi_ex.ai.result import Candidate, EngineResult
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.analysis.series import legal_candidates
from reversi_ex.analysis.study_analysis import NodeEvaluation
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, Coordinate, Position, Victory
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import parse_legacy_board, serialize_legacy_board
from reversi_ex.study import StudyDocument, StudyNode

_SCHEMA_VERSION = 1


def save_study(path: Path | str, document: StudyDocument) -> None:
    """Save the confirmed tree, cursor and effective settings in one replacement."""
    position = document.initial_position
    config = document.analysis_config
    profile = config.profile
    nodes = document.nodes
    mainline = document.mainline
    write_json(path, {
        "type": "study",
        "schema_version": _SCHEMA_VERSION,
        "rules_id": RULES_ID,
        "document_id": document.document_id,
        "source_match_id": document.source_match_id,
        "mode": document.mode,
        "name": document.name,
        "initial_position": {
            "board": serialize_legacy_board(position),
            "side_to_move": position.side_to_move.name.lower(),
            "victory": position.victory.value,
        },
        "mainline": _mainline_actions(mainline),
        "branches": [
            {"parent_id": node.parent_id, "move": list(node.move)}
            for node in nodes[len(mainline):]
        ],
        "annotations": [
            {"node_id": node.node_id, "text": node.annotation}
            for node in nodes if node.annotation
        ],
        "selected_node_id": document.selected_node.node_id,
        "analysis": {
            "revision": document.analysis_revision,
            "visible": config.visible,
            "scoring_id": config.scoring_id,
            "profile": {**asdict(profile), "fingerprint": profile.fingerprint},
        },
    })


def load_study(path: Path | str) -> StudyDocument:
    """Return a fresh document after validating its data and every placement."""
    value = _object(read_json(path), "study document")
    try:
        return _read_study(value)
    except KeyError as error:
        raise ValueError(f"Missing study field: {error.args[0]!r}.") from error


def save_study_analysis(
    path: Path | str, document: StudyDocument, evaluations: tuple[NodeEvaluation, ...],
) -> None:
    """Replace an independent analysis cache without touching the study tree."""
    nodes = document.nodes
    write_json(path, {
        "type": "study_analysis",
        "schema_version": _SCHEMA_VERSION,
        "document_id": document.document_id,
        "evaluations": [
            {
                **asdict(replace(entry, result=replace(
                    entry.result,
                    candidates=legal_candidates(nodes[entry.node_id].position, entry.result),
                ))),
                "profile": {**asdict(entry.profile), "fingerprint": entry.profile.fingerprint},
            }
            for entry in evaluations
        ],
    })


def load_study_analysis(path: Path | str, document: StudyDocument) -> tuple[NodeEvaluation, ...]:
    value = _object(read_json(path), "study analysis")
    try:
        if value["type"] != "study_analysis" or _integer(value["schema_version"], "schema_version") != _SCHEMA_VERSION:
            raise ValueError("Unsupported study analysis schema version.")
        if value["document_id"] != document.document_id:
            raise ValueError("Analysis cache belongs to a different study.")
        nodes = document.nodes
        entries = {}
        for item in _array(value["evaluations"], "evaluations"):
            entry = _read_evaluation(_object(item, "evaluation"), nodes)
            if entry.key in entries:
                raise ValueError("Duplicate evaluation in the study analysis cache.")
            entries[entry.key] = entry
        return tuple(entries.values())
    except (ImportError, KeyError, TypeError) as error:
        raise ValueError(f"Invalid study analysis field: {error}") from error


def _optional_text(value: object, field: str) -> str | None:
    return None if value is None else _nonempty_text(value, field)


def _optional_integer(value: object, field: str) -> int | None:
    return None if value is None else _integer(value, field)


def _optional_percent(value: object, field: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError(f"{field} must be between 0 and 100.")
    return value


def _read_candidate(candidate: dict) -> Candidate:
    args = (
        _coordinate(candidate["move"]), _score(candidate["score"]),
        tuple(_coordinate(move) for move in _array(candidate["pv"], "PV")),
    )
    if "pv_sources" not in candidate:
        return Candidate(*args)
    from reversi_ex.ai.native import NativeCandidate

    sources = tuple(_nonempty_text(source, "PV source") for source in _array(candidate["pv_sources"], "PV sources"))
    if len(sources) != len(args[2]):
        raise ValueError("Every native PV placement requires a source.")
    return NativeCandidate(
        *args, _nonempty_text(candidate["source"], "candidate source"),
        _optional_integer(candidate["depth"], "candidate depth"),
        _optional_percent(candidate["mpc_percent"], "candidate MPC"),
        _nonempty_text(candidate["bound"], "candidate bound"),
        _nonempty_text(candidate["completeness"], "candidate completeness"), sources,
    )


def _read_evaluation(item: dict, nodes: tuple[StudyNode, ...]) -> NodeEvaluation:
    node_id = _integer(item["node_id"], "analysis node")
    if node_id >= len(nodes):
        raise ValueError(f"Unknown analysis node: {node_id}.")
    node = nodes[node_id]
    if item["position_hash"] != node.position.position_hash or item["rules_id"] != RULES_ID:
        raise ValueError(f"Analysis identity does not match node {node_id}.")
    saved = _object(item["result"], "engine result")
    if type(saved["perspective"]) is not int or saved["perspective"] != node.position.side_to_move:
        raise ValueError("Analysis perspective does not match the node.")
    passed = saved["passed"]
    if passed is not None and (type(passed) is not int or passed not in (Cell.BLACK, Cell.WHITE)):
        raise ValueError("Analysis pass color is invalid.")
    candidates = tuple(_read_candidate(_object(raw, "candidate")) for raw in _array(saved["candidates"], "candidates"))
    args = (
        candidates, _nonempty_text(saved["value_kind"], "value kind"),
        node.position.side_to_move, _nonempty_text(saved["scoring_id"], "scoring policy"),
        _nonempty_text(saved["source"], "result source"), _nonempty_text(saved["status"], "result status"),
        _optional_integer(saved["depth"], "depth"),
    )
    kwargs = dict(
        score=_score(saved["score"]), passed=None if passed is None else Cell(passed),
        bound=_optional_text(saved["bound"], "bound"), completeness=_optional_text(saved["completeness"], "completeness"),
    )
    if "all_candidates" in saved:
        from reversi_ex.ai.native import NativeResult

        preliminary = saved.get("preliminary", False)
        if type(saved["all_candidates"]) is not bool or type(preliminary) is not bool:
            raise ValueError("Native candidate coverage and preliminary status must be boolean.")
        result = NativeResult(
            *args, **kwargs,
            search_mode=_nonempty_text(saved["search_mode"], "search mode"),
            level=_optional_integer(saved["level"], "level"),
            book_accuracy=_optional_integer(saved["book_accuracy"], "book accuracy"),
            mpc_percent=_optional_percent(saved["mpc_percent"], "MPC"),
            all_candidates=saved["all_candidates"],
            preliminary=preliminary,
            comparison_depth=_optional_integer(saved["comparison_depth"], "comparison depth"),
            comparison_mpc_percent=_optional_percent(saved["comparison_mpc_percent"], "comparison MPC"),
        )
    else:
        result = EngineResult(*args, **kwargs)
    if legal_candidates(node.position, result) != result.candidates:
        raise ValueError(f"Invalid candidates or principal variation at node {node_id}.")
    return NodeEvaluation(
        node_id, node.position.position_hash, _read_profile(item["profile"]),
        _optional_text(item["requested_scoring_id"], "requested scoring policy"),
        RULES_ID, _nonempty_text(item["asset_id"], "asset identity"), result,
    )


def _score(value: object) -> int:
    if type(value) is not int:
        raise ValueError("An evaluated score must be an integer.")
    return value


def _read_study(value: dict) -> StudyDocument:
    if value["type"] != "study" or _integer(value["schema_version"], "schema_version") != _SCHEMA_VERSION:
        raise ValueError("Unsupported study document type or schema version.")
    if value["rules_id"] != RULES_ID:
        raise ValueError("Unsupported study rules version.")
    initial_position = _read_position(value["initial_position"])
    analysis = _object(value["analysis"], "analysis")
    config = AnalysisConfig(
        profile=_read_profile(analysis["profile"]),
        visible=analysis["visible"],
        scoring_id=analysis["scoring_id"],
    )
    source = value["source_match_id"]
    mainline = _array(value["mainline"], "mainline")
    settings = {
        "name": value["name"],
        "document_id": _nonempty_text(value["document_id"], "document_id"),
        "analysis_config": config,
        "analysis_revision": _integer(analysis["revision"], "analysis revision"),
        "mode": value.get("mode"),
    }
    moves = tuple(
        _coordinate(action["move"])
        for action in (_object(item, "mainline action") for item in mainline)
        if action["kind"] == "move"
    )
    if source is not None:
        session = MatchSession(_nonempty_text(source, "source_match_id"), initial_position)
        for move in moves:
            session.submit_move(move)
        document = StudyDocument.from_match(session, **settings)
    else:
        document = StudyDocument.from_moves(initial_position, moves, **settings)
    if mainline != _mainline_actions(document.mainline):
        raise ValueError("Recorded study mainline does not match the replayed events.")

    for item in _array(value["branches"], "branches"):
        branch = _object(item, "branch")
        document.select_node(branch["parent_id"])
        document.preview_move(_coordinate(branch["move"]))
        document.create_branch()

    annotated = set()
    for item in _array(value["annotations"], "annotations"):
        annotation = _object(item, "annotation")
        node_id = _integer(annotation["node_id"], "annotation node_id")
        if node_id in annotated:
            raise ValueError(f"Duplicate annotation for study node {node_id}.")
        document.set_annotation(annotation["text"], node_id=node_id)
        annotated.add(node_id)
    document.select_node(value["selected_node_id"])
    return document


def _mainline_actions(mainline: tuple[StudyNode, ...]) -> list[dict]:
    actions = []
    for node in mainline[1:]:
        if node.move is not None:
            actions.append({"kind": "move", "move": list(node.move)})
        elif node.passed is not None:
            actions.append({"kind": "pass", "color": node.passed.name.lower()})
        else:
            actions.append({"kind": "end"})
    return actions


def _read_position(value: object) -> Position:
    record = _object(value, "initial_position")
    turn = record["side_to_move"]
    if turn == "black":
        color = Cell.BLACK
    elif turn == "white":
        color = Cell.WHITE
    else:
        raise ValueError("Initial study turn must be black or white.")
    board = record["board"]
    position = parse_legacy_board(board, side_to_move=color, victory=Victory(record["victory"]))
    if board != serialize_legacy_board(position):
        raise ValueError("Study board must contain canonical .BW# rows.")
    return position


def _read_profile(value: object) -> EngineProfile:
    profile = _object(value, "analysis profile")
    book_enabled = profile["book_enabled"]
    if type(book_enabled) is not bool:
        raise ValueError("Book enabled must be a boolean.")
    accuracy = profile["book_accuracy"]
    level = profile["level"]
    result = EngineProfile(
        engine_id=EngineId(profile["engine_id"]),
        difficulty_id=DifficultyId(profile["difficulty_id"]),
        profile_version=_integer(profile["profile_version"], "profile_version", minimum=1),
        budget_ms=_integer(profile["budget_ms"], "budget_ms", minimum=1),
        book_enabled=book_enabled,
        book_accuracy=None if accuracy is None else _integer(accuracy, "book_accuracy"),
        search_mode=_nonempty_text(profile["search_mode"], "search_mode"),
        level=None if level is None else _integer(level, "level", minimum=1),
        engine_version=_nonempty_text(profile["engine_version"], "engine_version"),
    )
    if profile["fingerprint"] != result.fingerprint:
        raise ValueError("Effective analysis profile does not match its fingerprint.")
    return result


def _coordinate(value: object) -> Coordinate:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("A study move must have two coordinates.")
    return _integer(value[0], "move x"), _integer(value[1], "move y")


def _integer(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer at least {minimum}.")
    return value


def _nonempty_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be non-empty text.")
    return value


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object.")
    return value


def _array(value: object, field: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array.")
    return value
