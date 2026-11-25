"""Schedule research on the shared runtime and retain completed node results."""

from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from uuid import uuid4

from reversi_ex.ai.native import NativeResult, native_terminal_result
from reversi_ex.ai.profiles import (
    EX_ENGINE_VERSION, EX_ENGINE_VERSIONS, EX_EXPERIMENTAL_VERSION,
    EX_GEOMETRY_WEIGHTS, EX_NATIVE_VERSION, EX_PYTHON_POLICY, EX_PYTHON_SEARCH_REVISION, EX_TRIAL_POLICY,
    EngineId, EngineProfile, ex_evaluation_asset,
)
from reversi_ex.ai.result import CandidateRange, EngineResult, ExCandidate
from reversi_ex.ai.runtime import RULES_ID, SearchKind, SearchReply, SearchRequest, SearchRuntime, capability_reason
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.domain import Cell, Color, Coordinate, Position, Victory, legal_moves, opponent, resolve_turn
from reversi_ex.study import StudyDocument, StudyNode


def _has_evaluation(result: EngineResult, requested_scoring_id: str | None) -> bool:
    return (
        result.source not in ("none", "fallback")
        and result.status in ("complete", "timeout", "partial", "incomplete")
        and ((result.score is not None and result.value_kind != "uncomputed") or result.has_unresolved_proof(requested_scoring_id))
    )


@lru_cache(maxsize=16)
def _study_turn_moves(position: Position) -> tuple[Color | None, frozenset[Coordinate]]:
    moves = legal_moves(position)
    if moves:
        return None, frozenset(move.coordinate for move in moves)
    moves = legal_moves(position, opponent(position.side_to_move))
    return position.side_to_move if moves else None, frozenset(move.coordinate for move in moves)


def ex_all_candidates(position: Position, result: EngineResult) -> bool:
    """Check the result covers one completed EX analysis iteration."""
    if result.candidate_range not in (None, CandidateRange.ALL_CANDIDATES):
        return False
    passed, legal = _study_turn_moves(position)
    legal_count = result.legal_count
    if legal_count is None and result.candidate_range is None:
        legal_count = len(legal)  # The format before EXAI did not record a count.
    return (
        result.passed is passed and legal_count == len(result.candidates) == len(legal)
        and {candidate.move for candidate in result.candidates} == legal
        and all(
            not isinstance(candidate, ExCandidate) or candidate.depth == result.depth
            for candidate in result.candidates
        )
    )


def _all_ex_proofs(result: EngineResult, position: Position) -> bool:
    """Validate the certificate metadata after the caller has checked move coverage."""
    kind = {"actual_discs": "exact_disc_difference", "wdl": "win_draw_loss"}.get(result.scoring_id)
    if (kind is None or result.value_kind != kind or result.selective or result.source != "search"
            or result.bound != "exact" or result.completeness != "exact"
            or result.depth is None or result.depth < 1 or result.candidate_range != CandidateRange.ALL_CANDIDATES
            or not result.candidates or result.score != result.candidates[0].score):
        return False
    limit = 1 if result.scoring_id == "wdl" else len(position.stones) - position.topology.wall_mask.count(1)
    sign = -1 if result.passed is not None else 1
    if result.scoring_id == "actual_discs" and position.victory is Victory.LEAST:
        sign *= -1
    previous = limit
    for candidate in result.candidates:
        if (not isinstance(candidate, ExCandidate) or candidate.scoring_id != result.scoring_id
                or candidate.value_kind != kind or candidate.bound != "exact" or candidate.completeness != "exact"
                or type(candidate.score) is not int or abs(candidate.score) > limit
                or sign * candidate.score > previous):
            return False
        previous = sign * candidate.score
    return True


@dataclass(frozen=True, slots=True)
class NodeEvaluation:
    node_id: int
    position_hash: str
    profile: EngineProfile
    requested_scoring_id: str | None
    rules_id: str
    asset_id: str
    result: EngineResult

    @property
    def actual_engine_version(self) -> str:
        if self.profile.engine_version == EX_NATIVE_VERSION and self.result.backend == "ex-python-fallback":
            return EX_ENGINE_VERSION
        return self.profile.engine_version

    @property
    def key(self) -> tuple:
        result = self.result
        asset = self.asset_id
        if self.profile.engine_id is EngineId.EGAROUCID and result.source != "rules" and result.asset_id is None:
            asset = f"unverified:{asset}"
        return (
            self.node_id, self.position_hash, self.profile.fingerprint, self.requested_scoring_id,
            self.rules_id, asset, result.value_kind, result.scoring_id, result.source,
            result.candidate_range, result.selective, result.backend, result.completeness, result.bound,
            getattr(result, "mpc_percent", None), result.search_policy, result.search_revision,
        )


class StudyAnalysis:
    """Own only this document's current and full-line analysis requests."""

    def __init__(self, document: StudyDocument, runtime: SearchRuntime) -> None:
        self.document = document
        self._runtime = runtime
        self._unverified_asset_id = f"unverified-session:{uuid4().hex}"
        self._evaluations: dict[tuple, NodeEvaluation] = {}
        self.evaluation_revision = 0
        self._current: SearchRequest | None = None
        self._current_preparing: SearchRequest | None = None
        self._current_stopping = False
        self._current_reply: SearchReply | None = None
        self._full: SearchRequest | None = None
        self._full_preparing: SearchRequest | None = None
        self._full_stopping = False
        self._full_verifying: SearchRequest | None = None
        self._remaining: deque[StudyNode] = deque()
        self._deferred_native: dict[int, list[NodeEvaluation]] = {}
        self._total = 0
        self._finished = 0
        self._issues: dict[int, SearchReply] = {}
        self._cursor = document.selection_revision
        self._revision = document.analysis_revision

    @property
    def evaluations(self) -> tuple[NodeEvaluation, ...]:
        """Retained results for historical graphs, export and independent cache saves."""
        return tuple(self._evaluations.values())

    def restore(self, evaluations: tuple[NodeEvaluation, ...]) -> None:
        self._evaluations.update((entry.key, entry) for entry in evaluations)
        self.evaluation_revision += 1

    def selected_evaluation(self) -> NodeEvaluation | None:
        """Return a compatible cached result for the active view and automatic analysis."""
        node = self.document.selected_node
        position_hash = node.position.position_hash
        config = self.document.analysis_config
        active_asset = self._active_native_asset(config.profile)
        entries = (
            entry for entry in reversed(self._evaluations.values())
            if entry.node_id == node.node_id and entry.position_hash == position_hash
            and self._can_reuse(entry, config, node, active_asset)
        )
        if config.profile.engine_id is EngineId.EX:
            return max(entries, key=lambda e: (
                e.result.completeness == "exact", e.result.depth or 0, e.result.status != "partial",
            ), default=None)
        return next(entries, None)

    def _active_native_asset(self, profile: EngineProfile) -> str | None:
        if profile.engine_id is not EngineId.EGAROUCID:
            return None
        return self._runtime.native_asset_id(profile)

    def _can_reuse(
        self, entry: NodeEvaluation, config: AnalysisConfig, node: StudyNode, active_asset: str | None,
        *, before_bridge_preparation: bool = False,
    ) -> bool:
        result = entry.result
        if (entry.profile != config.profile or entry.requested_scoring_id != config.scoring_id
                or entry.rules_id != RULES_ID or result.perspective is not node.position.side_to_move
                or not _has_evaluation(result, config.scoring_id)):
            return False
        if result.source == "rules":
            terminal = resolve_turn(node.position).result
            if terminal is None:
                return False
            if config.profile.engine_id is EngineId.EGAROUCID:
                return result == native_terminal_result(
                    node.position, terminal, config.profile, config.scoring_id,
                )
            counts = terminal.counts
            margin = counts.black - counts.white
            if result.perspective is Cell.WHITE:
                margin = -margin
            if config.scoring_id == "wdl":
                expected = (0 if terminal.winner is None else 1 if terminal.winner is result.perspective else -1)
                score_type = ("win_draw_loss", "wdl", expected)
            else:
                score_type = ("terminal_disc_difference", "actual_discs", margin)
            return (
                (result.value_kind, result.scoring_id, result.score) == score_type
                and result.status == "complete" and result.bound == result.completeness == "exact"
                and ex_all_candidates(node.position, result)
            )
        if config.scoring_id is not None and result.scoring_id != config.scoring_id:
            return False
        if config.profile.engine_id is EngineId.EX:
            if config.profile.engine_version not in EX_ENGINE_VERSIONS or not ex_all_candidates(node.position, result):
                return False
            # Modern EX records certify each candidate separately. Keep the actual
            # asset and PV metadata even when a proof survives a backend change.
            if result.completeness == "exact":
                return (entry.asset_id == (result.asset_id or "builtin")
                        and _all_ex_proofs(result, node.position))
            version = config.profile.engine_version
            if version == EX_NATIVE_VERSION:
                if result.selective:
                    return False
                if result.backend == "ex-python-fallback":
                    if result.value_kind == "ex_points" and result.scoring_id != f"ex_pt_v3_{node.position.victory.value}":
                        return False
                    return (result.search_revision == EX_PYTHON_SEARCH_REVISION and result.search_policy == EX_PYTHON_POLICY
                            and entry.asset_id == result.asset_id == EX_GEOMETRY_WEIGHTS and self._runtime.ex_fallback_only())
                if (result.search_policy not in ("ex-v6-controller-1", "ex-v6-pvs-1")
                        or not self._runtime.matches_ex_search(result)):
                    return False
            else:
                policy = EX_TRIAL_POLICY if version == EX_EXPERIMENTAL_VERSION else EX_PYTHON_POLICY
                if (result.backend != "ex-python" or result.search_revision != EX_PYTHON_SEARCH_REVISION
                        or result.search_policy != policy):
                    return False
            asset = ex_evaluation_asset(config.profile)
            return (asset is not None and entry.asset_id == asset
                    and (result.asset_id == asset or asset == "builtin" and result.asset_id is None))
        return (active_asset is not None and entry.asset_id == result.asset_id == active_asset
                and result.search_revision is not None and result.search_policy == config.profile.search_mode
                and result.backend in ("egaroucid-avx2", "egaroucid-generic")
                and (before_bridge_preparation or (result.backend, result.search_revision) == self._runtime.egaroucid_search()))

    @staticmethod
    def _completed_for_full(result: EngineResult, config: AnalysisConfig, node: StudyNode) -> bool:
        if result.source == "rules":
            return True  # _can_reuse already verified the terminal result.
        if config.profile.engine_id is EngineId.EX:
            if result.depth is None or result.depth <= 0 or not ex_all_candidates(node.position, result):
                return False
            if config.scoring_id in ("wdl", "actual_discs") or result.completeness == "exact":
                return _all_ex_proofs(result, node.position)
            if config.profile.engine_version == EX_NATIVE_VERSION and result.status == "partial":
                return False
            return True
        if not isinstance(result, NativeResult) or not result.completes_profile(config.profile):
            return False
        turn = resolve_turn(node.position)
        return (
            turn.result is None and result.passed == turn.passed
            and {candidate.move for candidate in result.candidates} == {move.coordinate for move in legal_moves(turn.position)}
        )

    @property
    def current_pending(self) -> bool:
        self._sync()
        return self._current is not None or self._current_preparing is not None

    @property
    def current_preparing(self) -> bool:
        self._sync()
        return self._current_preparing is not None or (
            isinstance(self._runtime, SearchRuntime) and self._runtime.ex_preparing(self._current)
        )

    @property
    def current_reply(self) -> SearchReply | None:
        self._sync()
        reply = self._current_reply
        node = self.document.selected_node
        if (reply is not None and reply.request.matches(**self._request_fields(SearchKind.ANALYSIS, node))
                and not self._foreign_native_asset(reply)):
            return reply
        return None

    @property
    def full_pending(self) -> bool:
        self._sync()
        return self._full is not None or self._full_verifying is not None or bool(self._remaining)

    @property
    def stopping(self) -> bool:
        return self._current_stopping or self._full_stopping

    @property
    def progress(self) -> tuple[int, int]:
        return self._finished, self._total

    @property
    def issues(self) -> tuple[SearchReply, ...]:
        return tuple(self._issues.values())

    def _request_fields(self, kind: SearchKind, node: StudyNode) -> dict:
        config = self.document.analysis_config
        return dict(
            kind=kind, document_id=self.document.document_id, node_id=node.node_id,
            position_revision=node.node_id, position=node.position, profile=config.profile,
            settings_revision=self.document.analysis_revision, color=node.position.side_to_move,
            scoring_id=config.scoring_id,
        )

    def _cancel_current(self, *, clear_reply: bool) -> None:
        if self._current_preparing is not None:
            self._runtime.cancel(self._current_preparing)
            self._current_preparing = None
        if self._current is not None:
            self._runtime.cancel(self._current)
            self._current = None
        self._current_stopping = False
        if clear_reply:
            self._current_reply = None

    def stop_current(self) -> None:
        self._sync()
        if self._current_preparing is not None:
            request = self._current_preparing
            self._cancel_current(clear_reply=False)
            if self._current_reply is None:
                self._current_reply = SearchReply(request, "cancelled")
        if self._current is not None and not self._current_stopping:
            self._current_stopping = True
            self._runtime.stop_analysis(self._current)
            self.update()

    def stop_full(self) -> None:
        self._sync()
        self._cancel_full_preparation()
        self._remaining.clear()
        if self._full is not None and not self._full_stopping:
            self._full_stopping = True
            self._runtime.stop_analysis(self._full)
            self.update()

    def _cancel_full(self) -> None:
        if self._full is not None:
            self._runtime.cancel(self._full)
            self._full = None
        self._full_stopping = False
        self._deferred_native.clear()
        self._cancel_full_preparation()
        self._remaining.clear()

    def _cancel_full_preparation(self) -> None:
        for request in (self._full_preparing, self._full_verifying):
            if request is not None:
                self._runtime.cancel(request)
        self._full_preparing = self._full_verifying = None

    def stop(self) -> None:
        """Invalidate outstanding work when leaving or replacing the view."""
        self._cancel_current(clear_reply=True)
        self._cancel_full()

    def clear(self) -> None:
        self.stop()
        self._current_reply = None
        self._evaluations.clear()
        self.evaluation_revision += 1
        self._issues.clear()
        self._finished = self._total = 0

    def _sync(self) -> None:
        revision = self.document.analysis_revision
        if self._revision != revision:
            self._finished = self._total = 0
            self._issues.clear()
        cursor = self.document.selection_revision
        if self._cursor != cursor or self._revision != revision:
            self._cancel_current(clear_reply=True)
            self._cancel_full()
            self._cursor = cursor
            self._revision = revision

    def _migrate_for_search(self) -> None:
        config = self.document.analysis_config
        upgraded = config.for_new_search()
        if upgraded != config:
            self.document.set_analysis_config(upgraded)
            self._sync()

    def start_current(self, *, retry_native: bool = False) -> bool:
        """Explicitly search the selected position even when a cached result exists."""
        self._sync()
        if self._current_stopping:
            return False
        self._migrate_for_search()
        self._cancel_current(clear_reply=False)
        request = SearchRequest(**self._request_fields(SearchKind.ANALYSIS, self.document.selected_node))
        if (retry_native and request.profile.engine_version in (EX_NATIVE_VERSION, EX_EXPERIMENTAL_VERSION)
                and isinstance(self._runtime, SearchRuntime)):
            self._runtime.reconnect_ex()
        return self._start_current_when_ready(request, retry_native=retry_native)

    def _readiness(self, request: SearchRequest, *, retry_native: bool = False) -> str | None:
        if (request.profile.engine_id is EngineId.EX
                or capability_reason(request.position, request.profile, request.scoring_id) is not None):
            return None  # The scheduler handles rules results and unsupported requests directly.
        return self._runtime.prepare_native(request, retry=retry_native)

    def _start_current_when_ready(self, request: SearchRequest, *, retry_native: bool = False) -> bool:
        readiness = self._readiness(request, retry_native=retry_native)
        if readiness == "native_preparing":
            self._current_preparing = request
            return True
        self._current_preparing = None
        if readiness is not None:
            self._current_reply = SearchReply(request, readiness)
            return False
        if not self._runtime.submit(request):
            self._runtime.cancel(request)
            return False
        self._current = request
        return True

    def start_full(self, *, recompute: bool = False) -> None:
        """Schedule the mainline, skipping compatible results unless recompute is requested."""
        self._sync()
        if self._full_stopping:
            return
        self._migrate_for_search()
        self._cancel_full()
        self._issues.clear()
        config = self.document.analysis_config
        mainline = self.document.mainline
        self._total = len(mainline)
        self._finished = 0
        if (not recompute and config.profile.engine_id is EngineId.EGAROUCID
                and self._active_native_asset(config.profile) is None):
            positions = {node.node_id: node for node in mainline}
            verifying = next((
                positions[entry.node_id] for entry in self._evaluations.values()
                if entry.node_id in positions
                and entry.result.source != "rules" and entry.result.asset_id is not None
                and entry.position_hash == positions[entry.node_id].position.position_hash
                and self._can_reuse(entry, config, positions[entry.node_id], entry.result.asset_id, before_bridge_preparation=True)
                and self._completed_for_full(entry.result, config, positions[entry.node_id])
            ), None)
            if verifying is not None:
                self._full_verifying = SearchRequest(**self._request_fields(SearchKind.FULL_ANALYSIS, verifying))
        if self._full_verifying is None:
            self._queue_full(mainline, recompute=recompute)
        self.update()

    def _queue_full(self, mainline: tuple[StudyNode, ...], *, recompute: bool = False) -> None:
        config = self.document.analysis_config
        active_asset = self._active_native_asset(config.profile)
        positions = {node.node_id: node for node in mainline}
        completed = {
            entry.node_id for entry in self._evaluations.values()
            if entry.node_id in positions and entry.position_hash == positions[entry.node_id].position.position_hash
            and self._can_reuse(entry, config, positions[entry.node_id], active_asset)
            and self._completed_for_full(entry.result, config, positions[entry.node_id])
        } if not recompute else set()
        # A cold worker has not identified its DLL yet. Recheck outstanding
        # estimates after the first node actually ran on this installation.
        self._deferred_native.clear()
        if config.profile.engine_version == EX_NATIVE_VERSION and not recompute:
            for entry in self._evaluations.values():
                node = positions.get(entry.node_id)
                if (node is not None and node.node_id not in completed and entry.position_hash == node.position.position_hash
                        and entry.result.backend in ("ex-native-generic-v2", "ex-native-avx2-v2")
                        and entry.result.search_revision is not None):
                    self._deferred_native.setdefault(node.node_id, []).append(entry)
        self._remaining.extend(node for node in mainline if node.node_id not in completed)
        self._finished = self._total - len(self._remaining)

    def _foreign_native_asset(self, reply: SearchReply) -> bool:
        result = reply.result
        if (reply.request.profile.engine_id is not EngineId.EGAROUCID or result is None
                or result.source in ("none", "fallback", "rules") or result.asset_id is None):
            return False
        return result.asset_id != self._active_native_asset(reply.request.profile)

    def _record(self, reply: SearchReply) -> bool:
        result = reply.result
        if (
            result is None or not _has_evaluation(result, reply.request.scoring_id)
            or result.perspective is not reply.request.side_to_move
            or reply.status != result.status or self._foreign_native_asset(reply)
        ):
            return False
        request = reply.request
        asset_id = result.asset_id or "builtin"
        if request.profile.engine_id is EngineId.EGAROUCID and result.source != "rules" and result.asset_id is None:
            asset_id = self._unverified_asset_id
        entry = NodeEvaluation(
            request.node_id, request.position_hash, request.profile, request.scoring_id,
            request.rules_id, asset_id, result,
        )
        previous = self._evaluations.get(entry.key)
        if previous is not None:
            config = self.document.analysis_config
            node = self.document.node_by_id(request.node_id)
            if self._completed_for_full(previous.result, config, node) and not self._completed_for_full(result, config, node):
                return True
            if (request.profile.engine_id is EngineId.EX and previous.result.depth is not None
                    and result.depth is not None and previous.result.depth > result.depth
                    and previous.result.status != "partial"):
                return True
        self._evaluations.pop(entry.key, None)
        self._evaluations[entry.key] = entry
        self.evaluation_revision += 1
        return True

    @staticmethod
    def _check_candidate_scope(reply: SearchReply) -> SearchReply:
        request, result = reply.request, reply.result
        if (request.profile.engine_id is EngineId.EX and result is not None
                and _has_evaluation(result, request.scoring_id)
                and not ex_all_candidates(request.position, result)):
            return SearchReply(request, "failed", error="The EX result does not cover all legal candidates.")
        return reply

    def update(self) -> None:
        self._sync()
        if self._current_preparing is not None:
            self._start_current_when_ready(self._current_preparing)
        if self._current is not None:
            request = self._current
            reply = self._runtime.poll(request)
            if reply is not None:
                self._current = None
                stopped = self._current_stopping
                self._current_stopping = False
                if reply.request == request and request.matches(
                    **self._request_fields(SearchKind.ANALYSIS, self.document.selected_node)
                ):
                    if reply.status == "preempted" and not stopped:
                        self.start_current()
                    else:
                        reply = self._check_candidate_scope(reply)
                        if reply.result is not None and reply.result.perspective is not request.side_to_move:
                            reply = SearchReply(request, "failed", error="The result has the wrong score perspective.")
                        if self._foreign_native_asset(reply):
                            reply = SearchReply(request, "failed", error="The native evaluation assets changed.")
                        accepted = self._record(reply)
                        if not stopped or accepted or self._current_reply is None:
                            self._current_reply = reply

        if self._full is not None:
            request = self._full
            reply = self._runtime.poll(request)
            if reply is not None:
                self._full = None
                stopped = self._full_stopping
                self._full_stopping = False
                node = self.document.mainline[request.node_id]
                if reply.request == request and request.matches(**self._request_fields(SearchKind.FULL_ANALYSIS, node)):
                    if stopped or reply.status != "preempted":
                        reply = self._check_candidate_scope(reply)
                        if not stopped:
                            self._remaining.popleft()
                        recorded = self._record(reply)
                        if (recorded and reply.result is not None
                                and self._completed_for_full(reply.result, self.document.analysis_config, node)):
                            self._finished += 1
                        elif not stopped:
                            self._issues[node.node_id] = reply

        verification = self._full_verifying
        if verification is not None:
            if self._readiness(verification) == "native_preparing":
                return
            self._full_verifying = None
            self._queue_full(self.document.mainline)

        self._advance_full()
        if verification is not None:
            self._runtime.cancel(verification)

    def _advance_full(self) -> None:
        while self._full is None and self._remaining and not self.current_pending:
            node = self._remaining[0]
            config = self.document.analysis_config
            if any(self._can_reuse(entry, config, node, None) and self._completed_for_full(entry.result, config, node)
                   for entry in self._deferred_native.pop(node.node_id, ())):
                self._remaining.popleft()
                self._finished += 1
                continue
            request = self._full_preparing or SearchRequest(**self._request_fields(SearchKind.FULL_ANALYSIS, node))
            readiness = self._readiness(request)
            if readiness == "native_preparing":
                self._full_preparing = request
                return
            self._full_preparing = None
            if readiness is not None:
                self._remaining.popleft()
                self._issues[node.node_id] = SearchReply(request, readiness)
            elif self._runtime.submit(request):
                self._full = request
            else:
                self._runtime.cancel(request)
                self._cancel_full()
            return
