"""Background startup probes and checkpoint-producing EX searches."""

import json
import os
from collections.abc import Callable
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING, Literal, TypedDict

if TYPE_CHECKING:
    from ..domain.board import Position
    from .profiles import EngineProfile
    from .result import EngineResult


def search_ex_checkpoint(
    position: "Position", profile: "EngineProfile", *, cancelled: Callable[[], bool],
    scoring_id: str | None = None,
    on_checkpoint: Callable[[float, "EngineResult"], None] | None = None,
    deadline: float | None = None,
) -> "EngineResult":
    """Return the final EX reply and optionally publish each completed depth."""
    from .search import search_ex

    return search_ex(
        position, profile, cancelled=cancelled, retain_completed_on_cancel=True,
        scoring_id=scoring_id, on_checkpoint=on_checkpoint, deadline=deadline,
    )

type ProbeKind = Literal["spawn", "miniracer", "generation"]

PROBE_KINDS: tuple[ProbeKind, ...] = ("spawn", "miniracer", "generation")


class ProbeReply(TypedDict):
    worker_pid: int
    result: dict[str, object] | None
    error: str | None


def _probe(kind: ProbeKind) -> dict[str, object]:
    match kind:
        case "spawn":
            return {"value": sum(number**2 for number in range(1, 101))}
        case "miniracer":
            from py_mini_racer import MiniRacer
            from reversi_ex.generation._runtime import initialize_windows_v8

            initialize_windows_v8()
            with MiniRacer() as runtime:
                return {"value": runtime.eval("6 * 7", timeout_sec=2)}
        case "generation":
            try:
                from reversi_ex.generation.probe import run_probe
            except ModuleNotFoundError as exc:
                if exc.name in ("reversi_ex.generation", "reversi_ex.generation.probe"):
                    raise RuntimeError("Generation probe is unavailable in this build") from exc
                raise

            result = run_probe()
            if not isinstance(result, dict):
                raise TypeError("Generation probe must return a dict")
            return result


def _run_probe(kind: ProbeKind, reply_path: Path) -> None:
    try:
        reply = ProbeReply(worker_pid=os.getpid(), result=_probe(kind), error=None)
    except Exception as exc:
        reply = ProbeReply(worker_pid=os.getpid(), result=None, error=f"{type(exc).__name__}: {exc}")
    reply_path.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")


class ProbeWorker:
    def __init__(self, kind: ProbeKind, *, timeout: float = 10.0) -> None:
        context = get_context("spawn")
        # Pass a private result path without stdio or pipe handles that the child
        # would have to take ownership of before it can be stopped on Windows.
        self._directory = TemporaryDirectory(prefix="reversi-ex-probe-")
        self._reply_path = Path(self._directory.name) / "reply.json"
        self._process = context.Process(target=_run_probe, args=(kind, self._reply_path))
        try:
            self._process.start()
        except BaseException:
            self._process.close()
            self._directory.cleanup()
            raise

        self.pid = self._process.pid
        self._deadline = monotonic() + timeout
        self._timed_out = False

    def poll(self) -> ProbeReply | None:
        exitcode = self._process.exitcode
        if exitcode is None:
            if not self._timed_out and monotonic() >= self._deadline:
                self._timed_out = True
                self._process.terminate()
            return None
        if self._timed_out:
            error = "Probe exceeded its deadline"
        elif exitcode != 0:
            error = f"Worker exited with code {exitcode}"
        else:
            # Exit status guarantees the child has finished writing the reply.
            try:
                return json.loads(self._reply_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                error = "Worker returned no readable reply"
        return ProbeReply(worker_pid=self.pid, result=None, error=error)

    def close(self) -> None:
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(timeout=1)
            if self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=1)

        self._process.close()
        self._directory.cleanup()
