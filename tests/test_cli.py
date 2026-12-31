"""The command line and startup checks."""
import json
import os
import re
import shlex
import signal
import stat
import subprocess
from pathlib import Path

import pytest

from factory import cli
from factory.core.config import load_config
from factory.vcs.git import git, git_ok, init_bare

ROOT = Path(__file__).resolve().parent.parent


def write_config(d, extra="", targets=("project",)):
    d.mkdir(parents=True, exist_ok=True)
    (d / "factory.toml").write_text('[server]\ndata_dir = "d"\n[sandbox]\nkind = "local"\n' + extra + "".join(
        f'\n[targets.{t}]\ncode_repo = "repos/{t}.git"\nissues_repo = "repos/{t}-issues.git"\n' for t in targets))
    return str(d / "factory.toml")


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_ADMIN_PASSWORD_HASH", raising=False)
    path = write_config(tmp_path)
    return lambda *a: cli.main(["--config", path, *a])


def seed(bare, branch="main"):
    wd = bare.parent / f"wd-{bare.name}"
    git("init", "-q", str(wd))
    git("commit", "-q", "--allow-empty", "-m", "seed", cwd=wd)
    git("push", "-q", str(bare), f"HEAD:refs/heads/{branch}", cwd=wd)


def hook_toml(tmp_path, body):
    p = tmp_path / "hook.sh"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return f'\n[[hooks]]\nname = "h"\non = ["attention", "issue.comment"]\ncommand = ["{p}"]\n'


# ------------------------------------------------------------------ arguments
@pytest.mark.parametrize("args,needle", [
    (("issue", "create", "--target", "project"), "required: --title"),
    (("issue", "create", "--title", "t"), "required: --target"),
    (("issue", "show", "--target", "project"), "required: --id"),
    (("issue", "comment", "--target", "project", "--id", "0001"), "required: --body"),
    (("issue", "accept", "--target", "project", "--id", "0001"), "invalid choice"),
    (("user", "disable"), "required: name"),
    (("user", "create", "bob"), "required: --email"),
])
def test_wrong_arguments_print_usage(run, capsys, args, needle):
    with pytest.raises(SystemExit) as e:
        run(*args)
    err = capsys.readouterr().err
    assert e.value.code == 2 and err.startswith("usage: factory ") and needle in err


def test_expected_errors_are_one_line(run, tmp_path, capsys):
    def fails(code, *a):
        assert run(*a) == code
        err = capsys.readouterr().err
        assert err.startswith("error: ") and err.count("\n") == 1
        return err
    unknown = fails(2, "issue", "create", "--target", "nope", "--title", "t")
    assert "unknown target 'nope'; use one of: project" in unknown
    assert "unknown target" in fails(2, "issue", "list", "--target", "nope")
    assert "no such issue 0009 in project" in fails(1, "issue", "show", "--target", "project", "--id", "0009")
    assert "no such issue ../x" in fails(1, "issue", "comment", "--target", "project", "--id", "../x", "--body", "b")
    assert "--title" in fails(2, "issue", "create", "--target", "project", "--title", " ")
    (tmp_path / "factory.toml").write_text("[budgets]\n")
    assert "unknown config sections: ['budgets']" in fails(2, "issue", "list")
    (tmp_path / "factory.toml").write_text("not toml")
    assert "factory.toml: " in fails(2, "supervise")
    (tmp_path / "factory.toml").unlink()
    assert "no config file at" in fails(2, "release", "abc")


def test_git_errors_are_one_line_and_unexpected_errors_are_not_hidden(run, tmp_path, capsys, monkeypatch):
    assert run("issue", "create", "--target", "project", "--title", "t") == 0
    (tmp_path / "repos" / "project-issues.git").rename(tmp_path / "gone.git")
    from factory import runtime
    monkeypatch.setattr(runtime, "bootstrap_repos", lambda cfg: None)
    capsys.readouterr()
    assert run("issue", "comment", "--target", "project", "--id", "0001", "--body", "b") == 1
    err = capsys.readouterr().err
    assert err.startswith("error: git ") and err.count("\n") == 1

    def bug(cfg):
        raise KeyError("bug")
    monkeypatch.setattr(runtime, "bootstrap_repos", bug)
    with pytest.raises(KeyError):
        run("issue", "list")


def test_config_is_accepted_everywhere(tmp_path, capsys, monkeypatch):
    path = write_config(tmp_path / "conf")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FACTORY_CONFIG", raising=False)
    for args in (["--config", path, "issue", "list"], ["issue", "--config", path, "list"],
                 ["issue", "list", "--config", path], ["user", "list", "--config", path],
                 [f"--config={path}", "user", "list"]):
        assert cli.main(args) == 0, args
    for cmd in (["serve"], ["supervise"], ["smoke"], ["hash-password"], ["release", "abc"]):
        assert cli._parser().parse_args([*cmd, "--config", "x"]).config == "x"
        assert cli._parser().parse_args(["--config", "x", *cmd]).config == "x"
    assert cli._parser().parse_args(["serve"]).config == "factory.toml"


def test_options_before_the_action_still_work(run, capsys):
    assert run("issue", "--target", "project", "--title=Early", "create", "--body", "b") == 0
    assert run("issue", "--target", "project", "list") == 0
    assert "project/0001\tproposed\tEarly" in capsys.readouterr().out


def test_documented_commands_parse():
    pages = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    blocks = [b for p in pages for b in re.findall(r"^```bash\n(.*?)^```", p.read_text(), re.M | re.S)]
    seen = set()
    for line in re.findall(r"^factory (.*)$", "".join(blocks), re.M):
        args = cli._parser().parse_args(shlex.split(line, comments=True))
        seen.add((args.cmd, getattr(args, "action", None)))
    assert {("serve", None), ("issue", "create"), ("user", "set-password"), ("release", None)} <= seen


def test_help_and_version(capsys):
    for args, needle in ((["--help"], "run the web UI and the orchestrator"),
                         (["issue", "--help"], "file a proposed issue"),
                         (["user", "set-role", "--help"], "the user name"), (["--version"], "factory ")):
        with pytest.raises(SystemExit) as e:
            cli.main(args)
        assert e.value.code == 0 and needle in capsys.readouterr().out


def test_version_without_an_installed_distribution(capsys, monkeypatch):
    import importlib.metadata
    monkeypatch.setattr(importlib.metadata, "packages_distributions", dict)
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out == "factory (not installed)\n"


# ------------------------------------------------------------------ issues
def test_comment_and_edit(run, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("USER", "ben")
    at = ("--target", "project", "--id", "0001")
    run("issue", "create", "--target", "project", "--title", "Old", "--body", "text")
    assert run("issue", "comment", *at, "--body", "Only in Firefox.") == 0
    assert run("issue", "edit", *at, "--title", "New") == 0
    capsys.readouterr()
    run("issue", "show", *at)
    out = capsys.readouterr().out
    assert "0001 [proposed] New" in out and "text" in out and "--- comment by human:ben\nOnly in Firefox." in out
    assert run("issue", "edit", *at, "--title", "New") == 0 and "unchanged" in capsys.readouterr().out
    assert run("issue", "edit", *at) == 2 and run("issue", "edit", *at, "--title", "") == 2


def test_accepted_text_cannot_be_edited(run, tmp_path, capsys):
    from factory.core.models import Status
    from factory.issues.store import IssueStore
    at = ("--target", "project", "--id", "0001")
    run("issue", "create", "--target", "project", "--title", "t", "--body", "agreed")
    store = IssueStore(tmp_path / "d" / "issues" / "project", str(tmp_path / "repos" / "project-issues.git"), "project")
    store.transition("0001", Status.ACCEPTED, actor="human:ben")
    assert run("issue", "edit", *at, "--body", "something else") == 1
    assert "is accepted" in capsys.readouterr().err and store.get("0001").body == "agreed"


@pytest.mark.parametrize("write,args", [("create", ("--title", "t")), ("comment", ("--id", "0001", "--body", "b")),
                                        ("edit", ("--id", "0001", "--title", "New"))])
def test_a_write_the_store_refuses_is_one_line(run, capsys, monkeypatch, write, args):
    from factory.core.statemachine import TransitionError
    from factory.issues.store import IssueStore
    run("issue", "create", "--target", "project", "--title", "Old")
    capsys.readouterr()
    for error in (ValueError("the title cannot change"), TransitionError("the issue has changed")):
        def refuse(self, *a, error=error, **kw):
            raise error
        monkeypatch.setattr(IssueStore, write, refuse)
        assert run("issue", write, "--target", "project", *args) == 1
        assert capsys.readouterr().err == f"error: {error}\n"


def test_hooks_run_before_the_command_returns(tmp_path, monkeypatch):
    out = tmp_path / "out.jsonl"
    path = write_config(tmp_path, hook_toml(tmp_path, f"sleep 0.5; cat >> {out}; echo >> {out}"))
    assert cli.main(["--config", path, "issue", "create", "--target", "project", "--title", "t"]) == 0
    assert json.loads(out.read_text())["event"] == "issue.created"

    from factory.issues.store import IssueStore
    comment = IssueStore.comment

    def fails_after_the_change(self, *a, **kw):
        comment(self, *a, **kw)
        raise RuntimeError("late failure")
    monkeypatch.setattr(IssueStore, "comment", fails_after_the_change)
    with pytest.raises(RuntimeError):
        cli.main(["--config", path, "issue", "comment", "--target", "project", "--id", "0001", "--body", "b"])
    assert json.loads(out.read_text().splitlines()[1])["event"] == "issue.comment"


@pytest.mark.parametrize("sigterm", [False, True])
def test_serve_delivers_queued_hooks_when_it_stops(tmp_path, monkeypatch, sigterm):
    import uvicorn
    out = tmp_path / "out.jsonl"
    path = write_config(tmp_path, hook_toml(tmp_path, f"sleep 0.5; cat >> {out}"))
    init_bare(tmp_path / "repos" / "project.git")
    seed(tmp_path / "repos" / "project.git")

    def serve(app, **kw):
        app.state.fx.events.emit({"event": "budget.cap_hit", "target": "project"})
        if sigterm:
            os.kill(os.getpid(), signal.SIGTERM)

    def die(signum):  # the real one ends the process
        assert out.exists() and signal.getsignal(signum) == signal.SIG_DFL
        raise SystemExit(-signum)
    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setattr(cli.signal, "raise_signal", die)
    before = signal.getsignal(signal.SIGTERM)
    try:
        if sigterm:
            with pytest.raises(SystemExit):
                cli.main(["--config", path, "serve"])
        else:
            assert cli.main(["--config", path, "serve"]) == 0
    finally:
        signal.signal(signal.SIGTERM, before)
    assert json.loads(out.read_text())["event"] == "budget.cap_hit"


# ------------------------------------------------------------------ startup
def test_serve_lists_every_unseeded_repo_with_commands_that_work(tmp_path, capsys, monkeypatch):
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("must not start"))
    path = write_config(tmp_path, targets=("project", "factory"))
    assert cli.main(["--config", path, "serve"]) == 2
    err = capsys.readouterr().err
    assert "[targets.project]" in err and "[targets.factory]" in err and err.count("is empty") == 2

    # each kind of command, exactly as printed
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    code = tmp_path / "code"
    git("init", "-q", str(code))
    git("commit", "-q", "--allow-empty", "-m", "existing", cwd=code)
    push = next(l for l in err.splitlines() if l.startswith("    git push") and "project.git" in l)
    empty = next(l for l in err.splitlines() if l.startswith("    git init") and "factory.git" in l)
    subprocess.run(push, shell=True, check=True, cwd=code, env=env, capture_output=True)
    subprocess.run(empty, shell=True, check=True, cwd=tmp_path, env=env, capture_output=True)
    for t in ("project", "factory"):
        assert git_ok("rev-parse", "refs/heads/main", cwd=tmp_path / "repos" / f"{t}.git")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    before = signal.getsignal(signal.SIGTERM)
    assert cli.main(["--config", path, "serve"]) == 0
    signal.signal(signal.SIGTERM, before)


def test_wrong_main_branch_names_the_existing_one(tmp_path, capsys):
    path = write_config(tmp_path)
    init_bare(tmp_path / "repos" / "project.git")
    seed(tmp_path / "repos" / "project.git", "master")
    assert cli.main(["--config", path, "serve"]) == 2
    err = capsys.readouterr().err
    assert "has no branch 'main'" in err and 'main_branch = "master"' in err


def test_unreachable_remote_names_the_target(tmp_path, capsys):
    (tmp_path / "factory.toml").write_text(f"""
[targets.project]
code_repo = "file://{tmp_path}/missing.git"
issues_repo = "i.git"
""")
    assert cli.main(["--config", str(tmp_path / "factory.toml"), "issue", "list"]) == 1
    err = capsys.readouterr().err
    assert f"[targets.project] code_repo = file://{tmp_path}/missing.git" in err and "issues_repo" not in err


def test_works_from_a_directory_whose_git_link_is_broken(run, tmp_path, monkeypatch, capsys):
    """The sandbox mounts a worktree whose .git names a directory that only exists on the host."""
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / ".git").write_text("gitdir: /nonexistent/worktrees/x\n")
    monkeypatch.chdir(cwd)
    assert run("issue", "list") == 0, capsys.readouterr().err
    assert run("serve") == 2 and "project.git: is empty" in capsys.readouterr().err  # it could read the repo


def test_a_cloned_repo_is_not_contacted_at_startup(tmp_path):
    from factory.runtime import Factory, bootstrap_repos, check_remotes, unseeded_repos
    path = write_config(tmp_path)
    cfg = load_config(path)
    bootstrap_repos(cfg)
    seed(tmp_path / "repos" / "project.git")
    Factory(cfg)
    (tmp_path / "repos").rename(tmp_path / "offline")
    assert check_remotes(cfg) == "" and unseeded_repos(Factory(cfg)) == ""
