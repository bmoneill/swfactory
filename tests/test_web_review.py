"""The review page, rendered for a real in_review issue (FakeLLM pipeline, real branch, real diff)."""
import inspect
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.models import Status, human
from factory.orchestrator.merge import merge_issue
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.smoke import _register_scripts, _seed
from factory.web.app import create_app
from factory.web.auth import hash_password
from factory.web.routes import views

URL = "/issues/project/0001/review"


def token(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture
def env(tmp_path):
    _register_scripts()
    repos = tmp_path / "repos"
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw")},
                     "sandbox": {"kind": "local"},
                     "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
                     "targets": {"project": {"code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git"),
                                             "test_cmd": f"{sys.executable} -m unittest discover -q"}}}, base_dir=tmp_path)
    bootstrap_repos(cfg)
    _seed(repos / "p.git", tmp_path)
    fx = Factory(cfg)
    fx.stores["project"].create(title="Add subtract", body="x", actor=human("t"), status=Status.ACCEPTED)
    Scheduler(fx).run_until_idle()
    c = TestClient(create_app(fx), follow_redirects=False)
    t = token(c.get("/login").text)
    assert c.post("/login", data={"username": "admin", "password": "pw", "csrf": t}).status_code == 303
    c.fx = fx
    return c


def test_review_page_summary_diff_and_decision(env):
    fx = env.fx
    issue = fx.stores["project"].get("0001")
    r = env.get(URL)
    assert r.status_code == 200
    html = r.text
    assert "/static/review.css" in html and "/static/review.js" in html
    # summary: agent's own summary, plan and advisory review are present but folded away
    assert "Added subtract() and a test; tests pass." in html
    assert "Add subtract() to calc.py and a test." in html      # short plan: shown in full, nothing to fold
    assert "Advisory review" in html and "does not decide" in html and "Show full review" in html
    assert "Show test output" in html and '<details class="raw">' in html
    # quick signals use human labels and pills
    assert "Tests Passed" in html and 'class="pill t-green"' in html
    assert "tests_passed" not in html and "in_review" not in html
    assert "In Review" in html and "Implementer" in html
    # diff: both layouts are in the DOM, files list and per-file section exist
    assert "Files changed" in html and 'href="#file-0"' in html and 'id="file-0"' in html
    assert 'class="split"' in html and 'class="unified"' in html
    assert "def subtract" in html and 'class="r add"' in html
    assert "calc.py" in html and "Modified" in html
    # decision panel: forms, field names and urls unchanged; merge button exactly once
    assert html.count("Approve &amp; merge") == 1
    assert f"Approve &amp; merge {issue.head_sha[:8]}" in html
    assert 'action="/issues/project/0001/merge"' in html
    assert f'name="sha" value="{issue.head_sha}"' in html
    assert 'action="/issues/project/0001/request-changes"' in html and 'action="/issues/project/0001/reject-review"' in html
    assert html.count('name="reason"') == 2 and html.count('name="csrf"') >= 4
    assert "disabled" not in re.search(r"<button[^>]*>Approve &amp; merge", html).group(0)
    assert "untrusted" not in html  # no artifacts in this run, so no sandbox notice


def test_approve_via_form_still_merges(env):
    html = env.get(URL).text
    sha = re.search(r'name="sha" value="([0-9a-f]{40})"', html).group(1)
    r = env.post("/issues/project/0001/merge", data={"csrf": token(html), "sha": sha})
    assert r.status_code == 303
    assert env.fx.stores["project"].get("0001").status == Status.MERGED


def test_reasons_required_and_error_flash(env):
    html = env.get(URL).text
    r = env.post("/issues/project/0001/request-changes", data={"csrf": token(html), "reason": " "})
    assert r.headers["location"].startswith(URL + "?err=")
    page = env.get(r.headers["location"]).text
    assert 'class="flash bad"' in page and "A reason is required" in page
    r = env.post("/issues/project/0001/reject-review", data={"csrf": token(html), "reason": ""})
    assert "err=" in r.headers["location"]
    assert env.fx.stores["project"].get("0001").status == Status.IN_REVIEW


def test_merge_runs_off_the_event_loop_and_only_once(env, monkeypatch):
    """While a merge runs the server still answers, a second approval is refused, and nobody can reject the issue."""
    html = env.get(URL).text
    data = {"csrf": token(html), "sha": re.search(r'name="sha" value="([0-9a-f]{40})"', html).group(1), "reason": "r"}
    started, finish, calls = threading.Event(), threading.Event(), []

    def slow_merge(*a):
        calls.append(a)
        started.set()
        finish.wait(30)  # only a blocked server waits this long
        return merge_issue(*a)

    monkeypatch.setattr(views, "merge_issue", slow_merge)
    with env, ThreadPoolExecutor(1) as ex:  # `with env` keeps every request on one event loop, as in a real server
        try:
            merge = ex.submit(env.post, "/issues/project/0001/merge", data=data)
            assert started.wait(30)
            assert env.get("/healthz").status_code == 200
            again = env.post("/issues/project/0001/merge", data=data)
            assert again.status_code == 303 and "already%20running" in again.headers["location"]
            for action in ("reject-review", "request-changes"):
                r = env.post(f"/issues/project/0001/{action}", data=data)
                assert "being%20merged" in r.headers["location"]
            assert not merge.done()
        finally:
            finish.set()
        assert "msg=Merged" in merge.result().headers["location"]
        assert "not%20in%20review" in env.post("/issues/project/0001/merge", data=data).headers["location"]
    store = env.fx.stores["project"]
    assert len(calls) == 1 and store.get("0001").status == Status.MERGED
    assert "merge_failure" not in [c.kind for c in store.get("0001").comments]


def test_failed_merge_can_be_retried(env, monkeypatch):
    html = env.get(URL).text
    r = env.post("/issues/project/0001/merge", data={"csrf": token(html), "sha": "0" * 40})
    assert "err=" in r.headers["location"]
    sha = re.search(r'name="sha" value="([0-9a-f]{40})"', html).group(1)
    env.post("/issues/project/0001/merge", data={"csrf": token(html), "sha": sha})
    assert env.fx.stores["project"].get("0001").status == Status.MERGED


def test_routes_that_touch_git_do_not_block_the_event_loop():
    for name in ("new_issue", "accept", "reject", "answer", "retry", "comment", "edit", "approve", "request_changes",
                 "reject_review", "review_page", "issue_detail"):
        assert not inspect.iscoroutinefunction(getattr(views, name)), name


def test_stale_head_disables_merge_and_warns(env, monkeypatch):
    repo = env.fx.repos["project"]
    monkeypatch.setattr(repo, "remote_head", lambda branch: "f" * 40)
    html = env.get(URL).text
    assert "The branch has moved" in html and "Branch Moved" in html
    assert re.search(r"<button[^>]*disabled[^>]*>Approve &amp; merge ffffffff", html)


def test_protected_paths_warning(env):
    env.fx.cfg.targets["project"].protected_paths.append("calc.py")
    html = env.get(URL).text
    assert "Protected paths changed" in html and "Protected Paths Touched" in html
    assert "<li><code>calc.py</code></li>" in html


def test_failed_tests_signal(env):
    db = env.fx.db
    run = [r for r in db.list_runs(target="project", issue_id="0001", role="implement")][0]
    with db._c() as c:
        c.execute("UPDATE runs SET outcome='tests_failed' WHERE id=?", (run["id"],))
    html = env.get(URL).text
    assert "Tests Failed" in html and "tests_failed" not in html


FEATURES = """\
diff --git a/web/page.html b/web/page.html
index 1111111..2222222 100644
--- a/web/page.html
+++ b/web/page.html
@@ -1,2 +1,2 @@ <b>section</b>
 <p>keep</p>
-<script>alert("old")</script>
+<script>alert("new")</script>
diff --git a/img.png b/img.png
new file mode 100644
index 0000000..3333333
Binary files /dev/null and b/img.png differ
diff --git a/run.sh b/run.sh
old mode 100644
new mode 100755
"""


def test_diff_text_is_escaped_and_odd_files_render(env, monkeypatch):
    repo = env.fx.repos["project"]
    monkeypatch.setattr(repo, "diff", lambda branch: FEATURES)
    monkeypatch.setattr(repo, "changed_files", lambda branch: ["web/page.html", "img.png", "run.sh"])
    html = env.get(URL).text
    assert "<script>" not in html and "alert(" in html
    assert "&lt;script&gt;" in html and "&lt;b&gt;section&lt;/b&gt;" in html
    assert re.search(r"<mark>(new|old)</mark>", html)             # word-level highlight, on escaped text
    assert "Binary file; contents are not shown." in html
    assert "Mode Changed" in html and "File mode changed from 100644 to 100755." in html
    assert "Added" in html


def test_empty_diff_page(env, monkeypatch):
    repo = env.fx.repos["project"]
    monkeypatch.setattr(repo, "diff", lambda branch: "")
    monkeypatch.setattr(repo, "changed_files", lambda branch: [])
    html = env.get(URL).text
    assert "The branch has no changes against main." in html
    assert html.count("Approve &amp; merge") == 1


HIDDEN = """\
diff --git a/calc.py b/authn.py
similarity index 90%
rename from calc.py
rename to authn.py
index 1111111..2222222 100644
--- a/calc.py
+++ b/authn.py
@@ -1,2 +1,3 @@ def f():\rsection
 keep
-old
+# harmless\rimport os
+if admin\u202e:\u200b
"""


def test_hidden_characters_and_renamed_protected_file_are_marked(env, monkeypatch):
    env.fx.cfg.targets["project"].protected_paths.append("calc.py")
    repo = env.fx.repos["project"]
    monkeypatch.setattr(repo, "diff", lambda branch: HIDDEN)
    monkeypatch.setattr(repo, "changed_files", lambda branch: ["authn.py", "calc.py"])
    html = env.get(URL).text
    diff = html[html.index('class="rv"'):html.index('id="decision"')]
    assert not re.search("[\r\u202e\u200b]", diff)
    assert '# harmless<i class="ctl" title="U+000D control character">␍</i>import os' in diff
    assert "RIGHT-TO-LEFT OVERRIDE" in diff and "ZERO WIDTH SPACE" in diff and "␍</i>section" in diff
    assert "&larr; calc.py" in diff and "Protected</span>" in diff
