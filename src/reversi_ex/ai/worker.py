"""One-shot spawn workers for the startup probes."""

import json
import os
import sys
from contextlib import chdir
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal, TypedDict

type ProbeKind = Literal["spawn", "miniracer", "generation"]

PROBE_KINDS: tuple[ProbeKind, ...] = ("spawn", "miniracer", "generation")


class ProbeReply(TypedDict):
    worker_pid: int
    result: dict[str, object] | None
    error: str | None


def _initialize_windows_v8() -> None:
    if sys.platform != "win32":
        return

    import py_mini_racer

    bundle_root = getattr(sys, "_MEIPASS", None)
    asset_root = Path(bundle_root) if bundle_root else Path(py_mini_racer.__file__).parent.parent
    if str(asset_root).isascii():
        return

    # MiniRacer 0.14.1 passes the ICU filename to V8 as a narrow string.
    # Initialize with a relative path in this dedicated child, then restore
    # the bundle root and working directory before loading the generator.
    with chdir(asset_root):
        sys._MEIPASS = "."
        try:
            py_mini_racer.init_mini_racer(ignore_duplicate_init=True)
        finally:
            if bundle_root is None:
                del sys._MEIPASS
            else:
                sys._MEIPASS = bundle_root


def _probe(kind: ProbeKind) -> dict[str, object]:
    match kind:
        case "spawn":
            return {"value": sum(number**2 for number in range(1, 101))}
        case "miniracer":
            from py_mini_racer import MiniRacer

            _initialize_windows_v8()
            with MiniRacer() as runtime:
                return {"value": runtime.eval("6 * 7", timeout_sec=2)}
        case "generation":
            try:
                from reversi_ex.generation.probe import run_probe
            except ModuleNotFoundError as exc:
                if exc.name in ("reversi_ex.generation", "reversi_ex.generation.probe"):
                    raise RuntimeError("Generation probe is unavailable in this build") from exc
                raise

            _initialize_windows_v8()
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
