"""Run one cancellable dungeon-generation request outside the UI process."""

from dataclasses import dataclass, field
from threading import Condition, Thread
from uuid import uuid4

from reversi_ex.domain import Position, Victory
from reversi_ex.generation import DungeonFailureReason, DungeonGenerationError, DungeonProvenance, DungeonWorker

from .game import DungeonSource


@dataclass(frozen=True, slots=True)
class DungeonRequest:
    width: int
    height: int
    seed: int
    victory: Victory
    request_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True, slots=True)
class DungeonReply:
    request: DungeonRequest
    position: Position | None = None
    source: DungeonSource | None = None
    error: str | None = None
    provenance: DungeonProvenance | None = None


class DungeonRuntime:
    """Only the current request can publish a result. A supervisor reaps the child."""

    def __init__(self, *, timeout: float = 15) -> None:
        self._timeout = timeout
        self._condition = Condition()
        self._request: DungeonRequest | None = None
        self._reply: DungeonReply | None = None
        self._closed = False
        self._supervisor = Thread(target=self._run, name="reversi-ex-dungeon")
        self._supervisor.start()

    def submit(self, request: DungeonRequest) -> None:
        with self._condition:
            if self._closed:
                raise RuntimeError("Dungeon generation is closed.")
            self._request = request
            self._reply = None
            self._condition.notify()

    def poll(self, request: DungeonRequest) -> DungeonReply | None:
        with self._condition:
            if self._request == request and self._reply is not None:
                reply = self._reply
                self._request = self._reply = None
                return reply
        return None

    def cancel(self) -> None:
        with self._condition:
            self._request = self._reply = None
            self._condition.notify()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._request = self._reply = None
            self._condition.notify()

    def wait_closed(self) -> None:
        self._supervisor.join()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._closed or (self._request is not None and self._reply is None)
                )
                if self._closed:
                    return
                request = self._request
            reply = self._run_child(request)
            with self._condition:
                if self._request == request:
                    self._reply = reply

    def _run_child(self, request: DungeonRequest) -> DungeonReply:
        try:
            with DungeonWorker(
                request.width, request.height, seed=request.seed, victory=request.victory, timeout=self._timeout,
            ) as worker:
                while True:
                    with self._condition:
                        if self._request != request:
                            return DungeonReply(request, error="Generation cancelled.")
                    if (result := worker.poll()) is not None:
                        source = DungeonSource(result.seed, result.generator_id, result.generator_version)
                        return DungeonReply(request, result.position, source, provenance=result.provenance)
                    with self._condition:
                        self._condition.wait_for(lambda: self._request != request, timeout=0.04)
        except DungeonGenerationError as error:
            return DungeonReply(request, error=str(error), provenance=error.provenance)
        except (OSError, RuntimeError, ValueError) as error:
            reason = (DungeonFailureReason.INVALID_REQUEST if isinstance(error, ValueError)
                      else DungeonFailureReason.WORKER_START_FAILED)
            return DungeonReply(request, error=str(error), provenance=DungeonProvenance(
                request.seed, failure_reason=reason,
            ))
