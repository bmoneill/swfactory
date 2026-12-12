"""Issue execution pipeline: claim -> worktree -> implement (retry on red tests) -> push -> in_review."""
from __future__ import annotations

import logging

from ..agents.roles import implement
from ..core.models import ORCHESTRATOR, Status
from ..issues.store import slugify
from . import artifacts

log = logging.getLogger("factory.runs")
_STOPPED = "Run stopped by a user. Nothing was pushed. Re-queue the issue to try again, or reject it."


def branch_name(issue) -> str:
    return f"agent/{issue.id}-{slugify(issue.title)}"


def _tail(s: str, n: int = 6000) -> str:
    return s if len(s) <= n else "...[truncated]...\n" + s[-n:]


def process_issue(fx, target: str, issue_id: str) -> str:
    """Returns the resulting status value."""
    store, repo, t = fx.stores[target], fx.repos[target], fx.cfg.targets[target]
    issue = store.get(issue_id)
    if issue.status not in (Status.ACCEPTED, Status.CHANGES_REQUESTED):
        return issue.status.value
    why = fx.budget.blocked(target)
    if why:  # paused or a daily cap is reached: leave the issue queued; the scheduler retries later
        log.info("not claiming %s/%s: %s", target, issue_id, why)
        return issue.status.value
    branch = branch_name(issue)
    store.transition(issue_id, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    try:
        return _run(fx, target, issue_id, branch)
    except Exception as e:  # never leave an issue stuck in_progress
        log.exception("process_issue failed")
        cur = store.get(issue_id)
        if cur.status == Status.IN_PROGRESS:
            store.comment(issue_id, author=ORCHESTRATOR, kind="failure", body=f"Internal error: {type(e).__name__}: {e}")
            store.transition(issue_id, Status.BLOCKED, actor=ORCHESTRATOR, reason=f"internal error: {e}"[:200])
        return store.get(issue_id).status.value


def _run(fx, target: str, issue_id: str, branch: str) -> str:
    store, repo, t = fx.stores[target], fx.repos[target], fx.cfg.targets[target]
    repo.sync()
    existing = repo.remote_head(branch)
    start = f"origin/{branch}" if existing else repo.main_ref
    prior = ""
    last_run, last_summary = "", ""
    with repo.worktree(branch, start) as wt:
        sandbox = fx.sandbox(wt, target)
        if existing:
            prior = ("This issue already has a branch from an earlier attempt; your workspace starts from it. "
                     "Diff of the branch against main:\n" + repo.diff(branch)[:20000])
        for attempt in range(1, fx.cfg.orchestrator.max_attempts + 1):
            out = implement.run(fx, target, issue_id, wt, branch=branch, extra_task=prior)
            r, last_run = out.result, out.run_id
            if r.stop_reason == "asked":  # ask_question already moved the issue to needs_info
                fx.db.finish_run(out.run_id, outcome="needs_info", summary=r.question)
                return Status.NEEDS_INFO.value
            if r.stop_reason == "stopped":  # a user stopped the run; nothing is pushed
                fx.db.finish_run(out.run_id, outcome="stopped", summary=r.error)
                return _block(fx, target, issue_id, _STOPPED, out.run_id)
            if r.stop_reason == "budget":  # nothing will be pushed, so don't spend time on tests
                fx.db.finish_run(out.run_id, outcome="deferred" if r.deferred else "budget", summary=r.error)
                if r.deferred:
                    return _block(fx, target, issue_id,
                                  f"Stopped mid-run because spending is paused or a daily budget was reached: {r.error}\n"
                                  "Nothing was pushed. Re-queue the issue when budget is available.", out.run_id)
                return _block(fx, target, issue_id, f"Budget stopped the run: {r.error}\n"
                              "Raise the limit on the Controls page and re-queue, or reject the issue.", out.run_id)
            repo.commit_all(wt, f"issue({issue_id}): {store.get(issue_id).title}\n\nIssue: {issue_id}\nRun: {out.run_id}")
            tests = sandbox.run(t.test_cmd)
            report = f"$ {t.test_cmd}\nexit {tests.exit_code}\n{tests.output}"
            build = None
            if tests.exit_code == 0 and t.build_cmd:  # only build what passes its tests
                build = sandbox.run(t.build_cmd)
                report += f"\n\n$ {t.build_cmd}\nexit {build.exit_code}\n{build.output}"
            head = repo.head(wt)
            last_summary = r.summary or r.error or r.stop_reason
            ok = tests.exit_code == 0 and (build is None or build.exit_code == 0) and repo.ahead_count(wt) > 0
            if ok and t.artifacts:  # screenshots and builds for the human reviewer; never fatal
                try:
                    _, skipped = artifacts.collect(fx, target, out.run_id, wt)
                    report += "".join(f"\n[artifacts] {n}" for n in skipped)
                except Exception as e:
                    log.exception("artifact collection failed")
                    report += f"\n[artifacts] collection failed: {type(e).__name__}: {e}"
            repo.clean_untracked(wt)  # build/test output must not be committed by the next attempt
            done = {"summary": last_summary, "head_sha": head, "test_output": _tail(report)}
            fx.db.finish_run(out.run_id, outcome="tests_passed" if ok else "tests_failed", **done)
            # a stop can arrive during tests/build, after the agent loop has ended. Checked after finish_run,
            # which closes the run to further requests, so none can slip in between this check and the push.
            if fx.db.stop_requested(out.run_id):
                fx.db.finish_run(out.run_id, outcome="stopped", **done)
                return _block(fx, target, issue_id, _STOPPED, out.run_id)
            if ok:
                repo.push(wt, branch)
                store.comment(issue_id, author=ORCHESTRATOR, kind="summary", run=out.run_id,
                              body=f"Implementation summary (attempt {attempt}):\n\n{last_summary}")
                store.transition(issue_id, Status.IN_REVIEW, actor=ORCHESTRATOR, run=out.run_id,
                                 branch=branch, head_sha=head)
                return Status.IN_REVIEW.value
            if tests.exit_code != 0:
                why = f"tests failed (exit {tests.exit_code}):\n{_tail(tests.output, 4000)}"
            elif build is not None and build.exit_code != 0:
                why = f"the build failed (exit {build.exit_code}):\n{_tail(build.output, 4000)}"
            else:
                why = "no changes were produced"
            prior = (f"Attempt {attempt} failed: {why}\n\nSummary of that attempt: {last_summary}\n"
                     "Your workspace still contains that attempt's changes. Fix the problem.")
    return _block(fx, target, issue_id,
                  f"Retries exhausted after {fx.cfg.orchestrator.max_attempts} attempts. Last attempt: {last_summary}",
                  last_run)


def _block(fx, target, issue_id, reason: str, run_id: str) -> str:
    store = fx.stores[target]
    store.comment(issue_id, author=ORCHESTRATOR, kind="failure", body=reason, run=run_id)
    store.transition(issue_id, Status.BLOCKED, actor=ORCHESTRATOR, reason=reason.splitlines()[0][:200], run=run_id)
    return Status.BLOCKED.value
