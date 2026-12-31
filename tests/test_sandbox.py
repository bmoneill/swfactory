"""Running commands: bounded output, timeouts and clean-up, and the shipped images and example test commands.

The last section needs Docker and the images built (see factory.toml.example); CI sets FACTORY_TEST_DOCKER=1."""
import os
import re
import shlex
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

import pytest

from factory.core.config import SandboxConfig, load_config
from factory.sandbox import docker as docker_sandbox
from factory.sandbox import process
from factory.sandbox.docker import DockerSandbox, make_sandbox
from factory.sandbox.local import LocalSandbox
from factory.sandbox.process import BoundedOutput
from factory.smoke import run_smoke
from factory.vcs.git import git, init_bare
from factory.vcs.worktree import CodeRepo

ROOT = Path(__file__).parent.parent
EXAMPLE = ROOT / "factory.toml.example"


def _alive(pid: int) -> bool:
    """Running, and not a zombie: in a container nothing may reap those. The sandbox image has no `ps`."""
    if Path("/proc/self/stat").exists():
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].strip()
        except (FileNotFoundError, ProcessLookupError):
            return False
    else:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_gone(pid: int) -> bool:
    for _ in range(50):
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


# ------------------------------------------------------------------ output
def test_output_keeps_head_and_tail_and_counts_the_rest():
    out = BoundedOutput(keep=10)
    for i in range(1000):
        out.add(b"%04d" % i)
        assert len(out.head) + len(out.tail) <= 40
    assert out.text() == "0000000100\n...[3980 bytes omitted]...\n9709980999"


def test_output_decodes_characters_split_between_reads_and_at_the_cuts():
    out = BoundedOutput(keep=100)
    for b in "a€b\r\n".encode():
        out.add(bytes([b]))
    assert out.text() == "a€b\n"
    out = BoundedOutput(keep=4)      # both cuts fall inside a three-byte character
    out.add("€€€€".encode())
    assert out.text() == "€\n...[4 bytes omitted]...\n€"


def test_command_output_that_is_not_utf8_is_replaced(tmp_path):
    r = LocalSandbox(tmp_path).run(r"printf 'caf\351 \377 ok'; echo err >&2; exit 3")
    assert r.exit_code == 3 and r.output == "caf\ufffd \ufffd okerr\n"


def test_runaway_output_is_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(process, "OUTPUT_LIMIT", 3_000_000)
    r = LocalSandbox(tmp_path).run("echo $$ > pid; echo first; yes", timeout=60)
    assert r.exit_code == 137 and not r.timed_out
    assert r.output.startswith("first\n") and "bytes omitted" in r.output
    assert r.output.endswith("[killed: the command printed more than 3000000 bytes]")
    assert len(r.output) < 3 * process.KEEP
    assert _wait_gone(int((tmp_path / "pid").read_text()))


# ------------------------------------------------------------------ timeouts and leftovers
def test_timeout_keeps_partial_output_and_kills_the_process_group(tmp_path):
    r = LocalSandbox(tmp_path).run("echo begun; sleep 60 & echo $! > pid; wait", timeout=1)
    assert (r.exit_code, r.output, r.timed_out) == (124, "begun\n\n[timed out]", True)
    assert _wait_gone(int((tmp_path / "pid").read_text()))


def test_background_process_holding_the_output_does_not_delay_the_result(tmp_path):
    t = time.monotonic()
    r = LocalSandbox(tmp_path).run("sleep 60 & echo $! > pid; echo done; exit 4", timeout=50)
    assert (r.exit_code, r.output, r.timed_out) == (4, "done\n", False)
    assert time.monotonic() - t < 30
    assert _wait_gone(int((tmp_path / "pid").read_text()))


def test_timeout_applies_after_the_output_is_closed(tmp_path):
    r = LocalSandbox(tmp_path).run("echo hi; exec >&- 2>&-; exec sleep 60", timeout=1)
    assert r.exit_code == 124 and r.timed_out and r.output.startswith("hi\n")


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """A `docker` that logs its arguments and runs the container's command on the host."""
    d = tmp_path / "bin"
    d.mkdir()
    log = tmp_path / "docker.log"
    (d / "docker").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(log))}\n'
                              'test "$1" = run || exit 0\nfor c; do :; done\nexec sh -c "$c"\n')
    (d / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ['PATH']}")
    return lambda: log.read_text().splitlines()


@pytest.mark.parametrize("command,code,ending", [("echo begun; exec sleep 60", 124, "[timed out]"),
                                                 ("echo begun; exec yes", 137, "bytes]")])
def test_docker_container_is_killed_by_name(tmp_path, monkeypatch, fake_docker, command, code, ending):
    monkeypatch.setattr(process, "OUTPUT_LIMIT", 1_000_000)
    r = DockerSandbox(tmp_path, SandboxConfig()).run(command, timeout=2 if code == 124 else 60)
    assert r.exit_code == code and r.output.startswith("begun\n") and r.output.endswith(ending)
    run, kill = fake_docker()
    assert kill == "kill " + re.search(r"--name (factory-\w+)", run).group(1)


def test_docker_container_that_finishes_is_not_killed(tmp_path, fake_docker):
    r = DockerSandbox(tmp_path, SandboxConfig()).run(r"printf '\377 out'; exit 5")
    assert (r.exit_code, r.output) == (5, "\ufffd out")
    assert len(fake_docker()) == 1


# ------------------------------------------------------------------ containers that outlive the factory
def test_container_has_a_workspace_label_and_a_time_limit_of_its_own(tmp_path, fake_docker):
    DockerSandbox(tmp_path, SandboxConfig()).run("true", timeout=100)
    run = fake_docker()[0]
    assert f"--label factory.workspace={tmp_path.resolve()}" in run
    assert f"sh {100 + docker_sandbox.GRACE_SECONDS} true" in run


@pytest.mark.skipif(not shutil.which("timeout"), reason="needs the `timeout` command")
def test_the_time_limit_inside_the_container_stops_the_command():
    # `exec`, because out here some `timeout`s kill the command's shell and leave what it started running. In the
    # container that does not matter: the wrapper's exit ends every process there.
    t = time.monotonic()
    r = subprocess.run(["sh", "-c", docker_sandbox.TIME_LIMITED, "sh", "1", "exec sleep 60"], capture_output=True)
    assert r.returncode != 0 and time.monotonic() - t < 30
    r = subprocess.run(["sh", "-c", docker_sandbox.TIME_LIMITED, "sh", "60", "exit 7"], capture_output=True)
    assert r.returncode == 7


def test_leftover_containers_of_these_workspaces_are_removed(monkeypatch, tmp_path):
    calls = []

    def fake(*args):
        calls.append(args)
        return f"aaa\t{tmp_path}/work/p/1\nbbb\t/another/factory/work/p/2\n"
    monkeypatch.setattr(docker_sandbox, "_docker", fake)
    docker_sandbox.remove_leftovers(tmp_path / "work")
    assert calls[1] == ("rm", "-f", "aaa") and "label=factory.workspace" in calls[0]


def test_a_missing_docker_does_not_stop_the_start(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    docker_sandbox.remove_leftovers(tmp_path)


# ------------------------------------------------------------------ the shipped example
def test_example_needs_no_network_and_says_how_to_build_its_images():
    cfg, text = load_config(EXAMPLE), EXAMPLE.read_text()
    for name, t in cfg.targets.items():
        s = cfg.sandbox_for(name)
        assert s.kind == "docker" and s.network == "none"
        assert "install" not in t.test_cmd, f"{name}: test_cmd cannot install anything without a network"
        dockerfile = re.search(rf"docker build -t {re.escape(s.image)} -f (\S+) \.", text).group(1)
        assert (ROOT / dockerfile).is_file()


def test_example_protects_the_code_that_enforces_the_gates():
    paths = load_config(EXAMPLE).targets["factory"].protected_paths
    for p in paths:
        assert (ROOT / p).exists(), p
    for p in ("core/statemachine.py", "core/models.py", "core/config.py", "issues/store.py", "orchestrator/merge.py",
              "vcs/", "web/app.py", "web/auth.py", "web/routes/", "sandbox/"):
        assert f"src/factory/{p}" in paths
    toml = re.search(r"```toml\n(\[targets\.project\].*?)```", (ROOT / "DESIGN.md").read_text(), re.S).group(1)
    assert tomllib.loads(toml)["targets"]["factory"]["protected_paths"] == paths


# ------------------------------------------------------------------ real containers
docker = pytest.mark.skipif(os.environ.get("FACTORY_TEST_DOCKER") != "1", reason="needs Docker and the sandbox images")


@docker
def test_real_container_is_isolated_and_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    sb = make_sandbox(load_config(EXAMPLE).sandbox, tmp_path)
    r = sb.run("env; id -u; echo err >&2; touch made; python -c 'import socket; "
               "socket.create_connection((\"1.1.1.1\", 53), 5)'")
    assert r.exit_code == 1 and "unreachable" in r.output, r.output
    assert "sk-secret" not in r.output and "err\n" in r.output and f"\n{os.getuid()}\n" in r.output
    assert (tmp_path / "made").stat().st_uid == os.getuid()

    r = sb.run("echo begun; sleep 300", timeout=5)
    assert (r.exit_code, r.output, r.timed_out) == (124, "begun\n\n[timed out]", True)
    monkeypatch.setattr(process, "OUTPUT_LIMIT", 3_000_000)
    r = sb.run("yes", timeout=120)
    assert r.exit_code == 137 and not r.timed_out
    for _ in range(50):  # --rm finishes shortly after the kill
        left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=factory-"], capture_output=True, text=True).stdout
        if not left:
            break
        time.sleep(0.2)
    assert not left


@docker
def test_real_container_ends_itself_and_can_be_removed_after_its_factory(tmp_path, monkeypatch):
    """Without the factory that started it: only `docker` itself is run here."""
    sb = make_sandbox(load_config(EXAMPLE).sandbox, tmp_path)
    argv = []
    monkeypatch.setattr(docker_sandbox, "run_bounded", lambda cmd, *a: argv.extend(cmd))
    monkeypatch.setattr(docker_sandbox, "GRACE_SECONDS", 0)
    sb.run("sleep 300", timeout=3)
    t = time.monotonic()
    subprocess.run(argv, capture_output=True, timeout=120)
    assert time.monotonic() - t < 60

    detached = [*argv[:2], "-d", *argv[2:-2], "300", "sleep 300"]
    cid = subprocess.run(detached, capture_output=True, text=True, check=True).stdout.strip()
    docker_sandbox.remove_leftovers(tmp_path)
    assert subprocess.run(["docker", "inspect", cid], capture_output=True).returncode != 0


@docker
def test_smoke_flow_in_docker_with_the_example_project_target(tmp_path):
    cfg = load_config(EXAMPLE)
    assert run_smoke(tmp_path, sandbox=vars(cfg.sandbox_for("project")), test_cmd=cfg.targets["project"].test_cmd)["merged_sha"]


@docker
def test_example_factory_test_cmd_passes_on_a_fresh_worktree(tmp_path):
    cfg = load_config(EXAMPLE)
    init_bare(tmp_path / "factory.git")
    git("push", "-q", str(tmp_path / "factory.git"), "HEAD:refs/heads/main", cwd=ROOT)
    repo = CodeRepo(tmp_path / "clone", str(tmp_path / "factory.git"), "main", tmp_path / "work")
    repo.sync()
    with repo.worktree() as wt:
        r = make_sandbox(cfg.sandbox_for("factory"), wt).run(cfg.targets["factory"].test_cmd)
    assert r.exit_code == 0 and "SMOKE OK" in r.output, r.output[-6000:]
