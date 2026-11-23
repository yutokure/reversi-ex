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

from . import native
from .profiles import EX_ENGINE_VERSIONS, EngineId, EngineProfile, resolve_profile
from .result import EngineResult

RULES_ID = "reversi-ex-v1"
_STOP_GRACE = 0.15
_EX_STARTUP_TIMEOUT = 3.0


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
        if request.profile.engine_id is EngineId.EGAROUCID:
            result = native.native_terminal_result(position, resolution.result, request.profile, request.scoring_id)
            return SearchReply(request, result.status, result, terminal=resolution.result)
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
    bridge: native.NativeBridge | None, deadline: float | None,
    checkpoint_cutoff: Callable[[], float | None],
) -> SearchReply:
    if request.profile.engine_id is EngineId.EX:
        if request.kind == SearchKind.GAME:
            from .search import search_ex

            result = search_ex(resolution.position, request.profile, cancelled=cancelled)
        else:
            from .worker import search_ex_checkpoint

            result = search_ex_checkpoint(resolution.position, request.profile, cancelled=cancelled)
    else:
        result = native.search_native(
            resolution.position, request.profile, cancelled=cancelled, bridge=bridge, deadline=deadline,
            scoring_id=request.scoring_id, checkpoint_cutoff=checkpoint_cutoff,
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
    bridge: native.NativeBridge | None = None, deadline: float | None = None,
    checkpoint_cutoff: Callable[[], float | None] = lambda: None,
) -> SearchReply:
    try:
        return _execute(request, resolution, cancelled, bridge, deadline, checkpoint_cutoff)
    except Exception as exc:
        return SearchReply(request, "failed", error=f"{type(exc).__name__}: {exc}")


def _ex_worker(request, resolution, ready, stopped, connection) -> None:
    with connection:
        ready.set()
        connection.send(_guarded_search(request, resolution, stopped.is_set))


@dataclass(slots=True)
class _Job:
    request: SearchRequest
    stopped: Event = field(default_factory=Event)
    discard: bool = False
    checkpoint_cutoff: float | None = None


class SearchRuntime:
    """The Pygame thread only enqueues, polls, cancels and signals shutdown."""

    def __init__(self, *, bridge_path: Path | None = None) -> None:
        self._bridge_path = bridge_path
        self._native = native.NativeBridge(bridge_path)
        self._condition = Condition()
        self._pending: dict[str, _Job] = {}
        self._replies: dict[str, SearchReply] = {}
        self._active: _Job | None = None
        self._warm_pending: dict[bool, EngineProfile] = {}
        self._warm_failures: dict[bool, str] = {}
        self._warming: tuple[EngineProfile, Event] | None = None
        self._closed = False
        self._supervisor = Thread(target=self._run, name="reversi-ex-search")
        self._supervisor.start()

    def native_profile_status(self, position: Position, profile: EngineProfile) -> str | None:
        """Check this installation's native adapter without launching an engine."""
        if profile.engine_id is not EngineId.EGAROUCID or resolve_turn(position).result is not None:
            return None
        return native.native_capability(position, profile, bridge_path=self._bridge_path, probe_cpu=False)

    def prepare_native(
        self, position: Position, profile: EngineProfile, *, retry: bool = False,
    ) -> str | None:
        """Start native readiness asynchronously for an applicable selected profile."""
        if profile.engine_id is not EngineId.EGAROUCID or resolve_turn(position).result is not None:
            return None
        reason = self.native_profile_status(position, profile)
        if reason is not None:
            return reason
        if self._native.ready_for(profile):
            return None
        with self._condition:
            if self._closed:
                return "cancelled"
            book = profile.book_enabled
            if retry:
                self._warm_failures.pop(book, None)
            if book in self._warm_failures:
                return self._warm_failures[book]
            if self._warming is None or self._warming[0].book_enabled != book:
                self._warm_pending[book] = profile
                self._condition.notify()
        return "native_preparing"

    def native_asset_id(self, profile: EngineProfile) -> str | None:
        """Return a verified asset ID only while the installed resources still match."""
        return self._native.asset_id(profile) if profile.engine_id is EngineId.EGAROUCID else None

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
            if self._warming is not None and request.kind == SearchKind.GAME:
                self._warming[1].set()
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

    def stop_analysis(self, request: SearchRequest) -> None:
        """Stop an explicit study request and leave its completed checkpoint available to poll."""
        if request.kind == SearchKind.GAME:
            raise ValueError("Only an analysis request can retain a stopped checkpoint.")
        with self._condition:
            job = self._pending.get(request.job_id)
            if job is not None and job.request == request:
                del self._pending[request.job_id]
                self._replies[request.job_id] = SearchReply(request, "cancelled")
            if self._active is not None and self._active.request == request and not self._active.discard:
                if self._active.checkpoint_cutoff is None:
                    self._active.checkpoint_cutoff = monotonic()
                self._active.stopped.set()
            reply = self._replies.get(request.job_id)
            if reply is not None and reply.request == request and reply.status == "preempted":
                self._replies[request.job_id] = SearchReply(request, "cancelled")

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._replies.clear()
            self._warm_pending.clear()
            if self._warming is not None:
                self._warming[1].set()
            if self._active is not None:
                self._active.stopped.set()
            self._condition.notify()

    def wait_closed(self, timeout: float | None = None) -> bool:
        """Join the supervisor from teardown or a test, outside the frame loop."""
        self._supervisor.join(timeout)
        return not self._supervisor.is_alive()

    def _run(self) -> None:
        try:
            self._service()
        finally:
            self._native.close()

    def _service(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending or self._warm_pending)
                if self._closed:
                    return
                job = min(self._pending.values(), key=lambda entry: entry.request.kind, default=None)
                if job is None:
                    _, profile = self._warm_pending.popitem()
                    self._warming = profile, Event()
                else:
                    del self._pending[job.request.job_id]
                    self._active = job
            if job is None:
                self._warm_native()
                continue
            started_at = monotonic()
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
                    budget = job.request.profile.budget_ms
                    deadline = started_at + budget / 1000 if type(budget) is int else None
                    reply = _guarded_search(
                        job.request, prepared, job.stopped.is_set, self._native, deadline,
                        lambda: job.checkpoint_cutoff,
                    )
                    if job.checkpoint_cutoff is not None:
                        self._native.close()
            except Exception as exc:
                reply = SearchReply(job.request, "failed", error=f"{type(exc).__name__}: {exc}")
            with self._condition:
                if not self._closed and not job.discard:
                    if job.checkpoint_cutoff is not None:
                        if reply.result is None or reply.result.score is None:
                            reply = SearchReply(job.request, "cancelled")
                    elif job.stopped.is_set():
                        reply = SearchReply(job.request, "preempted")
                    self._replies[job.request.job_id] = reply
                self._active = None

    def _warm_native(self) -> None:
        assert self._warming is not None
        profile, cancelled = self._warming
        try:
            status = self._native.warm(profile, cancelled.is_set)
        except Exception:
            self._native.close()
            status = "launch_failed"
        with self._condition:
            if status is not None and not cancelled.is_set():
                self._warm_failures[profile.book_enabled] = status
            self._warming = None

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
