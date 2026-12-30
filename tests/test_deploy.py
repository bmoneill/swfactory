"""The supervisor's request/status channels, restart, and the deploy notices in the web UI."""
import json
import os
import re
import subprocess
import time
import tomllib
from pathlib import Path

import pytest

from factory.core.config import DeployConfig, from_dict
from factory.deploy import release, supervisor
from factory.deploy.supervisor import Supervisor
from factory.web.routes import views
from factory.orchestrator import merge
from factory.vcs.git import git
from tests.test_web import login, make_client, token


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


def write_status(c, **kw):
    now = time.time()
    release.write_status(c.fx.cfg.data_dir, {"state": "idle", "sha": "", "message": "", "updated": now,
                                             "heartbeat": now, **kw})


# ---------------------------------------------------------------- the request / status files
def test_request_channel(tmp_path):
    assert release.request_restart(tmp_path, "abc123", by="human:bob")
    req = release.read_request(tmp_path)
    assert req["action"] == "restart" and req["sha"] == "abc123" and req["by"] == "human:bob"
    assert not release.request_restart(tmp_path, "abc123")          # one pending request at a time
    assert sorted(f.name for f in (tmp_path / "deploy").iterdir()) == ["request.json"]   # no temp files left
    release.request_deploy(tmp_path, "f" * 40, by="human:bob")       # a deploy replaces a pending restart
    req = release.read_request(tmp_path)
    assert req["action"] == "deploy" and req["sha"] == "f" * 40
    assert not release.request_restart(tmp_path, "abc123")          # ... but a restart never replaces a deploy
    assert release.read_request(tmp_path)["action"] == "deploy"


def test_deploy_state(tmp_path):
    assert release.deploy_state(tmp_path) == {"online": False, "state": "idle", "sha": "", "message": "",
                                              "updated": 0, "active": False, "recent": False, "action": ""}
    release.request_deploy(tmp_path, "e" * 40)                       # nobody is reporting: a warning, not progress
    s = release.deploy_state(tmp_path)
    assert s["state"] == "queued" and not s["active"] and "No supervisor" in s["message"]
    (tmp_path / "deploy" / "request.json").unlink()
    now = time.time()
    release.write_status(tmp_path, {"state": "failed", "action": "restart", "sha": "abc", "message": "m",
                                    "updated": now, "heartbeat": now})
    s = release.deploy_state(tmp_path)
    assert s["online"] and s["state"] == "failed" and s["recent"] and not s["active"] and s["action"] == "restart"
    assert not release.deploy_state(tmp_path, now=now + 60)["online"]            # heartbeat went stale
    assert not release.deploy_state(tmp_path, now=now + 3600)["recent"]          # the outcome ages out
    release.request_deploy(tmp_path, "d" * 40)
    s = release.deploy_state(tmp_path)
    assert s["state"] == "queued" and s["active"] and s["sha"] == "d" * 12 and s["action"] == "deploy"
    release.write_status(tmp_path, {"state": "building", "sha": "abc", "updated": now, "heartbeat": now - 60})
    (tmp_path / "deploy" / "request.json").unlink()
    assert not release.deploy_state(tmp_path)["active"]                  # a dead supervisor is not building anything


@pytest.mark.parametrize("junk", ["", "not json", "[1, 2]", '"x"', '{"heartbeat": "soon", "updated": []}'])
def test_garbage_files_are_tolerated(tmp_path, junk):
    d = tmp_path / "deploy"
    d.mkdir()
    (d / "status.json").write_text(junk)
    (d / "request.json").write_text(junk)
    s = release.deploy_state(tmp_path)
    assert s["online"] is False and isinstance(s["state"], str)


# ---------------------------------------------------------------- the supervisor
@pytest.fixture
def sup(tmp_path, monkeypatch):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")},
                     "targets": {"factory": {"code_repo": "c", "issues_repo": "i"}}}, base_dir=tmp_path)
    s = Supervisor(cfg, "factory.toml")
    for name in ("old111", "new222"):
        (tmp_path / "releases" / name).mkdir(parents=True)
    s._point_current(tmp_path / "releases" / "old111")
    s.log, s.healthy_result, s.built = [], True, tmp_path / "releases" / "new222"
    s.history = []
    monkeypatch.setattr(s, "_start", lambda: s.log.append("start"))
    monkeypatch.setattr(s, "_stop", lambda: s.log.append("stop"))
    monkeypatch.setattr(s, "healthy", lambda: s.healthy_result)
    monkeypatch.setattr(supervisor, "git", lambda *a, **k: "")
    monkeypatch.setattr(supervisor, "build_release", lambda *a, **k: s.built)
    real = supervisor.write_status
    monkeypatch.setattr(supervisor, "write_status", lambda d, st: (s.history.append(st["state"]), real(d, st)))
    return s


def status_of(s):
    return release.read_status(s.cfg.data_dir)


def test_successful_deploy_reports_each_step(sup):
    assert sup.deploy("n" * 40)
    assert sup.history == ["building", "restarting", "healthy"]
    assert sup.current.resolve().name == "new222" and sup.log == ["stop", "start"]
    st = status_of(sup)
    assert st["state"] == "healthy" and st["sha"] == "n" * 12 and st["heartbeat"] > 0 and st["action"] == "deploy"


def test_failed_build_keeps_the_release_and_does_not_leak_output(sup, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("release build failed:\nAPI_TOKEN=hunter2")
    monkeypatch.setattr(supervisor, "build_release", boom)
    assert not sup.deploy("n" * 40)
    st = status_of(sup)
    assert st["state"] == "failed" and "hunter2" not in json.dumps(st)
    assert sup.current.resolve().name == "old111" and sup.log == []      # the running server was never touched


def test_unhealthy_release_is_rolled_back(sup):
    sup.healthy_result = False
    assert not sup.deploy("n" * 40)
    assert sup.history[-1] == "rolled_back" and "previous release was restored" in status_of(sup)["message"]
    assert sup.current.resolve().name == "old111" and sup.log == ["stop", "start", "stop", "start"]


def test_restart(sup):
    assert sup.restart()
    assert sup.log == ["stop", "start"] and sup.current.resolve().name == "old111"
    assert status_of(sup)["state"] == "healthy" and status_of(sup)["sha"] == "old111"
    assert status_of(sup)["action"] == "restart"
    sup.healthy_result = False
    assert not sup.restart()
    assert status_of(sup)["state"] == "failed"


def test_handle_request_dispatches_by_action(sup, monkeypatch):
    calls = []
    monkeypatch.setattr(sup, "deploy", lambda sha: calls.append(("deploy", sha)))
    monkeypatch.setattr(sup, "restart", lambda: calls.append(("restart",)))
    d = sup.request.parent
    d.mkdir(parents=True, exist_ok=True)
    for body in ('{"action": "restart", "sha": "x"}', '{"action": "deploy", "sha": "abc"}',
                 '{"sha": "legacy"}',                                   # a request in the old format is a deploy
                 "garbage", '{"action": "restart"}', '{"action": "explode", "sha": "x"}', "[]"):
        sup.request.write_text(body)
        sup.handle_request()                                            # never raises
        assert not sup.request.exists() and not (d / "request.taken").exists()
    assert calls == [("restart",), ("deploy", "abc"), ("deploy", "legacy")]
    sup.handle_request()                                                # nothing pending: a no-op


def test_status_is_queued_before_the_request_is_claimed(sup, monkeypatch):
    seen = []

    def deploy(sha):  # by the time the work starts, the request file is gone and the status covers it
        seen.append((sup.request.exists(), status_of(sup)["state"], status_of(sup)["action"]))
    monkeypatch.setattr(sup, "deploy", deploy)
    sup.request.parent.mkdir(parents=True, exist_ok=True)
    sup.request.write_text('{"action": "deploy", "sha": "abc"}')
    sup.handle_request()
    assert sup.history[0] == "queued" and seen == [(False, "queued", "deploy")]
    assert release.deploy_state(sup.cfg.data_dir)["active"]


def test_a_request_arriving_during_a_deploy_is_kept(sup, monkeypatch):
    sup.request.parent.mkdir(parents=True, exist_ok=True)
    sup.request.write_text('{"action": "deploy", "sha": "first"}')
    monkeypatch.setattr(sup, "deploy", lambda sha: release.request_deploy(sup.cfg.data_dir, "second"))
    sup.handle_request()
    assert json.loads(sup.request.read_text())["sha"] == "second"


def test_deploys_can_be_turned_off(sup):
    """The supervisor refuses too: the request may predate the setting, or come from a server with a newer config."""
    sup.cfg.deploy.enabled = False
    release.request_deploy(sup.cfg.data_dir, "n" * 40)
    sup.handle_request()
    st = status_of(sup)
    assert sup.log == [] and sup.current.resolve().name == "old111" and not sup.request.exists()
    assert st["state"] == "failed" and st["sha"] == "n" * 12 and "enabled = false" in st["message"]
    release.request_restart(sup.cfg.data_dir, "old111")                 # a restart is not a deploy
    sup.handle_request()
    assert sup.log == ["stop", "start"] and status_of(sup)["state"] == "healthy"


# ---------------------------------------------------------------- building and pruning releases
@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "src"
    git("init", "-q", "-b", "main", str(r))
    (r / ".gitignore").write_text(".venv/\ndata/\n")
    git("add", "-A", cwd=r)
    git("commit", "-q", "-m", "first", cwd=r)
    return r


def commit(repo, name):
    git("commit", "-q", "--allow-empty", "-m", name, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).strip()


def test_build_output_that_is_not_utf8(repo, tmp_path):
    sha = commit(repo, "x")
    cfg = DeployConfig(build_cmd=r"printf 'caf\351'", smoke_cmd="")
    assert release.build_release(cfg, str(repo), sha, tmp_path / "releases").name == sha[:12]
    cfg.build_cmd += "; exit 1"
    with pytest.raises(RuntimeError, match="caf\ufffd"):
        release.build_release(cfg, str(repo), sha, tmp_path / "releases")


def test_a_failed_clone_can_be_retried(repo, tmp_path):
    sha, cfg = commit(repo, "x"), DeployConfig(build_cmd="", smoke_cmd="")
    with pytest.raises(RuntimeError):
        release.build_release(cfg, str(tmp_path / "missing"), sha, tmp_path / "releases")
    assert list((tmp_path / "releases").iterdir()) == []
    assert release.build_release(cfg, str(repo), sha, tmp_path / "releases").is_dir()


def build(repo, releases, name, age_hours):
    d = release.build_release(DeployConfig(build_cmd="mkdir -p .venv", smoke_cmd=""), str(repo), commit(repo, name),
                              releases)
    t = time.time() - age_hours * 3600
    os.utime(d, (t, t))
    return d


def test_prune_keeps_what_a_rollback_needs(repo, tmp_path):
    releases = tmp_path / "releases"
    current, previous, spare, stale, building = (
        build(repo, releases, n, age) for n, age in (("current", 90), ("previous", 80), ("spare", 70), ("stale", 60),
                                                     ("building", 0)))
    newest = build(repo, releases, "newest", 2)
    (releases / "current").symlink_to(current)
    assert release.prune_releases(releases, 0, [previous]) == []        # the default deletes nothing
    assert sorted(release.prune_releases(releases, 1, [previous])) == sorted([spare.name, stale.name, newest.name])
    assert sorted(d.name for d in releases.iterdir()) == sorted(["current", current.name, previous.name, building.name])


def test_prune_only_deletes_untouched_releases(repo, tmp_path):
    releases = tmp_path / "releases"
    doomed, edited, with_data, moved = (build(repo, releases, n, 50) for n in ("doomed", "edited", "data", "moved"))
    (edited / "notes.txt").write_text("mine")
    (with_data / "data").mkdir()                                        # ignored by git, but no build makes it
    git("commit", "-q", "--allow-empty", "-m", "local work", cwd=moved)
    for d in (edited, with_data, moved):
        os.utime(d, (0, 0))
    (releases / "0123456789ab").mkdir()                                 # looks like a release, but is not a checkout
    (releases / "backup").mkdir()
    (releases / "abcdef123456").symlink_to(repo)
    os.utime(build(repo, releases, "kept", 2))
    before = {d.name for d in releases.iterdir()}
    assert release.prune_releases(releases, 1, []) == [doomed.name]
    assert before - {d.name for d in releases.iterdir()} == {doomed.name}


def test_only_a_successful_deploy_prunes(sup, monkeypatch):
    calls = []
    monkeypatch.setattr(supervisor, "prune_releases", lambda d, keep, protect: calls.append((keep, protect)) or [])
    sup.cfg.deploy.keep_releases = 3
    old = sup.current.resolve()
    sup.healthy_result = False
    sup.deploy("n" * 40)
    assert calls == []
    sup.healthy_result = True
    sup.deploy("n" * 40)
    assert calls == [(3, [sup.built, old])]


@pytest.mark.parametrize("value", [-1, "5", 1.5, True])
def test_keep_releases_must_be_a_count(value):
    with pytest.raises(ValueError, match="deploy.keep_releases"):
        from_dict({"deploy": {"keep_releases": value}, "targets": {"factory": {}}})


# ---------------------------------------------------------------- pinned dependencies
@pytest.mark.parametrize("pinned", [True, False])
def test_default_build_uses_the_constraints_file_if_the_release_has_one(tmp_path, pinned):
    if pinned:
        (tmp_path / "constraints.txt").write_text("")
    (tmp_path / "python3").write_text("#!/bin/sh\nmkdir -p .venv/bin\n"
                                      "printf '#!/bin/sh\\necho \"$@\"' > .venv/bin/pip; chmod +x .venv/bin/pip\n")
    (tmp_path / "python3").chmod(0o755)
    out = subprocess.run(DeployConfig().build_cmd, shell=True, cwd=tmp_path, capture_output=True, text=True,
                         check=True, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}).stdout
    assert out.split() == ["install", "-q", "-e", "."] + (["-c", "constraints.txt"] if pinned else [])


def test_every_dependency_is_pinned_within_its_bound():
    """Run the command at the top of constraints.txt after changing a dependency in pyproject.toml."""
    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    pins = dict(re.findall(r"^([a-z0-9-]+)==([\d.]+)", (root / "constraints.txt").read_text(), re.M))
    for dep in project["dependencies"] + project["optional-dependencies"]["dev"]:
        name, bound = dep.split(">=")
        assert [int(n) for n in pins[name].split(".")] >= [int(n) for n in bound.split(".")], dep


# ---------------------------------------------------------------- the web UI
def test_status_endpoint(client):
    assert client.get("/deploy/status").status_code == 303                # sign in first
    login(client)
    s = client.get("/deploy/status").json()
    assert s["online"] is False and s["release"] == client.fx.release and s["state"] == "idle"
    write_status(client, state="building", sha="abc")
    s = client.get("/deploy/status").json()
    assert s["online"] and s["active"] and s["state"] == "building"
    assert client.get("/deploy/status").headers["cache-control"] == "no-store"


def test_restart_needs_a_supervisor(client):
    login(client)
    assert "disabled" in client.get("/controls").text and "offline" in client.get("/controls").text
    csrf = token(client.get("/controls").text)
    r = client.post("/controls/restart", data={"csrf": csrf})
    assert r.status_code == 303 and "err=No%20supervisor" in r.headers["location"]
    assert release.read_request(client.fx.cfg.data_dir) is None


def test_restart_button_asks_the_supervisor(client):
    login(client)
    write_status(client)
    page = client.get("/controls").text
    assert "online" in page and "Restart the factory" in page and "disabled" not in page.split("Restart the factory")[0][-200:]
    csrf = token(page)
    r = client.post("/controls/restart", data={"csrf": csrf})
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    req = release.read_request(client.fx.cfg.data_dir)
    assert req["action"] == "restart" and req["sha"] == client.fx.release and req["by"] == "human:admin"
    assert "restart_requested" in client.get("/audit").text
    r = client.post("/controls/restart", data={"csrf": csrf})            # already pending
    assert "already%20in%20progress" in r.headers["location"]
    assert client.get("/controls").text.count("disabled") >= 1


def test_restart_needs_csrf(client):
    login(client)
    write_status(client)
    assert client.post("/controls/restart", data={"csrf": "nope"}).status_code == 403
    assert release.read_request(client.fx.cfg.data_dir) is None


def test_controls_warns_about_interrupted_work(client):
    login(client)
    write_status(client)
    store = client.fx.stores["project"]
    from factory.core.models import Status, ORCHESTRATOR
    i = store.create(title="T", body="b", actor="human:admin", status=Status.ACCEPTED)
    store.transition(i.id, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    page = client.get("/controls").text
    assert "1 run(s) in progress will be interrupted" in page and "marked blocked" in page and "retried" not in page


def test_banner_only_for_signed_in_users(client):
    assert "deploy-banner" not in client.get("/login").text
    login(client)
    page = client.get("/").text
    assert 'id="deploy-banner"' in page and '<script src="/static/deploy.js"' in page
    js = client.get("/static/deploy.js").text
    assert "/deploy/status" in js and "Restart requested" in js


def issue_in_review(store):
    from factory.core.models import Status
    store.create(title="T", body="b", actor="human:admin", status=Status.ACCEPTED)
    store.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    store.transition("0001", Status.IN_REVIEW, actor="orchestrator")


def merge_as_factory(client, monkeypatch):
    login(client)
    client.fx.cfg.targets["project"].is_factory = True
    issue_in_review(client.fx.stores["project"])
    monkeypatch.setattr(views, "merge_issue", lambda *a, **k: "a" * 40)
    csrf = token(client.get("/").text)
    return client.post("/issues/project/0001/merge", data={"csrf": csrf, "sha": "x"})


def test_factory_merge_says_it_is_redeploying(client, monkeypatch):
    write_status(client)
    r = merge_as_factory(client, monkeypatch)
    assert r.status_code == 303 and "msg=Merged" in r.headers["location"] and "redeploying" in r.headers["location"]
    assert "deploy_requested" in client.get("/audit").text


def test_factory_merge_warns_when_no_supervisor_is_running(client, monkeypatch):
    r = merge_as_factory(client, monkeypatch)
    assert "err=Merged" in r.headers["location"] and "No%20supervisor" in r.headers["location"]


def test_merge_requests_a_deploy_only_when_enabled(client, monkeypatch):
    fx = client.fx
    fx.cfg.targets["project"].is_factory = True
    monkeypatch.setattr(merge, "_merge", lambda *a: "a" * 40)
    fx.cfg.deploy.enabled = False
    assert merge.merge_issue(fx, "project", "0001", "x", "human:admin") == "a" * 40
    assert release.read_request(fx.cfg.data_dir) is None
    fx.cfg.deploy.enabled = True
    merge.merge_issue(fx, "project", "0001", "x", "human:admin")
    assert release.read_request(fx.cfg.data_dir)["sha"] == "a" * 40


def test_factory_merge_with_deploys_off(client, monkeypatch):
    client.fx.cfg.deploy.enabled = False
    write_status(client)
    r = merge_as_factory(client, monkeypatch)
    assert "msg=Merged" in r.headers["location"] and "Deploys%20are%20off" in r.headers["location"]
    assert "redeploying" not in r.headers["location"] and "deploy_requested" not in client.get("/audit").text
    page = client.get("/controls").text
    assert "Deploys are off" in page and "disabled" not in page.split("Restart the factory")[0][-200:]


def test_project_merge_does_not_mention_deploys(client, monkeypatch):
    login(client)
    issue_in_review(client.fx.stores["project"])
    monkeypatch.setattr(views, "merge_issue", lambda *a, **k: "a" * 40)
    r = client.post("/issues/project/0001/merge", data={"csrf": token(client.get("/").text), "sha": "x"})
    assert "msg=Merged" in r.headers["location"] and "redeploy" not in r.headers["location"]


def test_a_request_that_turns_unreadable_does_not_stay_queued(sup, monkeypatch):
    sup.request.parent.mkdir(parents=True, exist_ok=True)
    sup.request.write_text("garbage")                                   # replaced between the early read and the claim
    monkeypatch.setattr(supervisor, "read_request", lambda d: {"action": "deploy", "sha": "abc"})
    monkeypatch.setattr(sup, "deploy", lambda sha: pytest.fail("must not deploy"))
    sup.handle_request()
    assert sup.history == ["queued", "idle"] and not release.deploy_state(sup.cfg.data_dir)["active"]
