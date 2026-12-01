"""Run checks on a disposable snapshot, with bounded output and clean credentials.

This is not a full sandbox: repository code still shares the container's UID,
filesystem and network. Linux parent-process inspection is disabled, inherited
credentials are excluded, and ordinary descendants are killed as a process group.
A hostile process can still attack shared resources or escape that process group.
"""

import ctypes
import math
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
import tempfile
import time


OUTPUT_LIMIT = 2 * 1024 * 1024
RETURN_LIMIT = 12000
PUBLICATION_RESERVE = 160

# Isolated Python startup keeps repository modules from replacing resource/os
# before the limits are installed. Add the checkout to imports only afterwards.
_CHILD_MAIN = """
import os
import resource
import runpy
import sys
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_FSIZE, (__OUTPUT_LIMIT__, __OUTPUT_LIMIT__))
sys.path.insert(0, os.getcwd())
mode, code = sys.argv[1], sys.argv[2]
if mode == 'pytest':
    sys.argv = ['pytest', '-q']
    runpy.run_module('pytest', run_name='__main__', alter_sys=True)
else:
    sys.argv = ['-c']
    exec(compile(code, '<verification>', 'exec'), {'__name__': '__main__'})
""".replace("__OUTPUT_LIMIT__", str(OUTPUT_LIMIT))


def _protect_parent():
    """Prevent a same-UID Linux child reading our /proc environment or memory.

    Leave the parent non-dumpable after verification. Restoring it while any
    escaped descendant exists would restore access to the agent's credentials.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                         ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        if prctl(4, 0, 0, 0, 0) != 0 or prctl(3, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl could not disable dumpability")
    except (AttributeError, OSError) as exc:
        raise RuntimeError("Cannot protect parent credentials on Linux; checks were not started") from exc


def _validate_snapshot(files):
    if not isinstance(files, dict) or len(files) > 10000:
        raise ValueError("Snapshot must be a dictionary of at most 10000 text files")
    total = 0
    for path, contents in files.items():
        if not isinstance(path, str) or not path or len(path) > 1024:
            raise ValueError("Invalid snapshot path")
        if (PurePosixPath(path).is_absolute()
                or any(c in path for c in "*?[]\\")
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(part in ("", ".", "..", ".git") for part in path.split("/"))):
            raise ValueError("Unsafe snapshot path")
        if not isinstance(contents, str):
            raise ValueError("Snapshot contents must be UTF-8 text")
        size = len(contents.encode("utf-8"))
        if size > 1000000:
            raise ValueError("Snapshot file exceeds the documented read limit")
        total += size
    if total > 10000000:
        raise ValueError("Snapshot exceeds the documented repository byte limit")


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _read_output(handle, label):
    size = os.fstat(handle.fileno()).st_size
    handle.seek(0)
    text = handle.read(RETURN_LIMIT).decode("utf-8", "replace")
    if size > RETURN_LIMIT:
        text += "\n[{} truncated: showing first {} of {} bytes]\n".format(
            label, RETURN_LIMIT, size)
    return text


def verify_snapshot(files, code, deadline, *, max_seconds=40):
    """Return exit_code/stdout/stderr for a fresh, disposable tool-server snapshot.

    Empty code runs installed pytest. Otherwise code is a Python verification
    script. Output files are limited to 2 MiB each, returned streams to their
    first 12000 bytes plus a truncation indicator. A timeout uses exit code 124.
    The caller must redact any sensitive repository/test text before publishing.
    """
    _validate_snapshot(files)
    if not isinstance(code, str):
        raise ValueError("Verification code must be a string")
    if (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
            or not math.isfinite(max_seconds) or max_seconds <= 0):
        raise ValueError("Verification timeout must be a positive finite number")
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise ValueError("Verification deadline must be a finite monotonic time")
    if deadline - time.monotonic() <= PUBLICATION_RESERVE:
        raise TimeoutError("Not enough time for verification and publication")

    with tempfile.TemporaryDirectory(prefix="agent-check-", dir="/tmp") as directory:
        root = Path(directory)
        checkout = root / "checkout"
        checkout.mkdir()
        for path, contents in files.items():
            destination = checkout / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(contents, encoding="utf-8")
        home = root / "home"
        home.mkdir()
        environment = {
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            "HOME": str(home), "TMPDIR": str(root), "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "XDG_CACHE_HOME": str(home / "cache"),
        }
        timeout = min(40, max_seconds, deadline - time.monotonic() - PUBLICATION_RESERVE)
        if timeout <= 0:
            raise TimeoutError("Not enough time for verification and publication")
        _protect_parent()
        command = [sys.executable, "-I", "-B", "-c", _CHILD_MAIN,
                   "code" if code.strip() else "pytest", code]
        with tempfile.TemporaryFile(dir=str(root)) as stdout, tempfile.TemporaryFile(dir=str(root)) as stderr:
            try:
                process = subprocess.Popen(
                    command, cwd=str(checkout), env=environment,
                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                    close_fds=True, start_new_session=True)
            except OSError as exc:
                return {"exit_code": 127, "stdout": "", "stderr": str(exc)}
            timed_out = False
            try:
                try:
                    process.wait(timeout=timeout)
                    exit_code = process.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_group(process)
                    process.wait()
                    exit_code = 124
            finally:
                # The primary process may exit while its descendants keep running.
                _kill_group(process)
            result = {"exit_code": exit_code,
                      "stdout": _read_output(stdout, "stdout"),
                      "stderr": _read_output(stderr, "stderr")}
            if timed_out:
                result["stderr"] += "\n[verification timed out after {:.3f} seconds]\n".format(timeout)
            return result
