"""Tests for slicer_guard.

No real slicer is run. The "slicer" is a tiny Python script that writes a file which keeps
growing, so the brake is proven on the behaviour it exists for (a CLI stuck writing
G-code) without ever filling the disk. Low disk is simulated with an injected free_fn or the
SLICER_GUARD_FAKE_FREE_GB variable, which can only lower the reading.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from verify_print import slicer_guard as g

MB = 1024 ** 2
GB = 1024 ** 3
GUARD_FILE = Path(g.__file__)

GROWER = textwrap.dedent("""
    import os, sys, time
    out, mb, delay = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
    chunk = b"G1 X0 Y0\\n" * (1024 * 1024 // 9)
    with open(out, "wb") as f:
        for _ in range(mb):
            f.write(chunk); f.flush()
            time.sleep(delay)
    print("finished", out)
""")


@pytest.fixture
def env(tmp_path, monkeypatch):
    log = tmp_path / "guard.log"
    monkeypatch.setenv("SLICER_GUARD_LOG", str(log))
    monkeypatch.delenv("SLICER_GUARD_FAKE_FREE_GB", raising=False)
    grower = tmp_path / "fake_slicer.py"
    grower.write_text(GROWER)
    out = tmp_path / "out"
    out.mkdir()
    keep = out / "user_file_before_run.txt"          # must survive every cleanup
    keep.write_text("not the slicer's")
    return {"log": log, "grower": grower, "out": out, "keep": keep, "tmp": tmp_path}


def _cmd(e, mb, delay=0.0, name="plate_1.gcode"):
    return [sys.executable, str(e["grower"]), str(e["out"] / name), str(mb), str(delay)], e["out"] / name


def _plenty():
    return 100 * GB


# CLI runs that are not about free disk switch those two limits off, so the suite does not
# depend on how much space the machine running it happens to have.
NO_DISK_LIMITS = ["--min-free-start-gb", "0", "--min-free-run-gb", "0"]


def test_normal_run_passes_through(env):
    cmd, gcode = _cmd(env, 2)
    cp = g.run(cmd, label="t", timeout=30, watch=[env["out"]], free_fn=_plenty, poll=0.1)
    assert cp.returncode == 0 and "finished" in cp.stdout
    assert gcode.exists() and env["keep"].exists()
    line = env["log"].read_text().strip().splitlines()[-1]
    assert "verdict=ok" in line and "label=t" in line and "rc=0" in line


def test_refuses_to_start_under_10gb(env):
    cmd, gcode = _cmd(env, 2)
    with pytest.raises(g.SlicerGuardRefused) as ei:
        g.run(cmd, label="t", timeout=30, watch=[env["out"]], free_fn=lambda: 9 * GB)
    assert "9.0 GB free" in str(ei.value)
    assert not gcode.exists()                           # never started
    assert "verdict=refused_disk" in env["log"].read_text()


def test_kills_when_output_passes_limit_and_deletes_it(env):
    # limit scaled down to 20 MB so the test never writes a gigabyte
    cmd, gcode = _cmd(env, 400, delay=0.01)
    with pytest.raises(g.SlicerGuardKilled) as ei:
        g.run(cmd, label="t", timeout=60, watch=[env["out"]], free_fn=_plenty,
              max_output=20 * MB, poll=0.2)
    res = ei.value.result
    assert res.verdict == "killed_output"
    assert res.output_bytes > 20 * MB or res.written_bytes > 20 * MB
    assert not gcode.exists(), "half-written output must be deleted"
    assert env["keep"].exists(), "files that existed before the run are not touched"
    assert str(gcode) in res.deleted
    line = env["log"].read_text().strip().splitlines()[-1]
    assert "verdict=killed_output" in line and "deleted=1" in line


def test_preexisting_bulk_does_not_count_toward_limit(env):
    (env["out"] / "old_big.bin").write_bytes(b"\0" * (30 * MB))   # bigger than the limit
    cmd, gcode = _cmd(env, 2)
    cp = g.run(cmd, label="t", timeout=30, watch=[env["out"]], free_fn=_plenty,
               max_output=20 * MB, poll=0.1)
    assert cp.returncode == 0 and gcode.exists()


def test_kills_when_disk_falls_under_8gb(env):
    readings = iter([20 * GB, 12 * GB, 9 * GB] + [7 * GB] * 1000)
    cmd, gcode = _cmd(env, 400, delay=0.01)
    with pytest.raises(g.SlicerGuardKilled) as ei:
        g.run(cmd, label="t", timeout=60, watch=[env["out"]],
              free_fn=lambda: next(readings), poll=0.1)
    assert ei.value.result.verdict == "killed_disk"
    assert "7.0 GB" in str(ei.value)
    assert not gcode.exists() and env["keep"].exists()


def test_hard_time_limit_is_a_timeoutexpired(env):
    cmd, gcode = _cmd(env, 1000, delay=0.05)          # would take ~50 s
    with pytest.raises(subprocess.TimeoutExpired) as ei:
        g.run(cmd, label="t", timeout=1.0, watch=[env["out"]], free_fn=_plenty, poll=0.2)
    assert isinstance(ei.value, g.SlicerGuardTimeout)
    assert ei.value.result.verdict == "killed_timeout"
    assert ei.value.result.seconds < 15
    assert not gcode.exists()


def test_fake_free_can_only_lower_the_reading(monkeypatch):
    real = g.shutil.disk_usage(str(Path.home())).free
    monkeypatch.setenv("SLICER_GUARD_FAKE_FREE_GB", "5")
    assert g.free_bytes() <= 5 * GB
    monkeypatch.setenv("SLICER_GUARD_FAKE_FREE_GB", "100000")
    assert g.free_bytes() == real


def test_written_bytes_counter_sees_the_process(env):
    if sys.platform != "darwin":
        pytest.skip("rusage disk counter is macOS-only")
    cmd, _ = _cmd(env, 30, delay=0.02)
    res = g.guard(cmd, label="t", timeout=60, watch=[env["out"]], free_fn=_plenty, poll=0.2)
    assert res.verdict == "ok"
    assert res.written_bytes > 5 * MB


# ---- the CLI, as shell callers and other languages use it ----

def _cli(args, env_extra, cwd):
    e = dict(os.environ, **env_extra)
    return subprocess.run([sys.executable, str(GUARD_FILE), *args], capture_output=True,
                          text=True, env=e, cwd=str(cwd), timeout=120)


def test_cli_refuses_with_simulated_low_disk(env):
    cmd, gcode = _cmd(env, 2)
    r = _cli(["--label", "cli", "--watch", str(env["out"]), "--", *cmd],
             {"SLICER_GUARD_FAKE_FREE_GB": "9.5", "SLICER_GUARD_LOG": str(env["log"])}, env["tmp"])
    assert r.returncode == g.EXIT_REFUSED
    assert "REFUSED" in r.stderr and not gcode.exists()


def test_cli_kills_growing_output(env):
    cmd, gcode = _cmd(env, 400, delay=0.01)
    r = _cli(["--label", "cli", "--max-output-mb", "20", "--poll", "0.2", *NO_DISK_LIMITS,
              "--watch", str(env["out"]), "--", *cmd],
             {"SLICER_GUARD_LOG": str(env["log"])}, env["tmp"])
    assert r.returncode == g.EXIT_KILLED
    assert "KILLED" in r.stderr and not gcode.exists() and env["keep"].exists()


def test_cli_timeout_exit_124(env):
    cmd, _ = _cmd(env, 1000, delay=0.05)
    r = _cli(["--label", "cli", "--timeout", "1", "--poll", "0.2", *NO_DISK_LIMITS,
              "--watch", str(env["out"]), "--", *cmd],
             {"SLICER_GUARD_LOG": str(env["log"])}, env["tmp"])
    assert r.returncode == g.EXIT_TIMEOUT


def test_cli_passes_exit_code_and_output(env):
    r = _cli(["--label", "cli", *NO_DISK_LIMITS, "--", sys.executable, "-c", "print('hi'); raise SystemExit(3)"],
             {"SLICER_GUARD_LOG": str(env["log"])}, env["tmp"])
    assert r.returncode == 3 and "hi" in r.stdout
    assert "verdict=exit" in env["log"].read_text()


def test_guard_signal_stops_the_slicer(env):
    """If the caller kills the guard (e.g. node's execFile timeout sends SIGTERM), the
    slicer must die with it — an orphaned CLI is how a 70-minute run can happen."""
    import signal
    import time
    pidfile = env["tmp"] / "child.pid"
    child = (f"import os,time; open({str(pidfile)!r},'w').write(str(os.getpid())); time.sleep(60)")
    p = subprocess.Popen([sys.executable, str(GUARD_FILE), "--label", "sig", "--poll", "0.2",
                          *NO_DISK_LIMITS, "--",
                          sys.executable, "-c", child],
                         env=dict(os.environ, SLICER_GUARD_LOG=str(env["log"])))
    for _ in range(50):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    cpid = int(pidfile.read_text())
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=20)
    time.sleep(0.5)
    with pytest.raises(OSError):
        os.kill(cpid, 0)


# ---- verify_print callers go through the brake ----

def test_slice_stl_reports_refusal(env, monkeypatch, tmp_path):
    from verify_print.slicer_simulate import slice_stl
    monkeypatch.setenv("SLICER_GUARD_FAKE_FREE_GB", "3")
    fake_bin = tmp_path / "BambuStudio"
    fake_bin.write_text("#!/bin/sh\necho should-not-run > ran.txt\n")
    fake_bin.chmod(0o755)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid c\nendsolid c\n")
    rep = slice_stl(stl, slicer="bambu", filament_profile=stl, process_profile=stl,
                    machine_profile=stl, output_dir=env["out"], slicer_bin=str(fake_bin))
    assert not rep.success
    assert any("refused_disk" in i for i in rep.issues)
    assert not (env["out"] / "ran.txt").exists()


def test_slice_stl_kills_runaway_fake_slicer(env, monkeypatch, tmp_path):
    from verify_print import slicer_simulate
    monkeypatch.setattr(g, "MAX_OUTPUT", 20 * MB)
    monkeypatch.setattr(g, "POLL_SECONDS", 0.2)
    # guard() binds its defaults at definition time, so patch run() to pass the small limit
    real_run = g.run
    monkeypatch.setattr(g, "run", lambda cmd, **kw: real_run(cmd, max_output=20 * MB, poll=0.2,
                                                             free_fn=_plenty, **kw))
    fake_bin = tmp_path / "BambuStudio"
    fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {env['grower']} plate_1.gcode 400 0.01\n")
    fake_bin.chmod(0o755)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid c\nendsolid c\n")
    rep = slicer_simulate.slice_stl(stl, slicer="bambu", filament_profile=stl, process_profile=stl,
                                    machine_profile=stl, output_dir=env["out"], slicer_bin=str(fake_bin))
    assert not rep.success
    assert any("killed_output" in i for i in rep.issues)
    assert not (env["out"] / "plate_1.gcode").exists()
    assert env["keep"].exists()


def test_project_check_turns_guard_stop_into_warning(env, monkeypatch, tmp_path):
    from verify_print import project_check
    monkeypatch.setenv("SLICER_GUARD_FAKE_FREE_GB", "3")
    fake_bin = tmp_path / "BambuStudio"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)
    with pytest.raises(RuntimeError, match="refused_disk"):
        project_check.slice_project(tmp_path / "x.3mf", slicer_bin=str(fake_bin))


def test_loads_by_path_like_external_callers(env):
    """Scripts that do not want to import the whole package load the guard with
    spec_from_file_location (no sys.modules entry). That must work, on Python 3.9 too."""
    code = (
        "import importlib.util as u, sys\n"
        f"spec = u.spec_from_file_location('slicer_guard', {str(GUARD_FILE)!r})\n"
        "m = u.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "cp = m.run([sys.executable, '-c', 'print(42)'], label='bypath', timeout=10,\n"
        "           min_free_start=0, min_free_run=0)\n"
        "print(cp.stdout.strip())\n"
    )
    for py in (sys.executable, "/usr/bin/python3"):
        if not Path(py).exists():
            continue
        r = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, SLICER_GUARD_LOG=str(env["log"])))
        assert r.returncode == 0, (py, r.stderr)
        assert r.stdout.strip() == "42"


# ---- the limits and the log belong to whoever runs it ----

def test_limits_can_be_moved_from_the_environment(env):
    cmd, gcode = _cmd(env, 2)
    base = {"SLICER_GUARD_FAKE_FREE_GB": "9.5", "SLICER_GUARD_LOG": str(env["log"])}
    args = ["--label", "cli", "--watch", str(env["out"]), "--", *cmd]
    assert _cli(args, base, env["tmp"]).returncode == g.EXIT_REFUSED
    assert not gcode.exists()
    moved = {**base, "SLICER_GUARD_MIN_FREE_START_GB": "0.001", "SLICER_GUARD_MIN_FREE_RUN_GB": "0.001"}
    r = _cli(args, moved, env["tmp"])
    assert r.returncode == 0 and gcode.exists()


def test_a_bad_limit_in_the_environment_keeps_the_default(monkeypatch):
    monkeypatch.setenv("SLICER_GUARD_TEST_NUMBER", "plenty")
    assert g._env_number("SLICER_GUARD_TEST_NUMBER", 10) == 10
    monkeypatch.setenv("SLICER_GUARD_TEST_NUMBER", "-3")
    assert g._env_number("SLICER_GUARD_TEST_NUMBER", 10) == 10
    monkeypatch.setenv("SLICER_GUARD_TEST_NUMBER", "2.5")
    assert g._env_number("SLICER_GUARD_TEST_NUMBER", 10) == 2.5


def test_log_can_be_turned_off(env, monkeypatch):
    monkeypatch.setenv("SLICER_GUARD_LOG", "off")
    assert g.log_path() is None
    cp = g.run([sys.executable, "-c", "print(1)"], label="t", timeout=30, free_fn=_plenty, poll=0.1)
    assert cp.returncode == 0 and not env["log"].exists()


def test_refusal_names_the_setting_that_moves_the_limit(env):
    cmd, _ = _cmd(env, 2)
    with pytest.raises(g.SlicerGuardRefused) as ei:
        g.run(cmd, label="t", timeout=30, watch=[env["out"]], free_fn=lambda: 9 * GB)
    assert "SLICER_GUARD_MIN_FREE_START_GB" in str(ei.value)
