"""Save and replay versioned study documents using the shared JSON writer."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from time import time_ns
from unicodedata import normalize

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile
from reversi_ex.ai.result import EX_POINT_LIMIT, Candidate, CandidateRange, EngineResult, ExCandidate
from reversi_ex.ai.runtime import RULES_ID
from reversi_ex.analysis.series import legal_candidates
from reversi_ex.analysis.study_analysis import NodeEvaluation, ex_all_candidates
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.application.match import MatchSession
from reversi_ex.domain import Cell, Coordinate, Mode, Position, Victory, apply_move, resolve_turn
from reversi_ex.storage.json_files import read_json, write_json
from reversi_ex.storage.legacy_board import legacy_board_size, parse_legacy_board, serialize_legacy_board
from reversi_ex.study import StudyDocument, StudyMetadata, StudyNode

_SCHEMA_VERSION = 1
_RETIRED_BRANCH_SCHEMA_VERSION = 2
_FIXED_STUDY = "study.rexstudy.json"
_OLD_STUDY = "study.json"
_STUDY_SUFFIX = ".rexstudy.json"

_MODE_LABELS = {
    Mode.NORMAL: "通常 normal",
    Mode.CORNER_WALLS: "四隅壁 corner walls",
    Mode.LEAST: "少数勝利 least",
    Mode.RIVER64: "リバー river",
    Mode.SANDBOX: "サンドボックス sandbox",
    Mode.DUNGEON: "ダンジョン dungeon",
}
_VICTORY_LABELS = {Victory.MOST: "多数勝利 most discs", Victory.LEAST: "少数勝利 least discs"}


def save_study(path: Path | str, document: StudyDocument) -> None:
    """Save the confirmed tree, cursor and effective settings in one replacement."""
    write_json(path, _study_record(document))


def _study_record(document: StudyDocument) -> dict:
    position = document.initial_position
    config = document.analysis_config
    profile = config.profile
    nodes = document.nodes
    mainline = document.mainline
    metadata = document.metadata
    retired = document.retired_branch_roots
    return {
        "type": "study",
        "schema_version": _RETIRED_BRANCH_SCHEMA_VERSION if retired else _SCHEMA_VERSION,
        "rules_id": RULES_ID,
        "document_id": document.document_id,
        "source_match_id": document.source_match_id,
        "mode": document.mode,
        "name": document.name,
        "saved_at_ns": time_ns(),
        "metadata": {**asdict(metadata), "played_on": metadata.played_on.isoformat() if metadata.played_on else None},
        "initial_position": {
            "board": serialize_legacy_board(position),
            "side_to_move": position.side_to_move.name.lower(),
            "victory": position.victory.value,
        },
        "mainline": _mainline_actions(mainline),
        "branches": [
            {
                "parent_id": node.parent_id, "move": list(node.move),
                **({"node_id": node.node_id} if retired else {}),
            }
            for node in nodes[len(mainline):]
        ],
        **({"retired_branch_roots": list(retired)} if retired else {}),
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
    }


def load_study(path: Path | str) -> StudyDocument:
    """Return a fresh document after validating its data and every placement."""
    value = _object(read_json(path), "study document")
    try:
        return _read_study(value)
    except KeyError as error:
        raise ValueError(f"Missing study field: {error.args[0]!r}.") from error


@dataclass(frozen=True, slots=True)
class StudySummary:
    document_id: str
    source_match_id: str | None
    name: str
    metadata: StudyMetadata
    mode: Mode | None
    victory: Victory
    size: Coordinate
    saved_at_ns: int

    def matches(self, terms: tuple[str, ...]) -> bool:
        if not terms:
            return True
        info = self.metadata
        width, height = self.size
        words = (
            self.name, info.played_on.isoformat() if info.played_on else "", info.black_player, info.white_player,
            *info.tags, info.memo, _VICTORY_LABELS[self.victory], self.victory.value, RULES_ID,
            _MODE_LABELS.get(self.mode, ""), self.mode.value if self.mode is not None else "",
            f"{width}×{height}", f"{width}x{height}",
        )
        searchable = _normalize_text(" ".join(words))
        return all(term in searchable for term in terms)


class StudyLibrary:
    """Use the study document ID for durable saves and the match ID for lookup."""

    def __init__(self, save_dir: Path | str) -> None:
        self._root = Path(save_dir)
        self._archive = self._root / "studies"
        self._fixed = (self._root / _FIXED_STUDY, self._root / _OLD_STUDY)

    def _path(self, document_id: str) -> Path:
        identity = sha256(_nonempty_text(document_id, "document ID").encode("utf-8")).hexdigest()
        return self._archive / (identity + _STUDY_SUFFIX)

    def _read_entry(self, path: Path) -> tuple[StudySummary, dict] | None:
        try:
            record = _object(read_json(path), "study document")
            return _study_summary(record, path), record
        except (OSError, KeyError, ValueError):
            return None

    def save(self, document: StudyDocument) -> Path:
        """Preserve the outgoing fixed-slot study, then update the current one."""
        path = self._path(document.document_id)
        fixed = self._fixed[0]
        previous = self._read_entry(fixed)
        if previous is not None and previous[0].document_id != document.document_id:
            summary, old_record = previous
            old_path = self._path(summary.document_id)
            if not old_path.exists():
                # Validate the full tree before adopting an old compatibility record.
                _read_study(old_record)
                write_json(old_path, {**old_record, "saved_at_ns": summary.saved_at_ns})
        record = _study_record(document)
        write_json(path, record)
        write_json(fixed, record)
        return path

    def load(self, document_id: str) -> StudyDocument:
        path = self._path(document_id)
        try:
            study = load_study(path)
        except FileNotFoundError:
            for slot in self._fixed:
                previous = self._read_entry(slot)
                if previous is not None and previous[0].document_id == document_id:
                    return _read_study(previous[1])
            raise FileNotFoundError(f"No saved study with ID {document_id!r}.") from None
        if study.document_id != document_id:
            raise ValueError("Saved study does not match its library entry.")
        return study

    def delete(self, document_id: str) -> None:
        """Remove the saved study and only compatibility slots for the same identity."""
        path = self._path(document_id)
        for slot in self._fixed:
            previous = self._read_entry(slot)
            if previous is not None and previous[0].document_id == document_id:
                slot.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        identity = sha256(document_id.encode()).hexdigest()
        (self._root / f"study-{identity}.analysis.json").unlink(missing_ok=True)

    def search(self, query: str = "", *, source_match_id: str | None = None) -> tuple[StudySummary, ...]:
        terms = tuple(_normalize_text(query).split())
        entries: dict[str, StudySummary] = {}
        for path in self._archive.glob(f"*{_STUDY_SUFFIX}"):
            saved = self._read_entry(path)
            if saved is not None and self._path(saved[0].document_id) == path:
                entries[saved[0].document_id] = saved[0]
        for path in self._fixed:
            saved = self._read_entry(path)
            if saved is not None:
                entries.setdefault(saved[0].document_id, saved[0])
        return tuple(sorted(
            (entry for entry in entries.values() if entry.matches(terms)
             and (source_match_id is None or entry.source_match_id == source_match_id)),
            key=lambda entry: (-entry.saved_at_ns, entry.document_id),
        ))

    def open_for_match(self, match_id: str) -> StudyDocument | None:
        entries = self.search(source_match_id=_nonempty_text(match_id, "match ID"))
        if not entries:
            return None
        study = self.load(entries[0].document_id)
        if study.source_match_id != match_id:
            raise ValueError("Saved study no longer matches its source match.")
        return study


def _normalize_text(value: str) -> str:
    return normalize("NFKC", value).casefold()


def _study_summary(value: dict, path: Path) -> StudySummary:
    _check_header(value)
    source = value["source_match_id"]
    initial = _object(value["initial_position"], "initial_position")
    _study_color(initial["side_to_move"])
    name = value["name"]
    if not isinstance(name, str):
        raise ValueError("Study name must be text.")
    saved_at = value.get("saved_at_ns")
    return StudySummary(
        _nonempty_text(value["document_id"], "document ID"),
        None if source is None else _nonempty_text(source, "source match ID"),
        name, _read_metadata(value), None if value.get("mode") is None else Mode(value["mode"]),
        Victory(initial["victory"]), legacy_board_size(initial["board"], canonical=True),
        path.stat().st_mtime_ns if saved_at is None else _integer(saved_at, "save timestamp"),
    )


def save_study_analysis(
    path: Path | str, document: StudyDocument, evaluations: tuple[NodeEvaluation, ...],
) -> None:
    """Replace an independent analysis cache without touching the study tree."""
    write_json(path, {
        "type": "study_analysis",
        "schema_version": _SCHEMA_VERSION,
        "document_id": document.document_id,
        "evaluations": [
            {
                **asdict(replace(entry, result=replace(
                    entry.result,
                    candidates=legal_candidates(document.node_by_id(entry.node_id).position, entry.result),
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
        entries = {}
        for item in _array(value["evaluations"], "evaluations"):
            entry = _read_evaluation(_object(item, "evaluation"), document)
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


def _optional_boolean(value: object, field: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise ValueError(f"{field} must be boolean or null.")
    return value


def _optional_percent(value: object, field: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError(f"{field} must be between 0 and 100.")
    return value


def _validate_wdl(value: EngineResult | ExCandidate) -> None:
    if value.value_kind == "win_draw_loss" and (
        value.score not in (-1, 0, 1) or value.scoring_id != "wdl"
        or value.bound != "exact" or value.completeness != "exact"
    ):
        raise ValueError("A resolved win/draw/loss score requires an exact WDL outcome.")


def _read_candidate(candidate: dict) -> Candidate:
    args = (
        _coordinate(candidate["move"]), _score(candidate["score"]),
        tuple(_coordinate(move) for move in _array(candidate["pv"], "PV")),
    )
    if "value_kind" in candidate:
        typed = ExCandidate(
            *args,
            value_kind=_nonempty_text(candidate["value_kind"], "candidate value kind"),
            scoring_id=_nonempty_text(candidate["scoring_id"], "candidate scoring policy"),
            depth=_integer(candidate["depth"], "candidate depth"),
            bound=_optional_text(candidate["bound"], "candidate bound"),
            completeness=_nonempty_text(candidate["completeness"], "candidate completeness"),
            pv_complete=_optional_boolean(candidate.get("pv_complete"), "candidate PV completeness"),
        )
        _validate_wdl(typed)
        return typed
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


def _restore_legacy_ex_scores(position: Position, result: EngineResult) -> EngineResult:
    """Decode terminal PV values saved in the old mixed EX point scale."""
    scoring_id = result.scoring_id
    if (
        result.value_kind != "ex_points" or result.source != "search"
        or result.depth is None or result.score is None
        or scoring_id not in (f"ex_pt_v1_{position.victory.value}", f"ex_pt_v2_{position.victory.value}")
        or not any(type(candidate) is Candidate for candidate in result.candidates)
    ):
        return result

    def restore(candidate: Candidate) -> Candidate:
        if type(candidate) is not Candidate:
            return candidate
        kind, scoring, score, bound = result.value_kind, scoring_id, candidate.score, result.bound
        terminal_margin = None
        terminal_offset = EX_POINT_LIMIT + 1
        if abs(score) == terminal_offset:
            raise ValueError("Invalid legacy EX terminal score.")
        if abs(score) > terminal_offset:
            utility = abs(score) - terminal_offset
            terminal_margin = utility if (score > 0) != (position.victory is Victory.LEAST) else -utility
        elif score == 0:
            # A legacy zero is ambiguous unless a validated line accounts for
            # the evaluated leaf. A missing PV cannot support a comparison.
            bound = None
            if 0 < len(candidate.pv) <= result.depth:
                current = position
                for move in candidate.pv:
                    current, _ = apply_move(resolve_turn(current).position, move)
                terminal = resolve_turn(current).result
                if terminal is not None and terminal.counts.black == terminal.counts.white:
                    terminal_margin = 0
                elif terminal is None and len(candidate.pv) == result.depth:
                    bound = result.bound

        if terminal_margin is not None:
            kind, scoring, score, bound = "terminal_line_disc_difference", "actual_discs", terminal_margin, None
        elif bound == result.bound:
            return candidate
        return ExCandidate(
            candidate.move, score, candidate.pv, value_kind=kind, scoring_id=scoring,
            depth=result.depth, bound=bound, completeness="estimated",
        )

    candidates = tuple(restore(candidate) for candidate in result.candidates)
    original_best, best = result.candidates[0], candidates[0]
    if abs(result.score) > EX_POINT_LIMIT and result.score != original_best.score:
        raise ValueError("Legacy EX root score does not match its leading candidate.")
    if type(original_best) is Candidate and result.score == original_best.score:
        if not isinstance(best, ExCandidate):
            return replace(result, candidates=candidates)
        # Preserve point scores and their bounds before replacing root metadata.
        candidates = tuple(
            ExCandidate(
                candidate.move, candidate.score, candidate.pv, value_kind=result.value_kind,
                scoring_id=scoring_id, depth=result.depth, bound=result.bound, completeness="estimated",
            ) if type(candidate) is Candidate else candidate
            for candidate in candidates
        )
        return replace(
            result, candidates=candidates, score=best.score, value_kind=best.value_kind,
            scoring_id=best.scoring_id, bound=best.bound, completeness=best.completeness,
        )
    return replace(result, candidates=candidates, bound=None if result.score == 0 else result.bound)


def _read_evaluation(item: dict, document: StudyDocument) -> NodeEvaluation:
    node_id = _integer(item["node_id"], "analysis node")
    node = document.node_by_id(node_id)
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
    score = saved["score"]
    if score is None and not (
        saved["value_kind"] == "uncomputed" and saved["scoring_id"] in ("actual_discs", "wdl")
        and saved["source"] == "search" and saved["status"] in ("incomplete", "partial", "timeout")
        and candidates and all(isinstance(candidate, ExCandidate) for candidate in candidates)
    ):
        raise ValueError("An evaluated score must be an integer.")
    kwargs = dict(
        score=None if score is None else _score(score), passed=None if passed is None else Cell(passed),
        bound=_optional_text(saved["bound"], "bound"), completeness=_optional_text(saved["completeness"], "completeness"),
    )
    scope = saved.get("candidate_range")
    selective = saved.get("selective", False)
    if type(selective) is not bool:
        raise ValueError("Search selectivity must be boolean.")
    kwargs.update(
        candidate_range=None if scope is None else CandidateRange(scope),
        legal_count=_optional_integer(saved.get("legal_count"), "legal move count"),
        pv_complete=_optional_boolean(saved.get("pv_complete"), "PV completeness"),
        selective=selective,
        backend=_optional_text(saved.get("backend"), "search backend"),
        search_policy=_optional_text(saved.get("search_policy"), "search policy"),
        search_revision=_optional_text(saved.get("search_revision"), "search revision"),
        termination_reason=_optional_text(saved.get("termination_reason"), "termination reason"),
    )
    asset_id = _nonempty_text(item["asset_id"], "asset identity")
    result_asset_id = _optional_text(saved.get("asset_id"), "result asset identity")
    if result_asset_id is not None:
        if result_asset_id != asset_id:
            raise ValueError("Result asset identity does not match the analysis entry.")
        kwargs["asset_id"] = result_asset_id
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
    _validate_wdl(result)
    if legal_candidates(node.position, result) != result.candidates:
        raise ValueError(f"Invalid candidates or principal variation at node {node_id}.")
    profile = _read_profile(item["profile"])
    requested_scoring = _optional_text(item["requested_scoring_id"], "requested scoring policy")
    if profile.engine_id is EngineId.EX and type(result) is EngineResult:
        if result.candidate_range is CandidateRange.ALL_CANDIDATES and not ex_all_candidates(node.position, result):
            raise ValueError(f"Analysis result does not cover the declared candidates at node {node_id}.")
        result = _restore_legacy_ex_scores(node.position, result)
        if (
            requested_scoring == "actual_discs" and result.status == "complete" and not (
                result.value_kind in ("exact_disc_difference", "terminal_disc_difference")
                and result.scoring_id == "actual_discs" and result.completeness == result.bound == "exact"
                and result.score is not None
            )
        ):
            result = replace(result, status="incomplete")
    return NodeEvaluation(
        node_id, node.position.position_hash, profile, requested_scoring,
        RULES_ID, asset_id, result,
    )


def _score(value: object) -> int:
    if type(value) is not int:
        raise ValueError("An evaluated score must be an integer.")
    return value


def _check_header(value: dict) -> int:
    version = _integer(value["schema_version"], "schema_version")
    if value["type"] != "study" or version not in (_SCHEMA_VERSION, _RETIRED_BRANCH_SCHEMA_VERSION):
        raise ValueError("Unsupported study document type or schema version.")
    if value["rules_id"] != RULES_ID:
        raise ValueError("Unsupported study rules version.")
    if ("retired_branch_roots" in value) != (version == _RETIRED_BRANCH_SCHEMA_VERSION):
        raise ValueError("Study tombstones do not match the document version.")
    return version


def _read_metadata(value: dict) -> StudyMetadata:
    if "metadata" not in value:
        return StudyMetadata()
    data = _object(value["metadata"], "study metadata")
    played_on = data["played_on"]
    if played_on is not None:
        if not isinstance(played_on, str):
            raise ValueError("Study date must use YYYY-MM-DD.")
        parsed = date.fromisoformat(played_on)
        if parsed.isoformat() != played_on:
            raise ValueError("Study date must use YYYY-MM-DD.")
    else:
        parsed = None
    return StudyMetadata(
        played_on=parsed, black_player=data["black_player"], white_player=data["white_player"],
        tags=tuple(_array(data["tags"], "study tags")), memo=data["memo"],
    )


def _read_study(value: dict) -> StudyDocument:
    retired_schema = _check_header(value) == _RETIRED_BRANCH_SCHEMA_VERSION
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
        "metadata": _read_metadata(value),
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
        added = document.create_branch()
        if retired_schema and added.node_id != _integer(branch["node_id"], "branch node_id"):
            raise ValueError("Saved branch ID does not match its original append order.")

    annotated = set()
    for item in _array(value["annotations"], "annotations"):
        annotation = _object(item, "annotation")
        node_id = _integer(annotation["node_id"], "annotation node_id")
        if node_id in annotated:
            raise ValueError(f"Duplicate annotation for study node {node_id}.")
        document.set_annotation(annotation["text"], node_id=node_id)
        annotated.add(node_id)
    if retired_schema:
        roots = tuple(_integer(root, "retired root ID")
                      for root in _array(value["retired_branch_roots"], "retired branch roots"))
        if not roots:
            raise ValueError("A retired-branch document must have at least one tombstone.")
        document.select_node(0)
        document.restore_retired_branches(roots)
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


def _study_color(turn: object) -> Cell:
    if turn == "black":
        return Cell.BLACK
    if turn == "white":
        return Cell.WHITE
    raise ValueError("Initial study turn must be black or white.")


def _read_position(value: object) -> Position:
    record = _object(value, "initial_position")
    board = record["board"]
    position = parse_legacy_board(board, side_to_move=_study_color(record["side_to_move"]),
                                  victory=Victory(record["victory"]))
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
