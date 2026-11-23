"""One supervised search slot shared by games and analysis."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import IntEnum
from multiprocessing import get_context
from pathlib import Path
from threading import Condition, Event, Thread
from time import monotonic
from uuid import uuid4

from reversi_ex.domain import Cell, Color, MatchResult, Position, TurnResolution, Victory, resolve_turn

from .profiles import EX_ENGINE_VERSIONS, EngineId, EngineProfile, resolve_profile
from .result import EngineResult

RULES_ID = "reversi-ex-v1"
_STOP_GRACE = 0.15
_EX_STARTUP_TIMEOUT = 3.0
# Native asset initialization has its own watchdog in the bridge client.
_NATIVE_STARTUP_TIMEOUT = 10.0


class SearchKind(IntEnum):
    GAME = 0
    ANALYSIS = 1
    FULL_ANALYSIS = 2


@dataclass(frozen=True, slots=True)
class SearchRequest:
    kind: SearchKind
    document_id: str
    node_id: int | str
    position_revision: int
    position: Position
    profile: EngineProfile
    settings_revision: int
    color: Color
    seed: int = 0
    scoring_id: str | None = None
    rules_id: str = RULES_ID
    job_id: str = field(default_factory=lambda: uuid4().hex)

    @property
    def position_hash(self) -> str:
        return self.position.position_hash

    @property
    def side_to_move(self) -> Color:
        return self.position.side_to_move

    def matches(
        self, *, kind: SearchKind, document_id: str, node_id: int | str,
        position_revision: int, position: Position, profile: EngineProfile,
        settings_revision: int, color: Color, seed: int = 0, scoring_id: str | None = None,
    ) -> bool:
        """Check the active request against the owning document's current state."""
        return self == SearchRequest(
            kind, document_id, node_id, position_revision, position, profile,
            settings_revision, color, seed, scoring_id, RULES_ID, self.job_id,
        )


@dataclass(frozen=True, slots=True)
class SearchReply:
    request: SearchRequest
    status: str
    result: EngineResult | None = None
    error: str | None = None
    terminal: MatchResult | None = None


def capability_reason(position: Position, profile: EngineProfile, scoring_id: str | None = None) -> str | None:
    """Return the reason Egaroucid cannot search a nonterminal position."""
    if profile.engine_id is EngineId.EX:
        return None
    if position.topology.width != 8 or position.topology.height != 8:
        return "Egaroucid requires an 8×8 board."
    if any(position.topology.wall_mask):
        return "Egaroucid requires a board without walls."
    if position.victory is not Victory.MOST:
        return "Egaroucid requires the most-discs victory rule."
    if sum(stone != Cell.EMPTY for stone in position.stones) < 4:
        return "Egaroucid requires at least four discs for a nonterminal search."
    if scoring_id not in (None, "egaroucid_discs"):
        return "Egaroucid does not support the requested scoring policy."
    return None


def _prepare(request: SearchRequest) -> TurnResolution | SearchReply:
    position = request.position
    resolution = resolve_turn(position)
    if resolution.result is not None:
        counts = resolution.result.counts
        score = counts.black - counts.white
        if position.side_to_move is Cell.WHITE:
            score = -score
        result = EngineResult(
            (), "terminal_disc_difference", position.side_to_move, "actual_discs", "rules",
            "complete", 0, score=score, bound="exact", completeness="exact",
        )
        return SearchReply(request, "complete", result, terminal=resolution.result)
    reason = capability_reason(resolution.position, request.profile, request.scoring_id)
    if reason is not None:
        return SearchReply(request, "unsupported", error=reason)
    profile = request.profile
    supported_versions = (
        EX_ENGINE_VERSIONS if profile.engine_id is EngineId.EX
        else (resolve_profile(profile.engine_id, profile.difficulty_id).engine_version,)
    )
    if profile.engine_version not in supported_versions:
        return SearchReply(request, "engine_version_mismatch", error="The saved engine version is unavailable.")
    return resolution


def _execute(
    request: SearchRequest, resolution: TurnResolution, cancelled: Callable[[], bool],
    bridge_path: Path | None,
) -> SearchReply:
    if request.profile.engine_id is EngineId.EX:
        from .search import search_ex

        result = search_ex(resolution.position, request.profile, cancelled=cancelled)
    else:
        from .native import search_native

        result = search_native(
            resolution.position, request.profile, cancelled=cancelled, bridge_path=bridge_path,
            scoring_id=request.scoring_id,
        )
    if result.perspective is not resolution.position.side_to_move:
        return SearchReply(request, "failed", error="The engine returned the wrong score perspective.")
    if (request.scoring_id is not None and result.candidates
            and result.scoring_id != request.scoring_id):
        return SearchReply(request, "incomplete", error="No result was computed with the requested scoring policy.")
    if resolution.passed is not None:
        result = replace(
            result,
            candidates=tuple(replace(candidate, score=-candidate.score) for candidate in result.candidates),
            perspective=request.side_to_move,
            passed=resolution.passed,
            score=None if result.score is None else -result.score,
            bound={"upper": "lower", "lower": "upper"}.get(result.bound, result.bound),
        )
    return SearchReply(request, result.status, result)


def _guarded_search(
    request: SearchRequest, resolution: TurnResolution, cancelled: Callable[[], bool],
    bridge_path: Path | None,
) -> SearchReply:
    try:
        return _execute(request, resolution, cancelled, bridge_path)
    except Exception as exc:
        return SearchReply(request, "failed", error=f"{type(exc).__name__}: {exc}")


def _ex_worker(request, resolution, ready, stopped, connection) -> None:
    with connection:
        ready.set()
        connection.send(_guarded_search(request, resolution, stopped.is_set, None))


@dataclass(slots=True)
class _Job:
    request: SearchRequest
    stopped: Event = field(default_factory=Event)
    discard: bool = False


class SearchRuntime:
    """The Pygame thread only enqueues, polls, cancels and signals shutdown."""

    def __init__(self, *, bridge_path: Path | None = None) -> None:
        self._bridge_path = bridge_path
        self._condition = Condition()
        self._pending: dict[str, _Job] = {}
        self._replies: dict[str, SearchReply] = {}
        self._active: _Job | None = None
        self._closed = False
        self._supervisor = Thread(target=self._run, name="reversi-ex-search")
        self._supervisor.start()

    def native_profile_status(self, position: Position, profile: EngineProfile) -> str | None:
        """Check this installation's native adapter without launching an engine."""
        if profile.engine_id is not EngineId.EGAROUCID or resolve_turn(position).result is not None:
            return None
        from .native import native_capability

        return native_capability(position, profile, bridge_path=self._bridge_path)

    @staticmethod
    def _owner(request: SearchRequest) -> tuple[SearchKind, str]:
        return request.kind, request.document_id

    def submit(self, request: SearchRequest) -> bool:
        with self._condition:
            if self._closed:
                return False
            if (request.job_id in self._pending or request.job_id in self._replies
                    or (self._active is not None and request.job_id == self._active.request.job_id)):
                return False
            owner = self._owner(request)
            for job_id, job in tuple(self._pending.items()):
                if self._owner(job.request) == owner:
                    del self._pending[job_id]
            for job_id, reply in tuple(self._replies.items()):
                if self._owner(reply.request) == owner:
                    del self._replies[job_id]
            if self._active is not None:
                same_owner = self._owner(self._active.request) == owner
                if same_owner:
                    self._active.discard = True
                if same_owner or request.kind < self._active.request.kind:
                    self._active.stopped.set()
            self._pending[request.job_id] = _Job(request)
            self._condition.notify()
            return True

    def poll(self, request: SearchRequest) -> SearchReply | None:
        with self._condition:
            reply = self._replies.get(request.job_id)
            if reply is not None and reply.request == request:
                return self._replies.pop(request.job_id)
            return None

    def cancel(self, request: SearchRequest) -> None:
        with self._condition:
            job = self._pending.get(request.job_id)
            if job is not None and job.request == request:
                del self._pending[request.job_id]
            if self._active is not None and self._active.request == request:
                self._active.discard = True
                self._active.stopped.set()
            self.poll(request)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._replies.clear()
            if self._active is not None:
                self._active.stopped.set()
            self._condition.notify()

    def wait_closed(self, timeout: float | None = None) -> bool:
        """Join the supervisor from teardown or a test, outside the frame loop."""
        self._supervisor.join(timeout)
        return not self._supervisor.is_alive()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                job = min(self._pending.values(), key=lambda entry: entry.request.kind)
                del self._pending[job.request.job_id]
                self._active = job
            # Keep the slot through EX process reaping or native client's subprocess cleanup.
            try:
                prepared = _prepare(job.request)
                if job.stopped.is_set():
                    reply = SearchReply(job.request, "cancelled")
                elif isinstance(prepared, SearchReply):
                    reply = prepared
                elif job.request.profile.engine_id is EngineId.EX:
                    reply = self._run_ex(job, prepared)
                else:
                    deadline = monotonic() + _NATIVE_STARTUP_TIMEOUT + job.request.profile.budget_ms / 1000 + _STOP_GRACE
                    reply = _guarded_search(
                        job.request, prepared, lambda: job.stopped.is_set() or monotonic() >= deadline, self._bridge_path,
                    )
                    if reply.status == "cancelled" and monotonic() >= deadline:
                        reply = SearchReply(job.request, "timeout")
            except Exception as exc:
                reply = SearchReply(job.request, "failed", error=f"{type(exc).__name__}: {exc}")
            with self._condition:
                if not self._closed and not job.discard:
                    if job.stopped.is_set():
                        reply = SearchReply(job.request, "preempted")
                    self._replies[job.request.job_id] = reply
                self._active = None

    @staticmethod
    def _run_ex(job: _Job, resolution: TurnResolution) -> SearchReply:
        context = get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        ready = context.Event()
        stopped = context.Event()
        process = context.Process(target=_ex_worker, args=(job.request, resolution, ready, stopped, child))
        with parent, child:
            try:
                startup_by = monotonic() + _EX_STARTUP_TIMEOUT
                process.start()
                child.close()
                reap_by = None
                cancel_by = None
                while True:
                    now = monotonic()
                    if cancel_by is None and job.stopped.is_set():
                        stopped.set()
                        cancel_by = now + _STOP_GRACE
                    if cancel_by is not None and now >= cancel_by:
                        return SearchReply(job.request, "cancelled")
                    if reap_by is None:
                        if ready.is_set():
                            # The engine owns its soft deadline and returns a completed iteration.
                            reap_by = now + job.request.profile.budget_ms / 1000 + _STOP_GRACE
                        elif now >= startup_by:
                            return SearchReply(job.request, "startup_timeout")
                    if reap_by is not None and now >= reap_by:
                        return SearchReply(job.request, "timeout")
                    if parent.poll(0.005):
                        try:
                            return parent.recv()
                        except EOFError:
                            return SearchReply(job.request, "failed", error="EX worker exited without a reply.")
            finally:
                if process.pid is not None:
                    process.join(0.02)
                    if process.is_alive():
                        process.kill()
                        process.join()
                process.close()
