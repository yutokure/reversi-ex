"""Input and process limits shared by the bundled optional text checkers."""

import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time


TIME_LIMIT = 20
OUTPUT_LIMIT = 1024 * 1024
ERROR_LIMIT = 64 * 1024
JSON_DEPTH = 32
TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
DEPENDENCY_UNAVAILABLE = "SudachiPy または対応辞書を読み込めませんでした。"


class CheckLimit(ValueError):
    """The input or tool output exceeded a supported limit."""


class DependencyUnavailable(ImportError):
    """A known optional checker dependency is unavailable."""


class CheckerArguments(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, _message):
        self.print_usage(file=sys.stderr)
        self.exit(2, "引数の指定を確認してください。\n")


def validate_text(text):
    if TEXT_CONTROL.search(text):
        raise ValueError("入力に使用できない制御文字が含まれています。")
    return text


def read_bytes(stream, maximum):
    data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise CheckLimit("入力が上限を超えています。")
    return data


def read_text_file(path, maximum):
    """Read an explicitly selected regular file beneath the current directory."""
    if any(char in str(path) for char in "\r\n\t"):
        raise ValueError("ファイル名に制御文字が含まれています。")
    validate_text(str(path))
    root = Path.cwd()
    path = Path(path)
    if path.is_absolute():
        path = path.relative_to(root)
    if path.anchor or not path.parts or any(part.startswith(".") or ":" in part for part in path.parts):
        raise ValueError("作業フォルダ内の通常ファイルを指定してください。")

    with ExitStack() as stack:
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(".", flags)
            stack.callback(os.close, directory)
            for part in path.parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            expected = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(expected.st_mode):
                raise ValueError("通常ファイルを指定してください。")
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        else:
            absolute = root / path
            for part in (*reversed(absolute.parents), absolute):
                info = part.lstat()
                reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_point:
                    raise ValueError("リンクを含むファイルは検査できません。")
            expected = absolute.lstat()
            if not stat.S_ISREG(expected.st_mode):
                raise ValueError("通常ファイルを指定してください。")
            descriptor = os.open(absolute, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        stack.callback(os.close, descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(expected, info):
            raise ValueError("ファイルの状態が変わりました。")
        if info.st_size > maximum:
            raise CheckLimit("入力が上限を超えています。")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return validate_text(read_bytes(stream, maximum).decode("utf-8-sig"))


def _unique_object(entries):
    result = {}
    for key, value in entries:
        validate_text(key)
        if key in result:
            raise ValueError("JSON の項目名が重複しています。")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("JSON に使用できない値が含まれています。")


def load_json(text):
    try:
        result = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except RecursionError as error:
        raise CheckLimit("JSON の階層が深すぎます。") from error
    pending = [(result, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > JSON_DEPTH:
            raise CheckLimit("JSON の階層が深すぎます。")
        if isinstance(value, dict):
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)
        elif isinstance(value, str):
            validate_text(value)
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("JSON に使用できない値が含まれています。")
    return result


def tool_environment(temporary=None):
    environment = {key: value for key, value in os.environ.items() if key.upper() == "SYSTEMROOT"}
    if temporary is not None:
        environment.update(TMPDIR=temporary, TEMP=temporary, TMP=temporary)
    return environment


_WORKER = """
import os, runpy, sys
script, entry = sys.argv[1:3]
sys.path.insert(0, os.path.dirname(script))
sys.argv = [script, *sys.argv[3:]]
from tool_guard import DEPENDENCY_UNAVAILABLE, DependencyUnavailable
try:
    namespace = runpy.run_path(script, run_name='__tool_worker__')
    result = namespace[entry]()
except DependencyUnavailable:
    print(DEPENDENCY_UNAVAILABLE, file=sys.stderr)
    raise SystemExit(1) from None
except ImportError:
    print('機械検査に必要なモジュールを読み込めませんでした。', file=sys.stderr)
    raise SystemExit(1) from None
except Exception:
    print('機械検査を完了できませんでした。', file=sys.stderr)
    raise SystemExit(1) from None
raise SystemExit(result)
"""


def worker_command(script, entry, arguments, *, site=False):
    options = ["-I", "-B", "-X", "utf8"]
    if not site:
        options.append("-S")
    return [sys.executable, *options, "-c", _WORKER, str(Path(script).resolve()), entry, *arguments]


def _capture(stream, maximum, result, ready):
    try:
        result.append(read_bytes(stream, maximum))
    except (OSError, ValueError) as error:
        result.append(error)
        ready.set()


def _write_input(stream, data):
    try:
        with stream:
            stream.write(data)
    except OSError:
        pass


def capture_process(process, timeout, *, group=False, input_data=None, stdout_limit=OUTPUT_LIMIT):
    """Capture bounded stdout/stderr without waiting beyond the wall deadline."""
    end = time.monotonic() + timeout
    exceeded = threading.Event()
    buffers = ([], [])
    readers = [threading.Thread(target=_capture, args=(stream, limit, result, exceeded), daemon=True)
               for stream, limit, result in zip((process.stdout, process.stderr), (stdout_limit, ERROR_LIMIT), buffers)]
    for reader in readers:
        reader.start()
    writer = None
    if input_data is not None:
        writer = threading.Thread(target=_write_input, args=(process.stdin, input_data), daemon=True)
        writer.start()
    try:
        while process.poll() is None or any(reader.is_alive() for reader in readers):
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            if exceeded.wait(min(remaining, 0.01)):
                raise CheckLimit("検査結果が出力上限を超えています。")
        if exceeded.is_set():
            raise CheckLimit("検査結果が出力上限を超えています。")
    except BaseException:
        try:
            if group and os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        process.wait()
        raise
    finally:
        for reader in readers:
            reader.join(timeout=0.1)
        for stream, reader in zip((process.stdout, process.stderr), readers):
            if not reader.is_alive():
                stream.close()
        if writer is not None:
            writer.join(timeout=0.1)
    return subprocess.CompletedProcess(process.args, process.returncode, buffers[0][0], buffers[1][0])


def supervise(script, entry, *, site=False, isolated_cwd=False):
    try:
        with ExitStack() as stack:
            directory = stack.enter_context(TemporaryDirectory(prefix="jwt-check-")) if isolated_cwd else None
            process = subprocess.Popen(
                worker_command(script, entry, sys.argv[1:], site=site), cwd=directory,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_environment(directory),
                start_new_session=os.name == "posix",
            )
            result = capture_process(process, TIME_LIMIT, group=True)
        sys.stdout.buffer.write(result.stdout)
        sys.stderr.buffer.write(result.stderr)
        return result.returncode
    except subprocess.TimeoutExpired:
        sys.stderr.buffer.write("機械検査の制限時間を超えました。\n".encode())
    except CheckLimit:
        sys.stderr.buffer.write("検査結果が出力上限を超えています。\n".encode())
    except (OSError, ValueError):
        sys.stderr.buffer.write("機械検査を完了できませんでした。\n".encode())
    return 1


if __name__ == "__main__":
    raise SystemExit(2)
