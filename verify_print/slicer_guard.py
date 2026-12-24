"""slicer_guard — one brake for every Bambu Studio / OrcaSlicer CLI call.

Why: a Bambu Studio CLI process once spent 70 minutes inside
GCodeProcessor::TimeProcessor::post_process writing 8.6 GB, and the machine (16 GB RAM,
~17 GB free disk shared with swap) froze until a forced restart. A time limit alone
does not protect the disk: at 2 MB/s, 900 s is ~1.8 GB.

What the brake does, for every run:
  1. Before starting: refuses if the disk that holds the home folder has less than
     MIN_FREE_START free (10 GB).
  2. Hard wall-clock limit (default 900 s).
  3. While it runs, every POLL seconds: if the slicer has written more than MAX_OUTPUT
     (1 GB, measured both as bytes the process wrote to disk, on macOS, and as the size of
     the watched output paths) or free disk drops under MIN_FREE_RUN (8 GB), it kills the
     slicer and deletes what it wrote half-way (only files inside the watched paths that
     appeared or changed during the run — never anything else).
  4. One line per run in a log (see log_path).

The three limits are yours to move. Environment variables, read once at import:

  SLICER_GUARD_MIN_FREE_START_GB   default 10
  SLICER_GUARD_MIN_FREE_RUN_GB     default 8
  SLICER_GUARD_MAX_OUTPUT_MB       default 1024
  SLICER_GUARD_LOG                 a file path, or "off" for no log

Standard library only, Python >= 3.9, so it can be used from anywhere:

  * from Python inside verify_print:   from verify_print.slicer_guard import run
  * from Python outside verify_print:  load this file by path (see load_by_path below)
  * from any language / the shell:     slicer-guard --label X --timeout 600 \
                                           --watch OUTDIR -- /Applications/BambuStudio.app/... args

CLI exit codes: the slicer's own code when it finishes · 97 refused (low disk at start) ·
98 killed (output too big or disk too low) · 124 killed (time limit).
"""
# No `from __future__ import annotations`: callers outside verify_print load this file by path
# (not in sys.modules), and dataclasses then crash resolving string annotations.
import argparse
import ctypes
import ctypes.util
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

GB = 1024 ** 3
MB = 1024 ** 2



def _env_number(name: str, default: float) -> float:
    """A non-negative number from the environment; anything else keeps the default."""
    raw = os.environ.get(name)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return default
        if value >= 0:
            return value
    return default


MIN_FREE_START = int(_env_number("SLICER_GUARD_MIN_FREE_START_GB", 10) * GB)
MIN_FREE_RUN = int(_env_number("SLICER_GUARD_MIN_FREE_RUN_GB", 8) * GB)
MAX_OUTPUT = int(_env_number("SLICER_GUARD_MAX_OUTPUT_MB", 1024) * MB)
DEFAULT_TIMEOUT = 900
POLL_SECONDS = 2.0
TERM_GRACE = 5.0

EXIT_REFUSED = 97
EXIT_KILLED = 98
EXIT_TIMEOUT = 124

MODEL_SUFFIXES = (".stl", ".3mf", ".step", ".stp", ".obj", ".amf")


# ---------- errors (Python API) ----------

class SlicerGuardError(RuntimeError):
    """Base: the guard refused or stopped the run. `.result` holds the GuardResult."""

    def __init__(self, message: str, result: "GuardResult"):
        super().__init__(message)
        self.result = result


class SlicerGuardRefused(SlicerGuardError):
    """Not started: too little free disk."""


class SlicerGuardKilled(SlicerGuardError):
    """Killed while running: output too big or disk too low."""


class SlicerGuardTimeout(SlicerGuardError, subprocess.TimeoutExpired):
    """Killed at the hard time limit. Also a subprocess.TimeoutExpired, so existing
    `except subprocess.TimeoutExpired` handlers keep working."""

    def __init__(self, message: str, result: "GuardResult"):
        SlicerGuardError.__init__(self, message, result)
        self.cmd = result.cmd
        self.timeout = result.timeout
        self.output = self.stdout = result.stdout
        self.stderr = result.stderr

    def __str__(self) -> str:  # TimeoutExpired.__str__ would hide our message
        return self.args[0]


@dataclass
class GuardResult:
    cmd: List[str]
    label: str
    model: str
    timeout: float
    verdict: str = "ok"            # ok | exit | refused_disk | killed_timeout | killed_output | killed_disk
    returncode: Optional[int] = None
    reason: str = ""
    seconds: float = 0.0
    written_bytes: int = 0         # bytes the slicer process wrote to disk (macOS rusage), peak
    output_bytes: int = 0          # growth of the watched paths during the run, peak
    free_min_bytes: int = 0        # lowest free disk seen
    deleted: List[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    pid: Optional[int] = None

    @property
    def killed(self) -> bool:
        return self.verdict.startswith("killed")

    def completed(self) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(self.cmd, self.returncode, self.stdout, self.stderr)


# ---------- measurements ----------

def free_bytes(path: str = "") -> int:
    """Free bytes on the disk that holds the home folder (or `path`), as the
    guard sees it. SLICER_GUARD_FAKE_FREE_GB can only LOWER the reading (to simulate a
    nearly full disk in tests); it can never make the guard more permissive."""
    real = shutil.disk_usage(path or str(Path.home())).free
    fake = os.environ.get("SLICER_GUARD_FAKE_FREE_GB")
    if fake:
        try:
            return min(real, int(float(fake) * GB))
        except ValueError:
            pass
    return real


_libproc = None


def _proc_written_bytes(pid: int) -> Optional[int]:
    """ri_diskio_byteswritten from proc_pid_rusage(RUSAGE_INFO_V2) — the counter behind
    macOS's own "disk writes" reports. None if unavailable (non-macOS)."""
    global _libproc
    if sys.platform != "darwin":
        return None
    try:
        if _libproc is None:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        buf = (ctypes.c_uint64 * 64)()   # rusage_info_v2 = 16-byte uuid + 18 uint64; extra room
        if _libproc.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(2), ctypes.byref(buf)) != 0:
            return None
        # buf[0..1] = uuid; then user_time, system_time, pkg_idle_wkups, interrupt_wkups,
        # pageins, wired_size, resident_size, phys_footprint, proc_start_abstime,
        # proc_exit_abstime, child_user_time, child_system_time, child_pkg_idle_wkups,
        # child_interrupt_wkups, child_pageins, child_elapsed_abstime, diskio_bytesread,
        # diskio_byteswritten  -> index 2 + 17 = 19
        return int(buf[19])
    except (OSError, AttributeError):
        return None


def _snapshot(paths: Sequence[Path]) -> Dict[str, Tuple[float, int]]:
    snap: Dict[str, Tuple[float, int]] = {}
    for f in _iter_files(paths):
        try:
            st = f.stat()
            snap[str(f)] = (st.st_mtime, st.st_size)
        except OSError:
            pass
    return snap


def _iter_files(paths: Sequence[Path]) -> Iterable[Path]:
    for p in paths:
        if p.is_file():
            yield p
        elif p.is_dir():
            for root, _dirs, files in os.walk(p):
                for name in files:
                    yield Path(root) / name


def _size(paths: Sequence[Path]) -> int:
    total = 0
    for f in _iter_files(paths):
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total


def _cleanup(paths: Sequence[Path], before: Dict[str, Tuple[float, int]],
             dirs_before: Sequence[str]) -> List[str]:
    """Delete only files inside the watched paths that are new or changed since the run
    started, then the directories the run created and left empty."""
    deleted: List[str] = []
    for f in list(_iter_files(paths)):
        try:
            st = f.stat()
        except OSError:
            continue
        if before.get(str(f)) != (st.st_mtime, st.st_size):
            try:
                f.unlink()
                deleted.append(str(f))
            except OSError:
                pass
    for p in paths:
        if p.is_dir():
            for root, dirs, _files in os.walk(p, topdown=False):
                for d in dirs:
                    full = os.path.join(root, d)
                    if full not in dirs_before:
                        try:
                            os.rmdir(full)   # only if empty
                        except OSError:
                            pass
    return deleted


def _dirs(paths: Sequence[Path]) -> List[str]:
    out: List[str] = []
    for p in paths:
        if p.is_dir():
            for root, dirs, _ in os.walk(p):
                out.extend(os.path.join(root, d) for d in dirs)
    return out


def _model_from_cmd(cmd: Sequence[str]) -> str:
    names, skip = [], False
    for a in cmd[1:]:
        a = str(a)
        if skip:                       # the value of --export-3mf / --outputdir / --load-* is not a model
            skip = False
            continue
        if a.startswith("--export") or a.startswith("--load") or a == "--outputdir":
            skip = True
            continue
        if a.lower().endswith(MODEL_SUFFIXES):
            names.append(os.path.basename(a))
    return ",".join(names) or "?"


# ---------- log ----------

def log_path() -> Optional[Path]:
    """Where the one-line-per-run log goes. SLICER_GUARD_LOG sets the file, or turns the
    log off with "off". Default: ~/Library/Logs/slicer-guard.log on macOS, otherwise
    $XDG_STATE_HOME/verify-print/slicer-guard.log (~/.local/state when unset)."""
    env = os.environ.get("SLICER_GUARD_LOG")
    if env:
        if env.strip().lower() in ("off", "none"):
            return None
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Logs" / "slicer-guard.log"
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "verify-print" / "slicer-guard.log"


def _log(res: GuardResult, cwd: Optional[str]) -> None:
    target = log_path()
    if target is None:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    fields = [
        stamp,
        f"verdict={res.verdict}",
        f"label={res.label}",
        f"model={res.model}",
        f"secs={res.seconds:.1f}",
        f"written_mb={res.written_bytes / MB:.1f}",
        f"out_mb={res.output_bytes / MB:.1f}",
        f"free_gb_min={res.free_min_bytes / GB:.1f}",
        f"rc={res.returncode if res.returncode is not None else '-'}",
        f"pid={res.pid or '-'}",
        f"deleted={len(res.deleted)}",
        f"bin={os.path.basename(res.cmd[0]) if res.cmd else '?'}",
        f"cwd={cwd or os.getcwd()}",
    ]
    if res.reason:
        fields.append("reason=" + res.reason.replace("\t", " ").replace("\n", " "))
    line = "\t".join(fields) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        sys.stderr.write("[slicer-guard] could not write log: " + line)


# ---------- the brake ----------

def _read_tail(fh, limit: int = 4 * MB) -> str:
    try:
        fh.flush()
        size = os.fstat(fh.fileno()).st_size
        fh.seek(max(0, size - limit))
        return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(TERM_GRACE)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    except OSError:
        pass


def guard(cmd: Sequence[str], *, label: str, timeout: float = DEFAULT_TIMEOUT,
          watch: Sequence[os.PathLike] = (), cwd: Optional[os.PathLike] = None,
          model: Optional[str] = None,
          min_free_start: int = MIN_FREE_START, min_free_run: int = MIN_FREE_RUN,
          max_output: int = MAX_OUTPUT, poll: float = POLL_SECONDS,
          free_fn: Callable[[], int] = free_bytes,
          env: Optional[Dict[str, str]] = None) -> GuardResult:
    """Run `cmd` under the brake and return a GuardResult (never raises for a guard
    stop; see run() for the raising, subprocess.run-like variant)."""
    cmd = [str(c) for c in cmd]
    watch_paths = [Path(w).resolve() for w in watch]
    res = GuardResult(cmd=cmd, label=label, model=model or _model_from_cmd(cmd), timeout=timeout)
    cwd_s = str(cwd) if cwd is not None else None

    free0 = free_fn()
    res.free_min_bytes = free0
    if free0 < min_free_start:
        res.verdict = "refused_disk"
        res.reason = (f"only {free0 / GB:.1f} GB free on the disk; slicing needs at least "
                      f"{min_free_start / GB:.0f} GB (SLICER_GUARD_MIN_FREE_START_GB changes the limit)")
        _log(res, cwd_s)
        return res

    before = _snapshot(watch_paths)
    dirs_before = _dirs(watch_paths)
    base_size = sum(sz for _mt, sz in before.values())   # count only what this run adds
    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=cwd_s, stdout=out_f, stderr=err_f,
                            stdin=subprocess.DEVNULL, env=env)
    res.pid = proc.pid

    # If the guard itself is told to stop, the slicer stops with it (no orphan).
    old_handlers = {}

    def _forward(signum, _frame):
        _stop(proc)
        raise KeyboardInterrupt(f"slicer-guard got signal {signum}")

    # SIGHUP does not exist on Windows
    for sig in (getattr(signal, n) for n in ("SIGTERM", "SIGHUP", "SIGINT") if hasattr(signal, n)):
        try:
            old_handlers[sig] = signal.signal(sig, _forward)
        except (ValueError, OSError):   # not on the main thread
            pass

    try:
        while True:
            try:
                proc.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                pass
            elapsed = time.monotonic() - t0
            written = _proc_written_bytes(proc.pid) or 0
            res.written_bytes = max(res.written_bytes, written)
            res.output_bytes = max(res.output_bytes, _size(watch_paths) - base_size)
            free = free_fn()
            res.free_min_bytes = min(res.free_min_bytes, free)
            if elapsed > timeout:
                res.verdict = "killed_timeout"
                res.reason = f"time limit {timeout:.0f}s reached"
            elif max(written, res.output_bytes) > max_output:
                res.verdict = "killed_output"
                res.reason = (f"slicer wrote {max(written, res.output_bytes) / MB:.0f} MB "
                              f"(limit {max_output / MB:.0f} MB)")
            elif free < min_free_run:
                res.verdict = "killed_disk"
                res.reason = (f"free disk fell to {free / GB:.1f} GB "
                              f"(limit {min_free_run / GB:.0f} GB)")
            if res.killed:
                _stop(proc)
                break
    finally:
        if proc.poll() is None:      # exception path: never leave the slicer running
            _stop(proc)
        for sig, h in old_handlers.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass
        res.seconds = time.monotonic() - t0
        res.returncode = proc.returncode
        res.output_bytes = max(res.output_bytes, _size(watch_paths) - base_size)
        res.stdout = _read_tail(out_f)
        res.stderr = _read_tail(err_f)
        out_f.close()
        err_f.close()
        if res.killed:
            res.deleted = _cleanup(watch_paths, before, dirs_before)
        elif res.returncode not in (0, None):
            res.verdict = "exit"
        _log(res, cwd_s)
    return res


def run(cmd: Sequence[str], *, label: str, timeout: float = DEFAULT_TIMEOUT,
        watch: Sequence[os.PathLike] = (), cwd: Optional[os.PathLike] = None,
        model: Optional[str] = None, **kw) -> subprocess.CompletedProcess:
    """subprocess.run(cmd, capture_output=True, text=True, timeout=...) under the brake.
    Returns CompletedProcess when the slicer finishes (any exit code). Raises
    SlicerGuardRefused / SlicerGuardKilled / SlicerGuardTimeout when the guard stops it."""
    res = guard(cmd, label=label, timeout=timeout, watch=watch, cwd=cwd, model=model, **kw)
    msg = f"slicer-guard [{res.label}] {res.verdict}: {res.reason}"
    if res.verdict == "refused_disk":
        raise SlicerGuardRefused(msg, res)
    if res.verdict == "killed_timeout":
        raise SlicerGuardTimeout(msg, res)
    if res.killed:
        raise SlicerGuardKilled(msg, res)
    return res.completed()


def load_by_path(path: str):
    """For callers outside verify_print (importing the package would pull trimesh):

        import importlib.util
        spec = importlib.util.spec_from_file_location("slicer_guard", GUARD_PATH)
        slicer_guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(slicer_guard)
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("slicer_guard", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("slicer_guard", mod)
    spec.loader.exec_module(mod)
    return mod


# ---------- CLI ----------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="slicer-guard",
        description="Run a slicer CLI with a disk / size / time brake. Put the slicer command after --.")
    ap.add_argument("--label", default="shell", help="who is calling (goes to the log)")
    ap.add_argument("--model", default=None, help="model name for the log (default: from the command)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="hard limit, seconds")
    ap.add_argument("--watch", action="append", default=[],
                    help="output dir/file to measure and clean up on a kill (repeatable)")
    ap.add_argument("--max-output-mb", type=float, default=MAX_OUTPUT / MB)
    ap.add_argument("--min-free-start-gb", type=float, default=MIN_FREE_START / GB)
    ap.add_argument("--min-free-run-gb", type=float, default=MIN_FREE_RUN / GB)
    ap.add_argument("--poll", type=float, default=POLL_SECONDS)
    ap.add_argument("--quiet", action="store_true", help="do not echo the slicer's output")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        ap.error("no slicer command given (put it after --)")
    res = guard(cmd, label=a.label, timeout=a.timeout, watch=a.watch, model=a.model,
                max_output=int(a.max_output_mb * MB),
                min_free_start=int(a.min_free_start_gb * GB),
                min_free_run=int(a.min_free_run_gb * GB), poll=a.poll)
    if not a.quiet:
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
    if res.verdict == "refused_disk":
        sys.stderr.write(f"slicer-guard: REFUSED — {res.reason}\n")
        return EXIT_REFUSED
    if res.verdict == "killed_timeout":
        sys.stderr.write(f"slicer-guard: KILLED — {res.reason}; deleted {len(res.deleted)} file(s)\n")
        return EXIT_TIMEOUT
    if res.killed:
        sys.stderr.write(f"slicer-guard: KILLED — {res.reason}; deleted {len(res.deleted)} file(s)\n")
        return EXIT_KILLED
    return res.returncode if res.returncode is not None else 1


if __name__ == "__main__":
    sys.exit(main())
