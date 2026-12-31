import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from factory.core.config import load_config
from factory.deploy import release, supervisor
from factory.vcs.git import git


def test_server_gets_absolute_config_path(tmp_path, monkeypatch):
    """The server runs inside releases/current, which has no factory.toml (it is gitignored)."""
    (tmp_path / "factory.toml").write_text('[targets.factory]\ncode_repo = "unused"\n')
    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))

    sup = supervisor.Supervisor(load_config("factory.toml"), "factory.toml")
    sup._start()

    cmd, kw = started[0]
    assert kw["cwd"] == sup.current
    assert Path(cmd[cmd.index("--config") + 1]) == (tmp_path / "factory.toml").resolve()


# ---------------------------------------------------------------- stopping a real supervisor process
def wait_for(check, what, timeout=90):
    deadline = time.time() + timeout
    while not (value := check()):
        assert time.time() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)
    return value


def pid_in(path):
    return int(path.read_text()) if path.exists() and path.read_text().strip() else 0


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def start(tmp_path):
    """Start `factory supervise` on a release whose server only writes its pid. Returns the process."""
    procs, pids = [], [tmp_path / "server.pid", tmp_path / "build.pid"]
    server = tmp_path / "server.py"
    server.write_text(f"import os, time\nopen({str(pids[0])!r}, 'w').write(str(os.getpid()))\ntime.sleep(300)\n")

    def run(serve_cmd=f"{sys.executable} {server}", build_cmd=""):
        old = tmp_path / "releases" / "old111"
        old.mkdir(parents=True)
        (tmp_path / "releases" / "current").symlink_to(old)
        (tmp_path / "factory.toml").write_text(
            f"[deploy]\nserve_cmd = {serve_cmd!r}\nbuild_cmd = {build_cmd!r}\nsmoke_cmd = ''\n"
            f"health_url = 'http://127.0.0.1:9/healthz'\n[targets.factory]\ncode_repo = '{tmp_path}/src'\n")
        env = {**os.environ, "PYTHONPATH": str(Path(supervisor.__file__).parents[2])}
        procs.append(subprocess.Popen([sys.executable, "-m", "factory.cli", "--config", str(tmp_path / "factory.toml"),
                                       "supervise"], cwd=tmp_path, env=env))
        wait_for(lambda: pid_in(pids[0]), "the server to start")
        wait_for(lambda: release.read_status(tmp_path / "data"), "the first status")
        return procs[0]
    yield run
    for p in procs:
        p.kill()
        p.wait()
    for pid in filter(None, map(pid_in, pids)):
        if alive(pid):
            os.kill(pid, signal.SIGKILL)


def request_deploy(tmp_path):
    git("init", "-q", "-b", "main", str(tmp_path / "src"))
    git("commit", "-q", "--allow-empty", "-m", "x", cwd=tmp_path / "src")
    sha = git("rev-parse", "HEAD", cwd=tmp_path / "src").strip()
    release.request_deploy(tmp_path / "data", sha)
    return sha


def assert_deploy_was_abandoned(tmp_path, sha):
    st = release.read_status(tmp_path / "data")
    assert st["state"] == "failed" and st["sha"] == sha[:12] and st["message"] == supervisor.INTERRUPTED
    assert not release.deploy_state(tmp_path / "data")["online"]
    assert (tmp_path / "releases" / "current").resolve().name == "old111"
    assert sorted(p.name for p in (tmp_path / "releases").iterdir()) == sorted([sha[:12], "current", "old111"])


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_stop_signal_stops_the_server(start, tmp_path, sig):
    p = start()
    p.send_signal(sig)
    assert p.wait(60) == 0
    assert not alive(pid_in(tmp_path / "server.pid"))
    assert not release.deploy_state(tmp_path / "data")["online"]        # at once, not when the heartbeat goes stale
    assert release.read_status(tmp_path / "data")["state"] == "idle"


def test_a_server_behind_a_wrapper_is_stopped_too(start, tmp_path):
    p = start(serve_cmd=f'sh -c "{sys.executable} {tmp_path}/server.py; true"')
    p.terminate()
    assert p.wait(60) == 0
    assert not alive(pid_in(tmp_path / "server.pid"))


def test_stopping_during_a_build_stops_the_build(start, tmp_path):
    p = start(build_cmd=f"sh -c 'echo $$ > {tmp_path}/build.pid; sleep 300; true'; true".replace("'", '"'))
    sha = request_deploy(tmp_path)
    build = wait_for(lambda: pid_in(tmp_path / "build.pid"), "the build")
    p.terminate()
    assert p.wait(60) == 0
    assert not alive(build) and not alive(pid_in(tmp_path / "server.pid"))
    assert_deploy_was_abandoned(tmp_path, sha)


def test_stopping_during_the_health_poll_keeps_the_previous_release(start, tmp_path):
    p = start()
    first = pid_in(tmp_path / "server.pid")
    sha = request_deploy(tmp_path)
    second = wait_for(lambda: pid_in(tmp_path / "server.pid") not in (0, first) and pid_in(tmp_path / "server.pid"),
                      "the new server")
    assert (tmp_path / "releases" / "current").resolve().name == sha[:12]
    p.terminate()
    assert p.wait(60) == 0
    assert not alive(first) and not alive(second)
    assert_deploy_was_abandoned(tmp_path, sha)


def test_a_signal_while_a_process_starts_is_held_back(tmp_path):
    """Raised before the new process is recorded, it would leave a server that nobody stops."""
    (tmp_path / "factory.toml").write_text('[targets.factory]\ncode_repo = "unused"\n')
    sup = supervisor.Supervisor(load_config(tmp_path / "factory.toml"), "factory.toml")
    recorded = []
    with pytest.raises(SystemExit):
        with sup._hold():
            sup._on_signal(signal.SIGTERM, None)
            recorded.append("process")
    assert recorded == ["process"]
    sup._on_signal(signal.SIGTERM, None)                                # a second one does not interrupt the cleanup


def test_the_health_poll_stops_even_if_the_stop_exception_was_lost(tmp_path, monkeypatch):
    """A signal that lands in a weakref callback has its SystemExit ignored by Python."""
    (tmp_path / "factory.toml").write_text('[targets.factory]\ncode_repo = "unused"\n')
    sup = supervisor.Supervisor(load_config(tmp_path / "factory.toml"), "factory.toml")

    def get(*a, **kw):
        try:
            sup._on_signal(signal.SIGTERM, None)
        except SystemExit:
            pass
        return supervisor.httpx.Response(200)

    monkeypatch.setattr(supervisor.httpx, "get", get)
    with pytest.raises(SystemExit):
        sup.healthy()


def test_an_interrupted_deploy_is_still_reported_by_the_next_supervisor(tmp_path, monkeypatch):
    (tmp_path / "factory.toml").write_text('[targets.factory]\ncode_repo = "unused"\n')
    sup = supervisor.Supervisor(load_config(tmp_path / "factory.toml"), "factory.toml")
    (tmp_path / "releases" / "old111").mkdir(parents=True)
    sup._point_current(tmp_path / "releases" / "old111")
    # killed outright in the middle of a build, so it could not report anything itself
    release.write_status(sup.cfg.data_dir, {"state": "building", "action": "deploy", "sha": "abc", "message": "m"})
    seen = []
    monkeypatch.setattr(sup, "_start", lambda: None)
    monkeypatch.setattr(supervisor.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sup, "handle_request", lambda: seen.append(release.read_status(sup.cfg.data_dir)) or sys.exit())
    monkeypatch.setattr(supervisor.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit):
        sup.run()
    assert seen[0]["state"] == "failed" and seen[0]["sha"] == "abc" and seen[0]["message"] == supervisor.INTERRUPTED
