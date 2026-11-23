"""Schedule research on the shared runtime and retain completed node results."""

from collections import deque
from dataclasses import dataclass
from uuid import uuid4

from reversi_ex.ai.native import native_terminal_result
from reversi_ex.ai.profiles import EX_ENGINE_VERSIONS, EngineId, EngineProfile
from reversi_ex.ai.result import EngineResult
from reversi_ex.ai.runtime import RULES_ID, SearchKind, SearchReply, SearchRequest, SearchRuntime, capability_reason
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.domain import resolve_turn
from reversi_ex.study import StudyDocument, StudyNode


def _has_evaluation(result: EngineResult) -> bool:
    return (
        result.score is not None and result.value_kind != "uncomputed"
        and result.source not in ("none", "fallback")
        and result.status in ("complete", "timeout", "partial", "incomplete")
    )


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
    def key(self) -> tuple:
        result = self.result
        asset = self.asset_id
        if self.profile.engine_id is EngineId.EGAROUCID and result.source != "rules" and result.asset_id is None:
            asset = f"unverified:{asset}"
        return (
            self.node_id, self.position_hash, self.profile.fingerprint, self.requested_scoring_id,
            self.rules_id, asset, result.value_kind, result.scoring_id, result.source,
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
        self._full_stopping = False
        self._full_verifying: StudyNode | None = None
        self._remaining: deque[StudyNode] = deque()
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
        return next((
            entry for entry in reversed(self._evaluations.values())
            if entry.node_id == node.node_id and entry.position_hash == position_hash
            and self._can_reuse(entry, config, node, active_asset)
        ), None)

    def _active_native_asset(self, profile: EngineProfile) -> str | None:
        if profile.engine_id is not EngineId.EGAROUCID:
            return None
        return self._runtime.native_asset_id(profile)

    def _can_reuse(
        self, entry: NodeEvaluation, config: AnalysisConfig, node: StudyNode, active_asset: str | None,
    ) -> bool:
        result = entry.result
        if (entry.profile != config.profile or entry.requested_scoring_id != config.scoring_id
                or entry.rules_id != RULES_ID or result.perspective is not node.position.side_to_move
                or not _has_evaluation(result)):
            return False
        if result.source == "rules":
            if config.profile.engine_id is EngineId.EGAROUCID:
                terminal = resolve_turn(node.position).result
                return terminal is not None and result == native_terminal_result(
                    node.position, terminal, config.profile, config.scoring_id,
                )
            return result.value_kind == "terminal_disc_difference" and result.scoring_id == "actual_discs"
        if config.scoring_id is not None and result.scoring_id != config.scoring_id:
            return False
        if config.profile.engine_id is EngineId.EX:
            return (config.profile.engine_version in EX_ENGINE_VERSIONS
                    and entry.asset_id == "builtin" and result.asset_id in (None, "builtin"))
        return active_asset is not None and entry.asset_id == result.asset_id == active_asset

    @property
    def current_pending(self) -> bool:
        self._sync()
        return self._current is not None or self._current_preparing is not None

    @property
    def current_preparing(self) -> bool:
        self._sync()
        return self._current_preparing is not None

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
            self._current_preparing = None
            if self._current_reply is None:
                self._current_reply = SearchReply(request, "cancelled")
        if self._current is not None and not self._current_stopping:
            self._current_stopping = True
            self._runtime.stop_analysis(self._current)
            self.update()

    def stop_full(self) -> None:
        self._sync()
        self._full_verifying = None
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
        self._full_verifying = None
        self._remaining.clear()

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

    def start_current(self, *, retry_native: bool = False) -> bool:
        """Explicitly search the selected position even when a cached result exists."""
        self._sync()
        if self._current_stopping:
            return False
        self._cancel_current(clear_reply=False)
        request = SearchRequest(**self._request_fields(SearchKind.ANALYSIS, self.document.selected_node))
        return self._start_current_when_ready(request, retry_native=retry_native)

    def _readiness(self, request: SearchRequest, *, retry_native: bool = False) -> str | None:
        if (request.profile.engine_id is EngineId.EX
                or capability_reason(request.position, request.profile, request.scoring_id) is not None):
            return None  # The scheduler handles rules results and unsupported requests directly.
        return self._runtime.prepare_native(request.position, request.profile, retry=retry_native)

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
            return False
        self._current = request
        return True

    def start_full(self, *, recompute: bool = False) -> None:
        """Schedule the mainline, skipping compatible results unless recompute is requested."""
        self._sync()
        if self._full_stopping:
            return
        self._cancel_full()
        self._issues.clear()
        config = self.document.analysis_config
        mainline = self.document.mainline
        self._total = len(mainline)
        self._finished = 0
        if (not recompute and config.profile.engine_id is EngineId.EGAROUCID
                and self._active_native_asset(config.profile) is None):
            positions = {node.node_id: node for node in mainline}
            self._full_verifying = next((
                positions[entry.node_id] for entry in self._evaluations.values()
                if entry.node_id in positions and entry.profile == config.profile
                and entry.requested_scoring_id == config.scoring_id and entry.rules_id == RULES_ID
                and entry.result.source != "rules" and entry.result.asset_id is not None
                and entry.position_hash == positions[entry.node_id].position.position_hash
            ), None)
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
        } if not recompute else set()
        self._remaining.extend(
            node for node in mainline if node.node_id not in completed
        )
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
            result is None or not _has_evaluation(result) or result.perspective is not reply.request.side_to_move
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
        self._evaluations.pop(entry.key, None)
        self._evaluations[entry.key] = entry
        self.evaluation_revision += 1
        return True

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
                    if stopped:
                        if self._record(reply):
                            self._finished += 1
                    elif reply.status != "preempted":
                        self._remaining.popleft()
                        self._finished += 1
                        if not self._record(reply):
                            self._issues[node.node_id] = reply

        if self._full_verifying is not None:
            config = self.document.analysis_config
            if self._active_native_asset(config.profile) is None and self._runtime.prepare_native(
                self._full_verifying.position, config.profile,
            ) == "native_preparing":
                return
            self._full_verifying = None
            self._queue_full(self.document.mainline)

        if self._full is None and self._remaining and not self.current_pending:
            node = self._remaining[0]
            request = SearchRequest(**self._request_fields(SearchKind.FULL_ANALYSIS, node))
            readiness = self._readiness(request)
            if readiness == "native_preparing":
                return
            if readiness is not None:
                self._remaining.popleft()
                self._finished += 1
                self._issues[node.node_id] = SearchReply(request, readiness)
            elif self._runtime.submit(request):
                self._full = request
            else:
                self._cancel_full()
