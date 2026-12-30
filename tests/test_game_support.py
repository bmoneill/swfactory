"""Support for building desktop apps and games: per-target sandboxes, images for agents, builds and artifacts."""
import base64
import json
import re
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from factory.agents.loop import run_agent
from factory.agents.tools import MAX_IMAGE_BYTES, MAX_IMAGES_PER_RUN, ToolContext, execute
from factory.core.config import from_dict
from factory.core.models import Status, human
from factory.llm.providers.anthropic import AnthropicClient
from factory.llm.providers.fake import FakeLLM, call
from factory.llm.providers.openai import OpenAIClient
from factory.llm.types import ImageBlock, Message, ToolCall, ToolResult
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.sandbox.base import ExecResult
from factory.sandbox.docker import DockerSandbox
from factory.sandbox.local import LocalSandbox
from factory.smoke import _register_scripts, _seed
from factory.vcs.git import git
from factory.web.app import create_app
from factory.web.auth import hash_password

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def cfg_with(tmp_path, **over):
    raw = {"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
           "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}}
    for k, v in over.items():
        raw[k] = {**raw.get(k, {}), **v} if isinstance(v, dict) and k != "targets" else v
    return from_dict(raw, base_dir=tmp_path)


# ------------------------------------------------------------------ config
def test_target_sandbox_overrides_global(tmp_path):
    cfg = from_dict({
        "sandbox": {"kind": "docker", "image": "python:3.12-slim", "env": {"A": "1"}},
        "targets": {
            "factory": {"code_repo": "c1", "issues_repo": "i1"},
            "game": {"code_repo": "c2", "issues_repo": "i2",
                     "sandbox": {"image": "game-ci:latest", "timeout": 1800, "env": {"SDL_VIDEODRIVER": "dummy"}}},
        }}, base_dir=tmp_path)
    assert cfg.sandbox_for("factory").image == "python:3.12-slim"
    g = cfg.sandbox_for("game")
    assert g.image == "game-ci:latest" and g.timeout == 1800 and g.network == "none"
    assert g.env == {"A": "1", "SDL_VIDEODRIVER": "dummy"}          # a target's env adds to the global env
    assert cfg.sandbox_for("factory").env == {"A": "1"}
    assert cfg.sandbox_for(None).image == "python:3.12-slim"


@pytest.mark.parametrize("env", [{"API_KEY": "x"}, {"GITHUB_TOKEN": "x"}, {"db_password": "x"}, {"1BAD": "x"},
                                 {"A B": "x"}, {"OK": 3}])
def test_sandbox_env_refuses_secrets_and_junk(tmp_path, env):
    with pytest.raises(ValueError):
        from_dict({"sandbox": {"env": env}, "targets": {"p": {"code_repo": "c", "issues_repo": "i"}}}, tmp_path)
    with pytest.raises(ValueError):
        from_dict({"targets": {"p": {"code_repo": "c", "issues_repo": "i", "sandbox": {"env": env}}}}, tmp_path)


def test_unknown_target_sandbox_key_and_bad_artifact_pattern(tmp_path):
    with pytest.raises(ValueError, match="unknown"):
        from_dict({"targets": {"p": {"code_repo": "c", "issues_repo": "i", "sandbox": {"imagee": "x"}}}}, tmp_path)
    for bad in ("/etc/passwd", "../x", "a/../../x"):
        with pytest.raises(ValueError, match="artifacts"):
            from_dict({"targets": {"p": {"code_repo": "c", "issues_repo": "i", "artifacts": [bad]}}}, tmp_path)


def test_docker_command_uses_target_image_and_only_configured_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    cfg = from_dict({"targets": {"game": {"code_repo": "c", "issues_repo": "i", "sandbox": {
        "kind": "docker", "image": "game-ci:1", "env": {"SDL_VIDEODRIVER": "dummy"}}}}}, tmp_path)
    seen = {}

    def fake_run(cmd, timeout, kill, **popen):
        seen["cmd"] = cmd
        return ExecResult(0, "ok")
    monkeypatch.setattr("factory.sandbox.docker.run_bounded", fake_run)
    DockerSandbox(tmp_path, cfg.sandbox_for("game")).run("true")
    cmd = seen["cmd"]
    assert "game-ci:1" in cmd and "SDL_VIDEODRIVER=dummy" in cmd and "--network" in cmd
    assert cmd[cmd.index("--network") + 1] == "none"
    assert "sk-secret" not in " ".join(cmd)


# ------------------------------------------------------------------ images
@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    return w


def ctx_for(ws):
    return ToolContext(fx=None, target="t", role="implement", run_id="r", actor="agent:implement:r",
                       sandbox=LocalSandbox(ws))


def test_view_image_returns_image_and_details(ws):
    (ws / "shot.png").write_bytes(PNG)
    ctx = ctx_for(ws)
    out, err = execute("view_image", {"path": "shot.png"}, ctx, ["view_image"])
    assert not err and "image/png" in out and "1x1" in out
    [img] = ctx.take_images()
    assert img.media_type == "image/png" and base64.b64decode(img.data) == PNG
    assert ctx.take_images() == []


def test_view_image_rejects_bad_inputs(ws, tmp_path):
    ctx = ctx_for(ws)
    (ws / "fake.png").write_text("<html>not an image</html>")
    (ws / "big.png").write_bytes(PNG + b"0" * MAX_IMAGE_BYTES)
    (tmp_path / "secret.png").write_bytes(PNG)
    (ws / "link.png").symlink_to(tmp_path / "secret.png")
    for path, why in (("fake.png", "not a png"), ("big.png", "limit"), ("link.png", "escapes"),
                      ("../secret.png", "escapes"), ("missing.png", "not a file")):
        out, err = execute("view_image", {"path": path}, ctx, ["view_image"])
        assert err and why in out, (path, out)
    assert ctx.images == []


def test_view_image_per_run_limit(ws):
    (ws / "a.png").write_bytes(PNG)
    ctx = ctx_for(ws)
    for _ in range(MAX_IMAGES_PER_RUN):
        assert not execute("view_image", {"path": "a.png"}, ctx, ["view_image"])[1]
    out, err = execute("view_image", {"path": "a.png"}, ctx, ["view_image"])
    assert err and "limit" in out


def test_loop_delivers_images_to_model_but_not_to_run_records(ws):
    (ws / "a.png").write_bytes(PNG)
    llm = FakeLLM([call("view_image", path="a.png"), call("finish", summary="ok")])
    rec = []
    res = run_agent(llm=llm, system="s", user_message="u", allowed=["view_image", "finish"], ctx=ctx_for(ws),
                    max_steps=5, record=lambda k, p: rec.append((k, p)))
    assert res.stop_reason == "finish"
    tool_msg = llm.calls[1]["messages"][-1]
    assert tool_msg.role == "tool" and tool_msg.content[0].images[0].media_type == "image/png"
    assert base64.b64encode(PNG).decode() not in json.dumps(rec)
    assert "bytes" in json.dumps(rec)


def _image_result():
    return Message("tool", [ToolResult("t0", "showing a.png", images=[ImageBlock("image/png", "QUJD")])])


def test_anthropic_sends_images_inside_tool_result():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                         "usage": {"input_tokens": 1, "output_tokens": 1}})
    c = AnthropicClient("claude-sonnet-5-5", "k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    c.complete(system="s", messages=[Message.user("q"), Message("assistant", [ToolCall("t0", "view_image", {})]),
                                     _image_result()])
    block = seen["body"]["messages"][-1]["content"][0]
    assert block["type"] == "tool_result"
    assert [b["type"] for b in block["content"]] == ["text", "image"]
    assert block["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "QUJD"}


def test_openai_sends_images_in_a_user_message_after_tool_results():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    c = OpenAIClient("gpt-x", "k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    c.complete(system="s", messages=[Message.user("q"), Message("assistant", [ToolCall("t0", "view_image", {})]),
                                     _image_result()])
    msgs = seen["body"]["messages"]
    assert msgs[-2]["role"] == "tool" and msgs[-2]["content"] == "showing a.png"
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"][1]["image_url"]["url"] == "data:image/png;base64,QUJD"


def test_budget_estimate_does_not_count_image_bytes_as_text():
    big = Message("tool", [ToolResult("t0", "x", images=[ImageBlock("image/png", "A" * 4_000_000)])])
    msgs = [Message.user("q"), Message("assistant", [ToolCall("t0", "v", {})]), big]
    for c in (AnthropicClient("claude-sonnet-5-5", "k"), OpenAIClient("gpt-x", "k")):
        u = c.estimate(system="s", messages=msgs)
        assert u.prompt_tokens < 10_000, type(c).__name__


# ------------------------------------------------------------------ build + artifacts pipeline
GEN = """\
import os, pathlib
p = pathlib.Path("shots"); p.mkdir(exist_ok=True)
(p / "a.png").write_bytes(bytes.fromhex("89504e470d0a1a0a") + b"0" * 16)
if (p / "link.png").is_symlink():
    (p / "link.png").unlink()
os.symlink("/etc/passwd", p / "link.png")
"""


@pytest.fixture
def game(tmp_path):
    """A project whose tests produce screenshots, and whose build produces a binary."""
    _register_scripts()
    (tmp_path / "gen.py").write_text(GEN)
    repos, py = tmp_path / "repos", sys.executable

    def make(build_cmd, **target):
        cfg = from_dict({
            "server": {"data_dir": str(tmp_path / f"d{abs(hash(build_cmd))}"), "admin_password_hash": hash_password("pw")},
            "auth": {"two_factor": "off"},
            "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
            "sandbox": {"kind": "local"}, "orchestrator": {"max_attempts": 1, "max_steps": 20},
            "targets": {"project": {
                "code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git"),
                "test_cmd": f"{py} -m unittest discover -q && {py} {tmp_path / 'gen.py'}",
                "build_cmd": build_cmd, "artifacts": ["shots/*.png", "dist/*"], **target}}}, base_dir=tmp_path)
        bootstrap_repos(cfg)
        if not git("branch", cwd=repos / "p.git").strip():
            _seed(repos / "p.git", tmp_path)
            wd = tmp_path / "seed-p.git"      # like a real game repo, ignore generated output
            (wd / ".gitignore").write_text("shots/\ndist/\n")
            git("add", "-A", cwd=wd)
            git("commit", "-q", "-m", "ignore build output", cwd=wd)
            git("push", "-q", "origin", "main", cwd=wd)
        fx = Factory(cfg)
        fx.stores["project"].create(title="Add subtract", body="x", actor=human("t"), status=Status.ACCEPTED)
        Scheduler(fx).run_until_idle()
        return fx, repos
    return make


def test_build_runs_after_tests_and_artifacts_are_kept(game):
    fx, repos = game("mkdir -p dist && echo built > dist/game.bin")
    issue = fx.stores["project"].get("0001")
    assert issue.status == Status.IN_REVIEW, [c.body for c in issue.comments] + [r["test_output"] for r in fx.db.list_runs()]
    run = next(r for r in fx.db.list_runs(role="implement") if r["head_sha"] == issue.head_sha)
    assert "mkdir -p dist" in run["test_output"] and "exit 0" in run["test_output"]
    paths = {a["path"] for a in fx.db.list_artifacts(run["id"])}
    assert paths == {"shots/a.png", "dist/game.bin"}                    # the symlink to /etc/passwd is skipped
    kept = fx.cfg.data_dir / "artifacts" / run["id"]
    assert (kept / "dist" / "game.bin").read_text() == "built\n"
    a = next(a for a in fx.db.list_artifacts(run["id"]) if a["path"] == "dist/game.bin")
    assert a["size"] == 6 and len(a["sha256"]) == 64
    pushed = git("ls-tree", "-r", "--name-only", issue.branch, cwd=repos / "p.git").split()
    assert "dist/game.bin" not in pushed and not any(p.startswith("shots/") for p in pushed)


def test_failing_build_is_reported_and_blocks_review(game):
    fx, _ = game("echo compiling; echo 'link error' >&2; exit 3")
    issue = fx.stores["project"].get("0001")
    assert issue.status == Status.BLOCKED
    assert fx.db.list_artifacts(fx.db.list_runs(role="implement")[0]["id"]) == []
    run = fx.db.list_runs(role="implement")[0]
    assert "link error" in run["test_output"] and "exit 3" in run["test_output"]


def test_artifact_size_limit_skips_and_notes(game):
    fx, _ = game("mkdir -p dist && head -c 3000000 /dev/zero > dist/big.bin", artifact_max_mb=1)
    run = fx.db.list_runs(role="implement")[0]
    assert {a["path"] for a in fx.db.list_artifacts(run["id"])} == {"shots/a.png"}
    assert "dist/big.bin" in run["test_output"] and "limit" in run["test_output"]


# ------------------------------------------------------------------ web
def _token(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def _login(c):
    r = c.post("/login", data={"username": "admin", "password": "pw", "csrf": _token(c.get("/login").text)})
    assert r.headers["location"] == "/"


def test_review_page_shows_artifacts_and_serves_them_safely(game):
    fx, _ = game("mkdir -p dist && echo '<script>alert(1)</script>' > dist/page.html")
    c = TestClient(create_app(fx), follow_redirects=False)
    run = next(r for r in fx.db.list_runs(role="implement"))
    url = f"/runs/{run['id']}/artifacts"
    assert c.get(f"{url}/shots/a.png").headers["location"] == "/login"        # login required
    _login(c)

    page = c.get("/issues/project/0001/review").text
    assert f'<img src="{url}/shots/a.png"' in page and "dist/page.html" in page

    img = c.get(f"{url}/shots/a.png")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    assert img.headers["content-disposition"].startswith("inline")
    assert img.headers["x-content-type-options"] == "nosniff"

    html = c.get(f"{url}/dist/page.html")                       # untrusted file on the admin origin
    assert html.status_code == 200 and html.headers["content-type"] == "application/octet-stream"
    assert html.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in html.headers["content-security-policy"]

    for bad in ("shots/missing.png", "..%2f..%2fsecret_key", "%2e%2e/secret_key", "dist/../../secret_key"):
        assert c.get(f"{url}/{bad}").status_code == 404, bad
    assert c.get("/runs/r_nope/artifacts/shots/a.png").status_code == 404
