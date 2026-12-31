"""What an agent, or the text it is given, can do to the server: slow patterns, odd and huge files, huge issues."""
import io
import json
import os
import sys
import time
import types

import pytest

from factory.agents import search_worker, tools
from factory.agents.context import ContextBuilder, code_map, format_issue
from factory.agents.roles import retro
from factory.agents.tools import ToolContext, execute
from factory.core.config import TargetConfig
from factory.core.db import Db
from factory.core.models import Comment, Issue, Status
from factory.sandbox.local import LocalSandbox


@pytest.fixture
def ws(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    return d


@pytest.fixture
def run(ws):
    ctx = ToolContext(fx=None, target="t", role="implement", run_id="r", actor="agent:implement:r",
                      sandbox=LocalSandbox(ws))
    return lambda name, **a: execute(name, a, ctx, [name])


def test_a_search_that_backtracks_for_ever_is_stopped(ws, run, monkeypatch):
    monkeypatch.setattr(tools, "SEARCH_SECONDS", 1)
    (ws / "a.txt").write_text("a" * 60 + "!\n")
    start = time.monotonic()
    out, err = run("search", pattern="(a+)+$")
    assert err and "did not finish within 1 seconds" in out and time.monotonic() - start < 20


def test_an_invalid_search_pattern_is_reported(run):
    out, err = run("search", pattern="(")
    assert err and out.startswith("error: invalid pattern")


def test_writing_to_a_fifo_is_refused(ws, run):
    os.mkfifo(ws / "pipe")
    out, err = run("write_file", path="pipe", content="x")
    assert err and "not a regular file" in out


@pytest.mark.parametrize("old,new", [("two\nthree", "2\n3"), ("two\r\nthree", "2\r\n3"), ("two\nthree\n", "2\r\n3\n")])
def test_a_patch_keeps_crlf_line_endings(ws, run, old, new):
    (ws / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    assert run("apply_patch", path="a.txt", old_text=old, new_text=new) == ("patched a.txt", False)
    assert (ws / "a.txt").read_bytes() == b"one\r\n2\r\n3\r\n"


def test_a_one_line_patch_uses_the_files_line_ending_for_what_it_adds(ws, run):
    (ws / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    run("apply_patch", path="a.txt", old_text="one", new_text="1\n1b")
    assert (ws / "a.txt").read_bytes() == b"1\r\n1b\r\ntwo\r\n"


def test_a_patch_leaves_other_line_endings_of_a_mixed_file_alone(ws, run):
    (ws / "a.txt").write_bytes(b"a\nb\nc\r\nd\n")
    run("apply_patch", path="a.txt", old_text="a\nb", new_text="x\ny")
    assert (ws / "a.txt").read_bytes() == b"x\ny\nc\r\nd\n"


def test_large_files_are_not_loaded_whole(ws, run, monkeypatch):
    monkeypatch.setattr(tools, "MAX_FILE_BYTES", 100)
    (ws / "big.txt").write_text("".join(f"line {i}\n" for i in range(1, 101)) + "x" * 100_000 + "\nlast\n")
    out, err = run("read_file", path="big.txt")
    assert err and "with start and end" in out
    assert run("read_file", path="big.txt", start=3, end=4) == ("3\tline 3\n4\tline 4", False)
    assert run("read_file", path="big.txt", start=102) == ("102\tlast", False)
    out, err = run("apply_patch", path="big.txt", old_text="last", new_text="first")
    assert err and "too large" in out
    (ws / "small.txt").write_text("line 1\n")
    out, _ = run("search", pattern="line 1$")
    assert out == "small.txt:1:line 1\n[1 files over 100 bytes were not searched]"


class _Fx:
    def __init__(self, tmp_path):
        self.db = Db(":memory:")
        self.budget = types.SimpleNamespace(take_agent_issue=lambda: True)


@pytest.mark.parametrize("ids", [["x"], [1.5], "12", [10**30], [None]])
def test_bad_feedback_ids_file_nothing(tmp_path, store, ids):
    fx = _Fx(tmp_path)
    fx.stores = {"project": store}
    ctx = ToolContext(fx=fx, target="project", role="retro", run_id="r_1", actor="agent:retro:r_1")
    out, err = execute("create_issue", {"title": "t", "body": "b", "feedback_ids": ids}, ctx, ["create_issue"])
    assert err and "no issue was created" in out and store.list() == []


@pytest.mark.parametrize("word", ["a" * 200_000, "eyJ" + "A" * 5000 + "." + "B" * 5000 + ".sig",
                                  "d/" + "n" * 3000 + ".py", "../../etc/passwd"])
def test_long_words_in_an_issue_do_not_stall_or_break_the_context(ws, word):
    issue = Issue("0001", "p", "t", f"see {word} please", Status.ACCEPTED, "human:ben")
    start = time.monotonic()
    ContextBuilder(TargetConfig(name="p"), ws).build(issue)
    assert time.monotonic() - start < 5


def test_a_mentioned_file_is_still_found(ws):
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("")
    seen = []
    repo = types.SimpleNamespace(git_in=lambda root, *a, **kw: seen.append(a[-1]) or "abc change")
    issue = Issue("0001", "p", "Fix src/app.py.", "body", Status.ACCEPTED, "human:ben")
    ContextBuilder(TargetConfig(name="p"), ws, repo=repo).build(issue)
    assert seen == ["src/app.py"]


@pytest.mark.parametrize("source", ["x = " + "+".join(["1"] * 200_000), "x = " + "-" * 100_000 + "1",
                                    "x = " + "(" * 1000 + ")" * 1000], ids=["sum", "negations", "parentheses"])
def test_a_very_deep_expression_does_not_break_the_code_map(ws, source):
    (ws / "deep.py").write_text(source)
    (ws / "ok.py").write_text("def f(): pass\n")
    assert "ok.py: def f" in code_map(ws)[0]


def test_a_long_issue_keeps_what_a_human_said_last():
    comments = [Comment(1, "human:ben", "comment", "OLD HUMAN " + "h" * 3000),
                Comment(2, "agent:implement:r", "plan", "PLAN " + "p" * 3000),
                Comment(3, "human:ben", "decision", "NEWEST FEEDBACK"),
                Comment(4, "orchestrator", "summary", "SUMMARY " + "s" * 3000)]
    issue = Issue("0001", "p", "t", "BODY " + "b" * 3000, Status.ACCEPTED, "human:ben", comments=comments)
    assert format_issue(issue) == format_issue(issue, 100_000)
    text = format_issue(issue, 5000)
    assert len(text) <= 5000 and "NEWEST FEEDBACK" in text and "BODY" in text
    assert "PLAN" not in text and "older comments left out" in text
    huge = Issue("0001", "p", "t", "b", Status.ACCEPTED, "human:ben",
                 comments=[Comment(1, "human:ben", "comment", "START " + "h" * 9000)])
    text = format_issue(huge, 2000)
    assert len(text) <= 2000 and "START" in text and "cut to fit" in text


def test_the_latest_feedback_survives_in_a_built_context(ws):
    comments = [Comment(n, "agent:review:r", "review", "x" * 5000) for n in range(1, 13)]
    comments.append(Comment(13, "human:ben", "decision", "DO IT THIS WAY"))
    issue = Issue("0001", "p", "t", "body", Status.CHANGES_REQUESTED, "human:ben", comments=comments)
    ctx = ContextBuilder(TargetConfig(name="p"), ws).build(issue, extra_task="DIFF " + "d" * 100_000)
    assert "DO IT THIS WAY" in ctx.user_message and "DIFF" in ctx.user_message


def test_retro_sees_how_a_run_that_was_going_ended():
    db = Db(":memory:")
    fx = types.SimpleNamespace(db=db, stores={})
    rid = db.create_run(target="p", issue_id="1", role="implement", model="m")
    time.sleep(1.1)  # timestamps are whole seconds: the last retro looked after this run started
    db.kv_set("retro.last", retro.now())
    assert rid not in retro.gather(fx)[0]
    db.finish_run(rid, outcome="tests_failed")
    assert f"{rid} implement p/1 outcome=tests_failed" in retro.gather(fx)[0]


def work(monkeypatch, capsys, **job):
    """Run the search worker in this process, where coverage sees it, and without setting a real alarm."""
    alarms = []
    monkeypatch.setattr(search_worker.signal, "alarm", alarms.append)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"limit": 2, "seconds": 7, "files": []} | job)))
    search_worker.main()
    assert alarms == [7]
    return json.loads(capsys.readouterr().out)


def test_search_worker_skips_what_it_cannot_read_and_stops_at_the_limit(tmp_path, monkeypatch, capsys):
    (tmp_path / "binary").write_bytes(b"\xff\xfe hit")
    (tmp_path / "text").write_text("hit one\nmiss\nhit two\nhit three\n")
    files = [[n, str(tmp_path / n)] for n in ("binary", "gone", "text", "text")]
    assert work(monkeypatch, capsys, pattern="hit", files=files) == {"matches": ["text:1:hit one", "text:3:hit two"]}


def test_search_worker_reports_an_invalid_pattern(monkeypatch, capsys):
    assert work(monkeypatch, capsys, pattern="(")["error"].startswith("invalid pattern")
