"""Running commands: bounded output, timeouts and clean-up."""
import os
import re
import shlex
import subprocess
import time

import pytest

from factory.core.config import SandboxConfig
from factory.sandbox import process
from factory.sandbox.docker import DockerSandbox
from factory.sandbox.local import LocalSandbox
from factory.sandbox.process import BoundedOutput


def _alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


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
    (d / "docker").write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n'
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
