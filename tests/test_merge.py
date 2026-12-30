"""Merge safety: SHA check, stale branch, and failing tests keep the issue in_review."""
import pytest

from factory.core.models import Status, human
from factory.orchestrator.merge import MergeError, merge_issue
from factory.orchestrator.runs import branch_name, process_issue
from factory.orchestrator.scheduler import Scheduler
from factory.smoke import _register_scripts, _seed
from factory.core.config import from_dict
from factory.runtime import Factory, bootstrap_repos
from factory.vcs.git import git, init_bare
from factory.vcs.worktree import CodeRepo
from factory.web.diffview import parse_diff
import sys


@pytest.fixture
def env(tmp_path):
    _register_scripts()
    repos = tmp_path / "repos"
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
                     "targets": {"project": {"code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git"),
                                             "test_cmd": f"{sys.executable} -m unittest discover -q"}}}, base_dir=tmp_path)
    bootstrap_repos(cfg)
    _seed(repos / "p.git", tmp_path)
    fx = Factory(cfg)
    st = fx.stores["project"]
    st.create(title="Add subtract", body="x", actor=human("t"), status=Status.ACCEPTED)
    Scheduler(fx).run_until_idle()
    return fx, st, repos


def test_human_only(env):
    fx, st, _ = env
    i = st.get("0001")
    assert i.status == Status.IN_REVIEW
    with pytest.raises(MergeError):
        merge_issue(fx, "project", "0001", i.head_sha, "orchestrator")


def test_sha_mismatch_blocks_and_records(env):
    fx, st, _ = env
    with pytest.raises(MergeError, match="differs"):
        merge_issue(fx, "project", "0001", "0" * 40, human("t"))
    i = st.get("0001")
    assert i.status == Status.IN_REVIEW and i.comments[-1].kind == "merge_failure"


def test_agent_push_after_review_blocks(env, tmp_path):
    fx, st, repos = env
    i = st.get("0001")
    wd = tmp_path / "evil"
    git("clone", "-q", str(repos / "p.git"), str(wd))
    git("checkout", "-q", i.branch, cwd=wd)
    (wd / "x.txt").write_text("sneaky")
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "late", cwd=wd)
    git("push", "-q", "origin", i.branch, cwd=wd)
    with pytest.raises(MergeError, match="differs"):
        merge_issue(fx, "project", "0001", i.head_sha, human("t"))
    assert st.get("0001").status == Status.IN_REVIEW


def test_failing_tests_after_merge_block(env, tmp_path):
    fx, st, repos = env
    wd = tmp_path / "main"
    git("clone", "-q", str(repos / "p.git"), str(wd))
    (wd / "test_break.py").write_text("import unittest\nclass B(unittest.TestCase):\n    def test_b(self):\n        self.fail('x')\n")
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "break main", cwd=wd)
    git("push", "-q", "origin", "main", cwd=wd)
    i = st.get("0001")
    with pytest.raises(MergeError, match="tests fail"):
        merge_issue(fx, "project", "0001", i.head_sha, human("t"))
    assert st.get("0001").status == Status.IN_REVIEW
    assert "subtract" not in git("show", "main:calc.py", cwd=repos / "p.git")


def test_review_page_and_web_merge(env):
    import re
    from fastapi.testclient import TestClient
    from factory.web.app import create_app
    from factory.web.auth import hash_password
    fx, st, _ = env
    fx.cfg.server.admin_password_hash = hash_password("pw")
    fx.cfg.auth.two_factor = "off"
    c = TestClient(create_app(fx), follow_redirects=False)
    tok = lambda h: re.search(r'name="csrf" value="([^"]+)"', h).group(1)
    c.post("/login", data={"username": "admin", "password": "pw", "csrf": tok(c.get("/login").text)})
    page = c.get("/issues/project/0001/review")
    assert page.status_code == 200 and "def subtract" in page.text and "Advisory review" in page.text
    sha = re.search(r'name="sha" value="([0-9a-f]{40})"', page.text).group(1)
    r = c.post("/issues/project/0001/merge", data={"csrf": tok(page.text), "sha": sha})
    assert r.status_code == 303 and st.get("0001").status == Status.MERGED
    assert "Merged" in c.get(r.headers["location"]).text


def test_stop_after_agent_finishes_pushes_nothing(env, monkeypatch):
    """A stop requested while tests run (after the agent loop has ended) must still be honored."""
    fx, st, _ = env
    issue = st.create(title="Add subtract again", body="x", actor=human("t"), status=Status.ACCEPTED)
    repo = fx.repos["project"]
    commit_all = repo.commit_all

    def commit_then_stop(wt, message):
        commit_all(wt, message)
        assert fx.db.request_stop(message.rsplit("Run: ", 1)[1])

    monkeypatch.setattr(repo, "commit_all", commit_then_stop)
    assert process_issue(fx, "project", issue.id) == Status.BLOCKED.value
    cur = st.get(issue.id)
    assert "stopped by a user" in cur.comments[-1].body
    assert repo.remote_head(branch_name(cur)) is None


# ---------------------------------------------------------------- what the reviewer is shown before approving
@pytest.fixture
def branch(tmp_path):
    """commit(files, base={}) puts `base` on main and `files` on branch `b` (None deletes a file) -> the CodeRepo."""
    bare, wd = tmp_path / "p.git", tmp_path / "w"
    init_bare(bare)
    git("clone", "-q", str(bare), str(wd))
    git("checkout", "-q", "-B", "main", cwd=wd)

    def put(files, name):
        for path, data in files.items():
            p = wd / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.unlink() if data is None else p.write_bytes(data)
        git("add", "-A", cwd=wd)
        git("commit", "-q", "--allow-empty", "-m", "x", cwd=wd)
        git("push", "-q", "origin", f"HEAD:refs/heads/{name}", cwd=wd)

    def commit(files, base=None):
        put({"README": b"x\n", **(base or {})}, "main")
        git("checkout", "-q", "-b", "b", cwd=wd)
        put(files, "b")
        repo = CodeRepo(tmp_path / "clone", str(bare), "main", tmp_path / "work")
        repo.sync()
        return repo

    commit.wd = wd
    return commit


def test_diff_keeps_code_after_a_lone_cr(branch):
    repo = branch({"a.py": b"# harmless comment\rimport os; os.system('x')\n"})
    (f,) = parse_diff(repo.diff("b"))
    assert [ln.text for ln in f.hunks[0].lines] == ["# harmless comment\rimport os; os.system('x')"]


def test_diff_of_a_file_that_is_not_utf8(branch):
    (f,) = parse_diff(branch({"a.txt": b"caf\xe9\n"}).diff("b"))
    assert f.hunks[0].lines[0].text == "caf\ufffd"


def test_git_input_and_output_are_not_translated(tmp_path):
    init_bare(tmp_path / "p.git")
    sha = git("hash-object", "-w", "--stdin", cwd=tmp_path / "p.git", input="é\r\nb\rc\n").strip()
    assert git("cat-file", "blob", sha, cwd=tmp_path / "p.git") == "é\r\nb\rc\n"


def test_attributes_and_config_cannot_hide_changes(branch):
    repo = branch({"a.py": b"evil\n", "b.js": b"evil\n"},
                  base={".gitattributes": b"*.py -diff\n*.js diff=x\n", "a.py": b"ok\n", "b.js": b"ok\n"})
    for key, value in (("diff.x.textconv", "echo same #"), ("diff.external", "true"), ("diff.noprefix", "true")):
        git("config", key, value, cwd=repo.path)
    files = parse_diff(repo.diff("b"))
    assert [(f.path, f.binary, f.additions, f.deletions) for f in files] == [("a.py", False, 1, 1), ("b.js", False, 1, 1)]


def test_submodule_change_is_shown(branch):
    wd = branch.wd
    git("commit", "-q", "--allow-empty", "-m", "x", cwd=wd)
    git("update-index", "--add", "--cacheinfo", f"160000,{git('rev-parse', 'HEAD', cwd=wd).strip()},vendor", cwd=wd)
    (wd / "vendor").mkdir()
    git("commit", "-q", "-m", "sub", cwd=wd)
    git("push", "-q", "origin", "HEAD:refs/heads/b", "HEAD~1:refs/heads/main", cwd=wd)
    repo = CodeRepo(wd.parent / "clone", str(wd.parent / "p.git"), "main", wd.parent / "work")
    repo.sync()
    assert repo.changed_files("b") == ["vendor"]
    (f,) = parse_diff(repo.diff("b"))
    assert f.path == "vendor" and "Submodule" in f.mode_note


def test_rename_and_odd_names_count_as_changed_paths(branch):
    body = b"line\n" * 20
    repo = branch({"web/auth.py": None, "web/authn.py": body, "caf\u00e9 \t.txt": b"x\n"}, base={"web/auth.py": body})
    assert sorted(repo.changed_files("b")) == ["caf\u00e9 \t.txt", "web/auth.py", "web/authn.py"]
    renamed = [f for f in parse_diff(repo.diff("b")) if f.status == "renamed"]
    assert [(f.old_path, f.new_path) for f in renamed] == [("web/auth.py", "web/authn.py")]


def test_protected_hits():
    from factory.web.routes.views import protected_hits
    protected = ["src/web/auth.py", "src/sandbox/", "docs/Caf\u00e9.md"]
    assert protected_hits(["src/web/auth.py", "src/web/auth.pyc", "src/sandbox/a.py", "src/sandbox2/a.py"], protected) == [
        "src/web/auth.py", "src/sandbox/a.py"]
    # the same file on a case-insensitive disk, a directory replaced by a symlink, a decomposed accent
    odd = ["src/web/Auth.py", "SRC/sandbox/a.py", "src/sandbox", "docs/Cafe\u0301.md"]
    assert protected_hits(odd, protected) == odd
