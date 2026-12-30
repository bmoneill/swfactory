"""End-to-end offline check: FakeLLM + toy project. issue -> triage -> accept -> implement -> review -> merge -> retro.

Run with `python -m factory.smoke`; it is part of the factory target's test_cmd."""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

from .core.config import from_dict
from .core.models import Status, human
from .issues.store import IssueStore  # noqa: F401
from .llm.providers import fake
from .llm.providers.fake import FakeLLM, call, calls
from .orchestrator.merge import merge_issue
from .orchestrator.scheduler import Scheduler
from .runtime import Factory, bootstrap_repos
from .vcs.git import git

CALC = "def add(a, b):\n    return a + b\n"
CALC_NEW = CALC + "\n\ndef subtract(a, b):\n    return a - b\n"
TESTS = "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
TESTS_NEW = TESTS + "\n    def test_subtract(self):\n        self.assertEqual(calc.subtract(5, 3), 2)\n"
AGENTS = "# Toy project\nA tiny calculator. Run tests with `python -m unittest discover -q`.\n"


def _seed(bare: Path, scratch: Path) -> None:
    wd = scratch / ("seed-" + bare.name)
    git("init", "-q", "-b", "main", str(wd))
    for name, text in (("calc.py", CALC), ("test_calc.py", TESTS), ("AGENTS.md", AGENTS)):
        (wd / name).write_text(text)
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "seed", cwd=wd)
    git("remote", "add", "origin", str(bare), cwd=wd)
    git("push", "-q", "origin", "main", cwd=wd)


def _register_scripts() -> None:
    fake.SCRIPTS["smoke-triage"] = lambda: FakeLLM([
        call("list_dir", path="."),
        call("finish", summary="**Duplicate?** no. **Valid?** yes: calc.py has no subtract. **Scope:** small."),
    ])
    fake.SCRIPTS["smoke-implement"] = lambda: FakeLLM([
        call("post_plan", text="Add subtract() to calc.py and a test."),
        calls(("write_file", {"path": "calc.py", "content": CALC_NEW}),
              ("write_file", {"path": "test_calc.py", "content": TESTS_NEW})),
        call("run_tests"),
        calls(("give_feedback", {"category": "tool_problem", "text": "write_file needs whole-file content; slow for small edits"}),
              ("finish", {"summary": "Added subtract() and a test; tests pass."})),
    ])
    fake.SCRIPTS["smoke-review"] = lambda: FakeLLM([
        call("run_tests"),
        call("finish", summary="**Verdict:** looks safe. **Findings:** none. **Test status:** pass."),
    ])

    def retro(system, messages, tools):
        text = messages[0].text
        ids = [int(i) for i in re.findall(r"^- #(\d+) ", text, re.M)]
        if len(messages) == 1 and ids:
            return call("create_issue", title="Add a diff-style edit tool hint to the implement prompt",
                        body="Agents report write_file is clumsy for small edits.", feedback_ids=ids)
        return call("finish", summary="filed 1 issue")
    fake.SCRIPTS["smoke-retro"] = lambda: FakeLLM(retro)


def run_smoke(workdir: Path, sandbox: dict | None = None, test_cmd: str = "") -> dict:
    """By default everything runs unsandboxed on the host; pass a `[sandbox]` table and a test command that works
    in its image to check a real sandbox (see tests/test_sandbox.py)."""
    os.environ["FACTORY_ALLOW_UNSAFE"] = "1"  # smoke only: LocalSandbox refuses to run otherwise
    _register_scripts()
    repos = workdir / "repos"
    test_cmd = test_cmd or f"{sys.executable} -m unittest discover -q"
    targets = {}
    for name in ("project", "factory"):
        targets[name] = {"code_repo": str(repos / f"{name}.git"), "issues_repo": str(repos / f"{name}-issues.git"),
                         "test_cmd": test_cmd, "protected_paths": ["calc.py"] if name == "factory" else [],
                         "is_factory": name == "factory"}
    cfg = from_dict({"server": {"data_dir": str(workdir / "data")},
                     "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
                     "sandbox": sandbox or {"kind": "local"},
                     "orchestrator": {"max_attempts": 2, "max_steps": 20},
                     "targets": targets}, base_dir=workdir)
    bootstrap_repos(cfg)
    for name in targets:
        _seed(repos / f"{name}.git", workdir)
    fx = Factory(cfg)
    sch = Scheduler(fx)
    store = fx.stores["project"]

    issue = store.create(title="Add subtract", body="calc.py has add but no subtract.", actor=human("smoke"))
    assert issue.status == Status.PROPOSED
    sch.run_until_idle()
    issue = store.get(issue.id)
    assert any(c.kind == "triage" for c in issue.comments), "triage note missing"
    assert issue.status == Status.PROPOSED, "agents must not accept issues"

    store.transition(issue.id, Status.ACCEPTED, actor=human("smoke"), reason="valid")  # human gate 1
    sch.run_until_idle()
    issue = store.get(issue.id)
    assert issue.status == Status.IN_REVIEW, f"expected in_review, got {issue.status}"
    kinds = {c.kind for c in issue.comments}
    assert {"plan", "summary", "review"} <= kinds, f"missing comments: {kinds}"

    sha = merge_issue(fx, "project", issue.id, issue.head_sha, human("smoke"))  # human gate 2
    assert store.get(issue.id).status == Status.MERGED
    repos_main = git("show", "main:calc.py", cwd=repos / "project.git")
    assert "def subtract" in repos_main, "merge did not land on main"
    sch.run_until_idle()
    retro_issues = [i for i in fx.stores["factory"].list() if i.origin.startswith("agent:retro:")]
    assert retro_issues and retro_issues[0].status == Status.PROPOSED, "retro did not file a proposed issue"
    assert not fx.db.list_feedback("new"), "feedback should have been consumed by retro"

    history = store.history(issue.id)
    assert any(h["trailers"].get("To") == "merged" and h["trailers"].get("Head-SHA") == issue.head_sha for h in history)
    return {"issue": issue.id, "merged_sha": sha, "runs": len(fx.db.list_runs()), "retro_issue": retro_issues[0].id}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="factory-smoke-") as d:
        r = run_smoke(Path(d))
    print(f"SMOKE OK {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
