"""Schedule research on the shared runtime and retain completed node results."""

from collections import deque
from dataclasses import dataclass
from uuid import uuid4

from reversi_ex.ai.profiles import EX_ENGINE_VERSIONS, EngineId, EngineProfile
from reversi_ex.ai.result import EngineResult
from reversi_ex.ai.runtime import RULES_ID, SearchKind, SearchReply, SearchRequest, SearchRuntime
from reversi_ex.application.configuration import AnalysisConfig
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

    def __init__(
        self, document: StudyDocument, runtime: SearchRuntime, *, native_asset_id: str | None = None,
    ) -> None:
        """Require independently verified active assets to reuse retained native scores."""
        self.document = document
        self._runtime = runtime
        self._native_asset_id = native_asset_id
        self._unverified_asset_id = f"unverified-session:{uuid4().hex}"
        self._evaluations: dict[tuple, NodeEvaluation] = {}
        self.evaluation_revision = 0
        self._current: SearchRequest | None = None
        self._current_reply: SearchReply | None = None
        self._full: SearchRequest | None = None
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
        return next((
            entry for entry in reversed(self._evaluations.values())
            if entry.node_id == node.node_id and entry.position_hash == position_hash
            and entry.result.perspective is node.position.side_to_move and self._can_reuse(entry, config)
        ), None)

    def _can_reuse(self, entry: NodeEvaluation, config: AnalysisConfig) -> bool:
        result = entry.result
        if (entry.profile != config.profile or entry.requested_scoring_id != config.scoring_id
                or entry.rules_id != RULES_ID or not _has_evaluation(result)):
            return False
        if result.source == "rules":
            return result.value_kind == "terminal_disc_difference" and result.scoring_id == "actual_discs"
        if config.scoring_id is not None and result.scoring_id != config.scoring_id:
            return False
        if config.profile.engine_id is EngineId.EX:
            return (config.profile.engine_version in EX_ENGINE_VERSIONS
                    and entry.asset_id == "builtin" and result.asset_id in (None, "builtin"))
        return self._native_asset_id is not None and entry.asset_id == result.asset_id == self._native_asset_id

    @property
    def current_pending(self) -> bool:
        self._sync()
        return self._current is not None

    @property
    def current_reply(self) -> SearchReply | None:
        self._sync()
        reply = self._current_reply
        node = self.document.selected_node
        if reply is not None and reply.request.matches(**self._request_fields(SearchKind.ANALYSIS, node)):
            return reply
        return None

    @property
    def full_pending(self) -> bool:
        self._sync()
        return self._full is not None or bool(self._remaining)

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
        if self._current is not None:
            self._runtime.cancel(self._current)
            self._current = None
        if clear_reply:
            self._current_reply = None

    def stop_current(self) -> None:
        self._cancel_current(clear_reply=False)

    def stop_full(self) -> None:
        if self._full is not None:
            self._runtime.cancel(self._full)
            self._full = None
        self._remaining.clear()

    def stop(self) -> None:
        self.stop_current()
        self.stop_full()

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
            self.stop_full()
            self._finished = self._total = 0
            self._issues.clear()
        cursor = self.document.selection_revision
        if self._cursor != cursor or self._revision != revision:
            self._cancel_current(clear_reply=True)
            self._cursor = cursor
            self._revision = revision

    def start_current(self) -> bool:
        """Explicitly search the selected position even when a cached result exists."""
        self._sync()
        self.stop_current()
        request = SearchRequest(**self._request_fields(SearchKind.ANALYSIS, self.document.selected_node))
        if not self._runtime.submit(request):
            return False
        self._current = request
        return True

    def start_full(self, *, recompute: bool = False) -> None:
        """Schedule the mainline, skipping compatible results unless recompute is requested."""
        self._sync()
        self.stop_full()
        self._issues.clear()
        config = self.document.analysis_config
        completed = {
            (entry.node_id, entry.position_hash, entry.result.perspective)
            for entry in self._evaluations.values()
            if self._can_reuse(entry, config)
        } if not recompute else set()
        mainline = self.document.mainline
        self._remaining.extend(
            node for node in mainline
            if (node.node_id, node.position.position_hash, node.position.side_to_move) not in completed
        )
        self._total = len(mainline)
        self._finished = self._total - len(self._remaining)
        self.update()

    def _record(self, reply: SearchReply) -> bool:
        result = reply.result
        if (
            result is None or not _has_evaluation(result) or result.perspective is not reply.request.side_to_move
            or reply.status != result.status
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
        if self._current is not None:
            request = self._current
            reply = self._runtime.poll(request)
            if reply is not None:
                self._current = None
                if reply.request == request and request.matches(
                    **self._request_fields(SearchKind.ANALYSIS, self.document.selected_node)
                ):
                    if reply.status == "preempted":
                        self.start_current()
                    else:
                        if reply.result is not None and reply.result.perspective is not request.side_to_move:
                            reply = SearchReply(request, "failed", error="The result has the wrong score perspective.")
                        self._current_reply = reply
                        self._record(reply)

        if self._full is not None:
            request = self._full
            reply = self._runtime.poll(request)
            if reply is not None:
                self._full = None
                node = self._remaining[0]
                if reply.request == request and request.matches(**self._request_fields(SearchKind.FULL_ANALYSIS, node)):
                    if reply.status != "preempted":
                        self._remaining.popleft()
                        self._finished += 1
                        if not self._record(reply):
                            self._issues[node.node_id] = reply

        if self._full is None and self._remaining and self._current is None:
            node = self._remaining[0]
            request = SearchRequest(**self._request_fields(SearchKind.FULL_ANALYSIS, node))
            if self._runtime.submit(request):
                self._full = request
            else:
                self.stop_full()
