"""One supervised search slot shared by games and analysis."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import IntEnum
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Condition, Event, Thread
from time import monotonic
from uuid import uuid4

from reversi_ex.domain import Cell, Color, Coordinate, MatchResult, Position, TurnResolution, Victory, apply_move, resolve_turn

from . import native
from .ex_core import CoreInstallation, core_installation, midgame_load_failed
from .profiles import (
    EX_ENGINE_VERSIONS, EX_EXPERIMENTAL_VERSION, EX_NATIVE_VERSION, DifficultyId, EngineId, EngineProfile,
    resolve_profile,
)
from .result import CandidateRange, EngineResult

RULES_ID = "reversi-ex-v1"
_STOP_GRACE = 0.15
_EX_STARTUP_TIMEOUT = 3.0
_EX_RETRY_DELAY = 15.0
_CORE_PROFILES = (EX_NATIVE_VERSION, EX_EXPERIMENTAL_VERSION)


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

    @property
    def candidate_range(self) -> CandidateRange:
        if (self.kind is SearchKind.GAME and self.profile.engine_id is EngineId.EX
                and self.profile.difficulty_id not in (DifficultyId.VERY_EASY, DifficultyId.EASY)):
            return CandidateRange.BEST_MOVE
        return CandidateRange.ALL_CANDIDATES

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
    unavailable_ex: CoreInstallation | None = None

    def has_checkpoint(self) -> bool:
        result = self.result
        return result is not None and (result.score is not None or (
            self.request.profile.engine_id is EngineId.EX and result.has_unresolved_proof(self.request.scoring_id)
        ))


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
    if request.profile.engine_id is EngineId.EX and request.profile.engine_version in EX_ENGINE_VERSIONS:
        # EX resolves the root with the same bitboard used by all descendants.
        # Keep that work in the worker's deadline along with geometry setup.
        return TurnResolution(position)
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
            candidate_range=request.candidate_range, legal_count=0, pv_complete=True,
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
    on_checkpoint: Callable[[float, SearchReply], None] | None,
    native_preferred: Coordinate | None,
) -> SearchReply:
    if request.profile.engine_id is EngineId.EX:
        def publish(completed_at: float, result: EngineResult) -> None:
            assert on_checkpoint is not None
            on_checkpoint(completed_at, _result_reply(request, resolution, result))

        publish_checkpoint = publish if on_checkpoint is not None else None
        if request.kind == SearchKind.GAME or request.profile.engine_version == EX_NATIVE_VERSION:
            from .search import search_ex

            result = search_ex(
                resolution.position, request.profile, cancelled=cancelled, on_checkpoint=publish_checkpoint,
                candidate_range=request.candidate_range, scoring_id=request.scoring_id, deadline=deadline,
                retain_completed_on_cancel=request.kind != SearchKind.GAME, native_preferred=native_preferred,
            )
        else:
            from .worker import search_ex_checkpoint

            result = search_ex_checkpoint(
                resolution.position, request.profile, cancelled=cancelled, scoring_id=request.scoring_id,
                on_checkpoint=publish_checkpoint, deadline=deadline,
            )
    else:
        result = native.search_native(
            resolution.position, request.profile, cancelled=cancelled, bridge=bridge, deadline=deadline,
            scoring_id=request.scoring_id, checkpoint_cutoff=checkpoint_cutoff,
        )
    return _result_reply(request, resolution, result)


def _result_reply(request: SearchRequest, resolution: TurnResolution, result: EngineResult) -> SearchReply:
    if result.perspective is not resolution.position.side_to_move:
        return SearchReply(request, "failed", error="The engine returned the wrong score perspective.")
    if request.profile.engine_id is EngineId.EX and result.candidate_range is not request.candidate_range:
        return SearchReply(request, "failed", error="EX returned the wrong candidate range.")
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
    terminal = None
    if request.profile.engine_id is EngineId.EX and result.source == "rules":
        terminal = resolve_turn(request.position).result
    return SearchReply(request, result.status, result, terminal=terminal)


def _guarded_search(
    request: SearchRequest, resolution: TurnResolution, cancelled: Callable[[], bool],
    bridge: native.NativeBridge | None = None, deadline: float | None = None,
    checkpoint_cutoff: Callable[[], float | None] = lambda: None,
    on_checkpoint: Callable[[float, SearchReply], None] | None = None,
    native_preferred: Coordinate | None = None,
) -> SearchReply:
    try:
        return _execute(request, resolution, cancelled, bridge, deadline, checkpoint_cutoff, on_checkpoint,
                        native_preferred)
    except Exception as exc:
        return SearchReply(request, "failed", error=f"{type(exc).__name__}: {exc}")


class _NativeOrder:
    """Bounded move hints scoped to one owner, profile, rule set and candidate purpose."""

    def __init__(self) -> None:
        self.hints: OrderedDict[tuple, dict[str, Coordinate]] = OrderedDict()

    @staticmethod
    def _scope(request: SearchRequest) -> tuple:
        return (request.kind, request.document_id, request.profile, request.settings_revision,
                request.rules_id, request.scoring_id)

    def preferred(self, request: SearchRequest) -> Coordinate | None:
        scope = self._scope(request)
        if scope not in self.hints:
            return None
        self.hints.move_to_end(scope)
        return self.hints[scope].get(request.position_hash)

    def update(self, reply: SearchReply) -> None:
        request, result = reply.request, reply.result
        if (result is None or result.backend not in ("ex-native-generic-v2", "ex-native-avx2-v2")
                or not result.candidates or result.legal_count is None or result.legal_count > 32
                or len(request.position.stones) > 512):
            return
        position = request.position
        hints = {}
        try:
            for index, move in enumerate(result.candidates[0].pv[:3]):
                current = resolve_turn(position)
                if current.result is not None:
                    break
                hints[position.position_hash] = move
                if current.passed is not None:
                    hints[current.position.position_hash] = move
                if index < 2:
                    position = apply_move(current.position, move)[0]
        except ValueError:
            return
        scope = self._scope(request)
        self.hints[scope] = hints
        self.hints.move_to_end(scope)
        if len(self.hints) > 16:
            self.hints.popitem(last=False)


_NATIVE_ORDER = _NativeOrder()


def _ex_worker(request, resolution, deadline, stopped, connection) -> None:
    native = request.profile.engine_version == EX_NATIVE_VERSION
    installation = core_installation() if native and request.kind != SearchKind.GAME else None

    def publish(completed_at: float | None, reply: SearchReply) -> None:
        if (installation is not None and reply.result is not None
                and reply.result.backend == "ex-python-fallback" and midgame_load_failed()):
            reply = replace(reply, unavailable_ex=installation)
        connection.send((completed_at, reply))

    preferred = _NATIVE_ORDER.preferred(request) if native else None
    reply = _guarded_search(
        request, resolution, stopped.is_set, deadline=deadline, on_checkpoint=publish, native_preferred=preferred,
    )
    publish(None, reply)
    if native and not stopped.is_set():
        _NATIVE_ORDER.update(reply)


def _ex_worker_loop(connection: Connection, ready, stopped, run_request, python_only: bool,
                    preload_core: bool, startup) -> None:
    """Serve one job at a time with bounded geometry and native move-order hints."""
    startup[0] = monotonic()
    from . import search  # Load before reporting readiness.
    startup[1] = monotonic()
    if python_only:
        from .ex_core import disable_core_for_worker

        disable_core_for_worker()
    elif preload_core:
        from .ex_core import available_core

        available_core()

    with connection:
        startup[2] = monotonic()
        ready.set()
        while True:
            try:
                request, resolution, deadline = connection.recv()
                run_request(request, resolution, deadline, stopped, connection)
            except (EOFError, OSError):
                return


class _ExProcess:
    def __init__(self, python_only: bool, preload_core: bool) -> None:
        self.launched_at = monotonic()
        self.installation = core_installation()
        context = get_context("spawn")
        self.startup = context.RawArray("d", 3)
        self.connection, child = context.Pipe()
        self.ready = context.Event()
        self.stopped = context.Event()
        self.messages: SimpleQueue[tuple[float | None, SearchReply] | None] = SimpleQueue()
        self._reader = Thread(target=self._read, name="reversi-ex-replies", daemon=True)
        self.process = context.Process(
            target=_ex_worker_loop, args=(child, self.ready, self.stopped, _ex_worker, python_only,
                                          preload_core, self.startup),
        )
        try:
            with child:
                self.process.start()
            self._reader.start()
        except BaseException:
            self.close()
            raise

    def _read(self) -> None:
        try:
            while True:
                self.messages.put(self.connection.recv())
        except (EOFError, OSError):
            self.messages.put(None)

    def close(self) -> None:
        self.connection.close()
        if self.process.pid is not None:
            self.process.join(0.02)
            if self.process.is_alive():
                self.process.kill()
                self.process.join()
        self.process.close()
        if self._reader.ident is not None:
            self._reader.join(0.05)


@dataclass(slots=True)
class _Job:
    request: SearchRequest
    stopped: Event = field(default_factory=Event)
    discard: bool = False
    checkpoint_cutoff: float | None = None
    needs_native_ready: bool = False
    submitted_at: float = field(default_factory=monotonic)
    phase: str = "queued"


class SearchRuntime:
    """The Pygame thread only enqueues, polls, cancels and signals shutdown."""

    def __init__(self, *, bridge_path: Path | None = None) -> None:
        self._bridge_path = bridge_path
        self._native = native.NativeBridge(bridge_path)
        self._ex_process: _ExProcess | None = None
        self._ex_python_only = False
        self._ex_crashes = 0
        self._ex_retry_at = 0.0
        self._crashed_installation: CoreInstallation | None = None
        self._reconnect_ex = Event()
        self._ex_warm_profile: EngineProfile | None = None
        self._return_cost: dict[tuple[bool, CandidateRange], float] = {}
        self.ex_startup_ms: tuple[float, float, float, float] | None = None
        self._failed_ex_installation: CoreInstallation | None = None
        self._ex_identity: tuple[CoreInstallation, str, str, str] | None = None
        self._condition = Condition()
        self._pending: dict[str, _Job] = {}
        self._replies: dict[str, SearchReply] = {}
        self._active: _Job | None = None
        self._preparations: dict[tuple[SearchKind, str], SearchRequest] = {}
        self._warm_failures: dict[EngineProfile, str] = {}
        self._warming: _Job | None = None
        self._prepared_only = False
        self._releasing_native = False
        self._closed = False
        self._supervisor = Thread(target=self._run, name="reversi-ex-search")
        self._supervisor.start()

    def native_profile_status(
        self, position: Position, profile: EngineProfile, *, scoring_id: str | None = None,
    ) -> str | None:
        """Check this installation's native adapter without launching an engine."""
        if profile.engine_id is not EngineId.EGAROUCID or resolve_turn(position).result is not None:
            return None
        return native.native_capability(
            position, profile, scoring_id=scoring_id, bridge_path=self._bridge_path, probe_cpu=False,
        )

    def prepare_native(self, request: SearchRequest, *, retry: bool = False) -> str | None:
        """Reserve readiness for this request until it is submitted or cancelled."""
        position, profile = request.position, request.profile
        if profile.engine_id is not EngineId.EGAROUCID or resolve_turn(position).result is not None:
            return None
        reason = self.native_profile_status(position, profile, scoring_id=request.scoring_id)
        if reason is not None:
            with self._condition:
                if self._release_preparation(request):
                    self._reschedule()
            return reason
        with self._condition:
            if self._closed:
                return "cancelled"
            if retry:
                self._warm_failures.pop(profile, None)
            status = self._native_preparation_status(profile)
            owner = self._owner(request)
            if status in (None, "native_preparing"):
                if self._preparations.get(owner) != request or retry:
                    self._supersede(request)
                    self._preparations[owner] = request
                    self._reschedule()
            elif self._release_preparation(request):
                self._reschedule()
            return status

    def native_asset_id(self, profile: EngineProfile) -> str | None:
        """Return a verified asset ID only while the installed resources still match."""
        return self._native.asset_id(profile) if profile.engine_id is EngineId.EGAROUCID else None

    def matches_ex_search(self, result: EngineResult) -> bool:
        """Verify native estimates against a worker that actually loaded this installation."""
        identity = self._ex_identity
        return (not self._ex_python_only and identity is not None
                and identity == (core_installation(), result.backend, result.search_policy, result.search_revision))

    def egaroucid_search(self) -> tuple[str, str | None] | None:
        return self._native.verified_search

    def ex_fallback_only(self) -> bool:
        """Whether this runtime can safely reuse a Python v6 fallback estimate."""
        installation = core_installation()
        return (not installation or self._failed_ex_installation == installation
                or (self._ex_python_only and self._crashed_installation == installation
                    and (self._ex_crashes >= 2 or monotonic() < self._ex_retry_at)))

    def prewarm_ex(self, profile: EngineProfile) -> None:
        """Prepare once while a human owns the board; the supervisor owns the process."""
        with self._condition:
            if not self._closed and self._ex_process is None:
                self._ex_warm_profile = profile
                self._condition.notify()

    def ex_preparing(self, request: SearchRequest | None) -> bool:
        if request is None or request.profile.engine_id is not EngineId.EX:
            return False
        with self._condition:
            job = self._active
            if job is not None and job.request == request:
                return job.phase in ("preparing", "reconnecting")
            return request.job_id in self._pending and (
                self._ex_process is None or not self._ex_process.ready.is_set()
            )

    def reconnect_ex(self) -> None:
        """Allow one fresh native attempt after an explicit request from the user."""
        with self._condition:
            if not self._ex_python_only and self._failed_ex_installation is None:
                return
            self._ex_crashes = 0
            self._ex_retry_at = 0.
            self._reconnect_ex.set()

    @staticmethod
    def _owner(request: SearchRequest) -> tuple[SearchKind, str]:
        return request.kind, request.document_id

    def _supersede(self, request: SearchRequest) -> None:
        owner = self._owner(request)
        for job_id, job in tuple(self._pending.items()):
            if self._owner(job.request) == owner and job.request != request:
                del self._pending[job_id]
        for job_id, reply in tuple(self._replies.items()):
            if self._owner(reply.request) == owner and reply.request != request:
                del self._replies[job_id]
        if (self._active is not None and self._owner(self._active.request) == owner
                and self._active.request != request):
            self._active.discard = True
            self._active.stopped.set()

    def _can_recover_from_warm(self, profile: EngineProfile) -> bool:
        if profile not in self._warm_failures or self._warming is None or self._warming.stopped.is_set():
            return False
        warming_profile = self._warming.request.profile
        return (profile.engine_version == warming_profile.engine_version
                and (not profile.book_enabled or warming_profile.book_enabled))

    def _native_preparation_status(self, profile: EngineProfile) -> str | None:
        # Called under the condition. A bridge being warmed or reaped cannot prove readiness.
        if self._warming is None and not self._releasing_native and self._native.ready_for(profile):
            self._warm_failures.pop(profile, None)
            return None
        if self._can_recover_from_warm(profile):
            return "native_preparing"
        return self._warm_failures.get(profile, "native_preparing")

    def _working_preparations(self) -> tuple[SearchRequest, ...]:
        return tuple(
            request for request in self._preparations.values()
            if request.profile not in self._warm_failures
            or self._native_preparation_status(request.profile) in (None, "native_preparing")
        )

    @staticmethod
    def _requires_bridge(request: SearchRequest) -> bool:
        return (request.profile.engine_id is EngineId.EGAROUCID
                and capability_reason(request.position, request.profile, request.scoring_id) is None
                and resolve_turn(request.position).result is None)

    def _reschedule(self) -> None:
        requests = (*(job.request for job in self._pending.values()), *self._working_preparations())
        next_request = min(requests, key=lambda request: request.kind, default=None)
        if self._active is not None and next_request is not None and next_request.kind < self._active.request.kind:
            self._active.stopped.set()
        if self._warming is not None:
            warming_profile = self._warming.request.profile
            if (next_request is None or not self._requires_bridge(next_request)
                    or next_request.profile.engine_version != warming_profile.engine_version
                    or (warming_profile.book_enabled and not next_request.profile.book_enabled
                        and not self._can_recover_from_warm(next_request.profile))):
                self._warming.stopped.set()
        self._condition.notify()

    def _release_preparation(self, request: SearchRequest) -> bool:
        owner = self._owner(request)
        if self._preparations.get(owner) != request:
            return False
        del self._preparations[owner]
        return True

    def submit(self, request: SearchRequest) -> bool:
        with self._condition:
            if self._closed:
                return False
            if (request.job_id in self._pending or request.job_id in self._replies
                    or (self._active is not None and request.job_id == self._active.request.job_id)):
                return False
            self._supersede(request)
            preparation = self._preparations.pop(self._owner(request), None)
            self._pending[request.job_id] = _Job(request, needs_native_ready=preparation == request)
            self._reschedule()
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
            self._release_preparation(request)
            self.poll(request)
            self._reschedule()

    def stop_analysis(self, request: SearchRequest) -> None:
        """Stop an explicit study request and leave its completed checkpoint available to poll."""
        if request.kind == SearchKind.GAME:
            raise ValueError("Only an analysis request can retain a stopped checkpoint.")
        with self._condition:
            preparing = self._release_preparation(request)
            job = self._pending.get(request.job_id)
            if job is not None and job.request == request:
                del self._pending[request.job_id]
                preparing = True
            if preparing:
                self._replies[request.job_id] = SearchReply(request, "cancelled")
            if self._active is not None and self._active.request == request and not self._active.discard:
                if self._active.checkpoint_cutoff is None:
                    self._active.checkpoint_cutoff = monotonic()
                self._active.stopped.set()
            reply = self._replies.get(request.job_id)
            if reply is not None and reply.request == request and reply.status == "preempted":
                self._replies[request.job_id] = SearchReply(request, "cancelled")
            self._reschedule()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._replies.clear()
            self._preparations.clear()
            if self._warming is not None:
                self._warming.stopped.set()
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
            try:
                self._close_ex()
            finally:
                self._native.close()

    def _service(self) -> None:
        while True:
            warm_ex = None
            with self._condition:
                while not self._closed:
                    job = min(self._pending.values(), key=lambda entry: entry.request.kind, default=None)
                    preparation = min(self._working_preparations(), key=lambda request: request.kind, default=None)
                    if preparation is not None and (job is None or preparation.kind < job.request.kind):
                        job = None
                    next_request = job.request if job is not None else preparation
                    if self._prepared_only and not self._can_use_prepared_bridge(next_request):
                        self._releasing_native = True
                        break
                    if job is not None:
                        if job.needs_native_ready:
                            status = self._native_preparation_status(job.request.profile)
                            if status is not None:
                                if status == "native_preparing":
                                    self._warming = _Job(job.request)
                                    job = None
                                    break
                                del self._pending[job.request.job_id]
                                self._replies[job.request.job_id] = SearchReply(job.request, status)
                                continue
                        del self._pending[job.request.job_id]
                        self._active = job
                        break
                    if (preparation is not None
                            and self._native_preparation_status(preparation.profile) == "native_preparing"):
                        self._warming = _Job(preparation)
                        break
                    # A ready higher-priority request keeps the slot until its owner claims or cancels it.
                    if preparation is None and self._ex_warm_profile is not None:
                        warm_ex, self._ex_warm_profile = self._ex_warm_profile, None
                        break
                    self._condition.wait()
                if self._closed:
                    return
            if self._releasing_native:
                self._native.close()
                with self._condition:
                    self._releasing_native = self._prepared_only = False
                continue
            if warm_ex is not None:
                try:
                    if self._ensure_ex_ready(warm_ex, None) is not None:
                        self._close_ex()
                except (OSError, RuntimeError):
                    self._close_ex()
                continue
            if job is None:
                self._warm_native()
                continue
            started_at = monotonic()
            native_search = False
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
                    native_search = True
                    budget = job.request.profile.budget_ms
                    deadline = started_at + budget / 1000 if type(budget) is int else None
                    reply = _guarded_search(
                        job.request, prepared, job.stopped.is_set, self._native, deadline,
                        lambda: job.checkpoint_cutoff,
                    )
                    self._prepared_only = False
            except Exception as exc:
                reply = SearchReply(job.request, "failed", error=f"{type(exc).__name__}: {exc}")
            with self._condition:
                if not native_search or not job.stopped.is_set():
                    self._finish(job, reply)
                    continue
                self._releasing_native = True
            self._native.close()
            with self._condition:
                self._releasing_native = False
                self._finish(job, reply)

    def _finish(self, job: _Job, reply: SearchReply) -> None:
        if not self._closed and not job.discard:
            if job.checkpoint_cutoff is not None:
                if not reply.has_checkpoint():
                    reply = SearchReply(job.request, "cancelled")
            elif job.stopped.is_set():
                reply = SearchReply(job.request, "preempted")
            self._replies[job.request.job_id] = reply
        self._active = None

    def _can_use_prepared_bridge(self, request: SearchRequest | None) -> bool:
        if request is None or not self._requires_bridge(request):
            return False
        profile = request.profile
        return self._native.ready_for(profile) or (
            profile.book_enabled and self._native.ready_for(replace(profile, book_enabled=False, book_accuracy=None))
        )

    def _warm_native(self) -> None:
        preparation = self._warming
        assert preparation is not None
        profile = preparation.request.profile
        try:
            status = self._native.warm(profile, preparation.stopped.is_set)
        except Exception:
            self._native.close()
            status = "launch_failed"
        with self._condition:
            cancelled = preparation.stopped.is_set()
            self._warming = None
            self._releasing_native = cancelled
            if not cancelled:
                if status is not None:
                    self._warm_failures[profile] = status
                else:
                    for failed_profile in tuple(self._warm_failures):
                        self._native_preparation_status(failed_profile)
                self._prepared_only = status is None
        if cancelled:
            # A last-moment invalidation can arrive after the bridge reports ready.
            self._native.close()
            with self._condition:
                self._releasing_native = self._prepared_only = False

    def _close_ex(self) -> None:
        if self._ex_process is not None:
            process, self._ex_process = self._ex_process, None
            process.close()

    def _ensure_ex_ready(self, profile: EngineProfile, job: _Job | None) -> tuple[str, str] | None:
        worker = self._ex_process
        if worker is not None and worker.process.is_alive() and worker.ready.is_set():
            return None
        self._close_ex()
        if job is not None:
            job.phase = "reconnecting" if self._ex_crashes else "preparing"
        load_core = profile.engine_version in _CORE_PROFILES
        worker = self._ex_process = _ExProcess(self._ex_python_only, load_core)
        startup_by = worker.launched_at + _EX_STARTUP_TIMEOUT
        while not worker.ready.is_set():
            if self._closed or (job is not None and job.stopped.is_set()):
                return "cancelled", "EX preparation was cancelled."
            if job is None:
                with self._condition:
                    if (self._preparations
                            or any(p.request.profile.engine_id != EngineId.EX for p in self._pending.values())):
                        return "preempted", "Another engine owns the search slot."
            entered, imported, _ = worker.startup
            phase = "core initialization" if imported else "search import" if entered else "process bootstrap"
            remaining = startup_by - monotonic()
            alive = worker.process.is_alive()
            if not alive or remaining <= 0:
                if load_core and imported and not self._ex_python_only:
                    self._record_ex_crash()
                if not alive:
                    return "failed", f"EX worker exited during {phase} (code {worker.process.exitcode})."
                return "startup_timeout", f"EX worker exceeded its startup limit during {phase}."
            worker.ready.wait(min(.005, remaining))
        entered, imported, prepared = worker.startup
        if prepared > startup_by:
            if load_core and imported <= startup_by and not self._ex_python_only:
                self._record_ex_crash()
            return "startup_timeout", "EX worker exceeded its startup limit during preparation."
        self.ex_startup_ms = tuple(1000 * (end - start) for start, end in (
            (worker.launched_at, entered), (entered, imported), (imported, prepared), (prepared, monotonic()),
        ))
        return None

    def _record_ex_crash(self) -> None:
        self._ex_identity = None
        self._crashed_installation = core_installation()
        self._ex_crashes += 1
        self._ex_retry_at = monotonic() + _EX_RETRY_DELAY
        self._ex_python_only = True

    def _run_ex(self, job: _Job, resolution: TurnResolution) -> SearchReply:
        request = job.request
        checkpoint: tuple[float, EngineResult] | None = None

        def interrupted_reply(status: str = "timeout") -> SearchReply:
            cutoff = job.checkpoint_cutoff
            if cutoff is None and job.stopped.is_set():
                return SearchReply(job.request, "cancelled")
            if checkpoint is not None and (cutoff is None or checkpoint[0] <= cutoff):
                if cutoff is not None:
                    status = "partial"
                result = checkpoint[1]
                reason = result.termination_reason
                if result.has_unresolved_proof(request.scoring_id):
                    reason = "cancelled" if cutoff is not None else ("worker_exit" if status == "partial" else status)
                return SearchReply(job.request, status, replace(result, status=status, termination_reason=reason))
            return SearchReply(job.request, "timeout" if cutoff is None else "cancelled")

        reusable = False
        try:
            if request.profile.engine_version in _CORE_PROFILES:
                installation = core_installation()
                repaired = self._ex_python_only and self._crashed_installation != installation
                retry = self._ex_python_only and self._ex_crashes < 2 and monotonic() >= self._ex_retry_at
                manual = self._reconnect_ex.is_set()
                changed = self._ex_process is not None and self._ex_process.installation != installation
                if repaired or retry or manual or changed:
                    self._close_ex()
                    self._ex_identity = None
                    if repaired or manual:
                        self._ex_crashes = 0
                    self._ex_python_only = False
                    self._reconnect_ex.clear()
                if manual or self._failed_ex_installation != installation:
                    self._failed_ex_installation = None
            preparation_error = self._ensure_ex_ready(request.profile, job)
            if preparation_error:
                status, detail = preparation_error
                return SearchReply(request, status, error=detail)
            worker = self._ex_process
            assert worker is not None
            if job.stopped.is_set():
                reusable = True
                return interrupted_reply()
            worker.stopped.clear()
            started_at = monotonic()
            budget = request.profile.budget_ms / 1000
            reply_by = max(job.submitted_at, worker.startup[2]) + budget
            wide = len(request.position.stones) > 512
            cost_key = wide, request.candidate_range
            typical_return = .006 + (.006 if wide else 0) + (.003 if request.kind != SearchKind.GAME else 0)
            reserve = min(budget * .065, .060, max(typical_return, self._return_cost.get(cost_key, 0)))
            deadline = reply_by - reserve
            if deadline <= started_at:
                reusable = True
                return SearchReply(request, "timeout", error="The queued EX request reached its response deadline.")
            job.phase = "searching"
            worker.connection.send((request, resolution, deadline))
            # The search already has its hard deadline. Give a late IPC frame time
            # to finish before killing a healthy process and forcing another cold start.
            reap_by = reply_by + _STOP_GRACE
            cancel_by = None
            while True:
                now = monotonic()
                if cancel_by is None and job.stopped.is_set():
                    worker.stopped.set()
                    cancel_by = now + _STOP_GRACE
                    reap_by = min(reap_by, cancel_by)
                if now >= reap_by:
                    return interrupted_reply()
                try:
                    message = worker.messages.get(timeout=min(0.005, reap_by - now))
                except Empty:
                    continue
                if message is None:
                    raise EOFError
                completed_at, reply = message
                received_at = monotonic()
                if received_at >= reap_by:
                    return interrupted_reply()
                if reply.request != request:
                    return SearchReply(request, "failed", error="EX worker returned the wrong request.")
                if reply.unavailable_ex is not None:
                    self._failed_ex_installation = reply.unavailable_ex
                    self._ex_identity = None
                result = reply.result
                if (request.profile.engine_version == EX_NATIVE_VERSION and result is not None
                        and result.backend in ("ex-native-generic-v2", "ex-native-avx2-v2")
                        and result.search_revision is not None and result.search_policy is not None):
                    self._ex_identity = (worker.installation, result.backend, result.search_policy, result.search_revision)
                cutoff = job.checkpoint_cutoff
                if completed_at is None:
                    reusable = True
                    if result is not None and result.backend and result.backend.startswith("ex-native-"):
                        self._ex_crashes = 0
                    if reply.status == "timeout" or received_at >= reply_by:
                        cost = max(0., received_at - deadline) + .003
                        self._return_cost[cost_key] = min(.060, max(cost, .9 * reserve))
                    return interrupted_reply() if cutoff is not None else reply
                if (reply.result is not None and reply.has_checkpoint()
                        and started_at <= completed_at <= min(deadline, received_at)
                        and (cutoff is None or completed_at <= cutoff)
                        and (checkpoint is None or completed_at > checkpoint[0])):
                    checkpoint = completed_at, reply.result
        except (EOFError, OSError):
            if job.stopped.is_set():
                return interrupted_reply()
            native_failed = (not self._ex_python_only
                             and request.profile.engine_version in _CORE_PROFILES)
            if native_failed:
                self._record_ex_crash()
            if (request.kind is SearchKind.GAME or native_failed) and checkpoint is not None:
                return interrupted_reply("partial")
            error = ("EX native worker exited without a reply. The next search will use Python."
                     if native_failed else "EX worker exited without a reply.")
            return SearchReply(request, "failed", error=error)
        finally:
            if not reusable:
                self._close_ex()
