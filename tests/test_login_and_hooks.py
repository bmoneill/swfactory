"""Parallel sign-in attempts, and hooks that leave a process behind."""
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from factory.core.db import Db
from factory.core.events import EventBus, HookConfig
from factory.web.auth import RateLimiter, TooManyCodes
from tests.test_web import make_client


def test_take_and_release():
    r = RateLimiter(max_failures=2)
    assert r.take("k") and r.take("k") and not r.take("k") and r.blocked("k")
    r.release("k")
    assert r.take("k") and not r.take("k")
    r.release("other")  # nothing taken: nothing happens



def test_parallel_guesses_do_not_pass_the_limit(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    auth = client.app.state.auth
    checked, lock = [], threading.Lock()

    def slow_check(username, password):
        with lock:
            checked.append(password)
        time.sleep(0.5)  # as argon2 does, only longer: every request arrives while the first ones are still checked
        return None
    monkeypatch.setattr(auth, "check_password", slow_check)
    with client:  # one event loop for all requests, as in the server
        token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)

        def guess(n):
            return client.post("/login", data={"username": "admin", "password": f"guess{n}", "csrf": token}).status_code
        with ThreadPoolExecutor(20) as ex:
            codes = list(ex.map(guess, range(20)))
    assert len(checked) == auth.limiter.max and codes.count(429) == 20 - auth.limiter.max


def codes_sent(auth, monkeypatch, request, step):
    """Run `request` 20 times in parallel, each pausing at `users.<step>`, and return how the calls ended and how
    many codes were mailed."""
    sent, real = [], getattr(auth.users, step)

    def slow(*a):
        time.sleep(0.3)  # every request has asked for quota before the first one gets further
        return real(*a)
    monkeypatch.setattr(auth.users, step, slow)
    monkeypatch.setattr(auth.mailer, "send", lambda *a: sent.append(a))

    def call(_):
        try:
            return request()
        except TooManyCodes:
            return "refused"
    with ThreadPoolExecutor(20) as ex:
        return list(ex.map(call, range(20))), len(sent)


@pytest.fixture
def auth_user(tmp_path):
    auth = make_client(tmp_path).app.state.auth
    user = auth.users.by_name("admin")
    auth.users.set_email(user.id, "admin@example.com")
    return auth, auth.users.get(user.id)


def test_parallel_sign_ins_do_not_pass_the_code_quota(auth_user, monkeypatch):
    auth, user = auth_user
    results, sent = codes_sent(auth, monkeypatch, lambda: auth.begin_login(user), "new_challenge")
    assert sent == auth.mail_limiter.max and results.count("refused") == 20 - auth.mail_limiter.max


def test_a_resend_that_sends_nothing_uses_no_quota(auth_user, monkeypatch):
    auth, user = auth_user
    cid, _ = auth.users.new_challenge(user.id, 600)  # just sent, so a resend is refused for a minute
    for _ in range(auth.mail_limiter.max * 2):
        assert auth.resend_code(cid) is False
    assert not auth.mail_limiter.blocked(f"u{user.id}")


def script(tmp_path, body):
    p = tmp_path / "hook.sh"
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return str(p)


# a child in a session of its own, which killing the hook's process group does not reach, holding the hook's stderr
DETACH = (f"{sys.executable} -c 'import subprocess; p = subprocess.Popen([\"sleep\", \"30\"], start_new_session=True);"
          " print(p.pid)' > PIDFILE")


@pytest.mark.parametrize("then,timeout,status", [("exit 0", 20, "ok"), ("echo oops >&2; exit 3", 20, "failed"),
                                                 ("exec sleep 30", 2, "timeout")])
def test_a_detached_child_does_not_hold_deliveries_up(tmp_path, then, timeout, status):
    pidfile = tmp_path / "pid"
    command = script(tmp_path, DETACH.replace("PIDFILE", str(pidfile)) + "\n" + then)
    db = Db(":memory:")
    hook = HookConfig(name="h", on=["attention"], command=[command], timeout_seconds=timeout)
    start = time.monotonic()
    try:
        assert EventBus([], db).deliver(hook, {"event": "test"}) == status
        assert time.monotonic() - start < 15
        if status == "failed":
            assert "oops" in db.list_hook_deliveries()[0]["detail"]
    finally:
        os.kill(int(pidfile.read_text()), 9)
