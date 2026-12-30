"""Issue execution pipeline: claim -> worktree (main merged in) -> implement (retry on red tests) -> push -> in_review."""
from __future__ import annotations

import logging

from ..agents.roles import implement
from ..core.models import ORCHESTRATOR, Status
from ..issues.store import slugify
from . import artifacts

log = logging.getLogger("factory.runs")
_STOPPED = "Run stopped by a user. Nothing was pushed. Re-queue the issue to try again, or reject it."
# Ways a run can end before the agent called `finish` where another attempt, from the same workspace, may get there.
_UNFINISHED = {"step_limit": "the step limit was reached before the work was finished",
               "no_finish": "the agent stopped working without calling `finish`"}


def branch_name(issue) -> str:
    return f"agent/{issue.id}-{slugify(issue.title)}"


def _tail(s: str, n: int = 6000) -> str:
    return s if len(s) <= n else "...[truncated]...\n" + s[-n:]


def process_issue(fx, target: str, issue_id: str) -> str:
    """Returns the resulting status value."""
    store = fx.stores[target]
    issue = store.get(issue_id)
    if issue.status not in (Status.ACCEPTED, Status.CHANGES_REQUESTED):
        return issue.status.value
    why = fx.budget.blocked(target)
    if why:  # paused or a daily cap is reached: leave the issue queued; the scheduler retries later
        log.info("not claiming %s/%s: %s", target, issue_id, why)
        return issue.status.value
    # keep to the recorded branch: the title, and with it the derived name, may have been edited since
    branch = issue.branch if issue.branch.startswith(f"agent/{issue.id}-") else branch_name(issue)
    store.transition(issue_id, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    try:
        return _run(fx, target, issue_id, branch)
    except Exception as e:  # never leave an issue stuck in_progress
        log.exception("process_issue failed")
        fx.db.close_running("error", f"{type(e).__name__}: {e}"[:500], target=target, issue_id=issue_id, role="implement")
        cur = store.get(issue_id)
        if cur.status == Status.IN_PROGRESS:
            store.comment(issue_id, author=ORCHESTRATOR, kind="failure", body=f"Internal error: {type(e).__name__}: {e}")
            store.transition(issue_id, Status.BLOCKED, actor=ORCHESTRATOR, reason=f"internal error: {e}"[:200])
        return store.get(issue_id).status.value


def _run(fx, target: str, issue_id: str, branch: str) -> str:
    store, repo = fx.stores[target], fx.repos[target]
    attempts = fx.cfg.orchestrator.max_attempts
    repo.sync()
    existing = repo.remote_head(branch)
    prior, why, summary, last_run = "", "", "", ""
    with repo.worktree(branch, f"origin/{branch}" if existing else repo.main_ref) as wt:
        conflicts = {}
        if existing:
            prior = ("This issue already has a branch from an earlier attempt; your workspace starts from it. "
                     "Diff of the branch against main:\n" + repo.diff(branch)[:20000])
            conflicts = repo.merge_main(wt)
        open_merge = bool(conflicts)
        # What the agent starts from. Work is measured against this, so merging main alone does not count. A pushed
        # head that never reached review (the factory died in between) is worth reviewing even if nothing is added.
        start = repo.head(wt)
        unreviewed = existing is not None and existing != store.get(issue_id).head_sha
        for attempt in range(1, attempts + 1):
            task = prior + ("\n\n" + _conflict_task(repo.main, conflicts) if open_merge else "")
            out = implement.run(fx, target, issue_id, wt, branch=branch, extra_task=task)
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
            if r.stop_reason != "finish" and r.stop_reason not in _UNFINISHED:
                # a model error (already retried by the client if that could help) or a reason not known here:
                # another attempt would cost money and most likely end the same way
                fx.db.finish_run(out.run_id, outcome=r.stop_reason, summary=r.error or r.summary)
                what = ("The model call failed" if r.stop_reason == "llm_error"
                        else f"The run ended early ({r.stop_reason.replace('_', ' ')})")
                return _block(fx, target, issue_id, f"{what}: {r.error or r.summary or 'no details'}\n"
                              "Nothing was pushed. Re-queue the issue once the cause is fixed, or reject it.", out.run_id)
            summary = r.summary or r.error or r.stop_reason
            done = {"summary": summary}
            if r.stop_reason in _UNFINISHED:
                outcome, why = r.stop_reason, _UNFINISHED[r.stop_reason]
            elif left := repo.unresolved(wt, conflicts):
                outcome, why = "merge_conflict", f"conflict markers are left in {', '.join(left)}"
            else:
                outcome, why, checked = _verify(fx, target, issue_id, out.run_id, wt, None if unreviewed else start)
                done.update(checked)
                open_merge = False
            fx.db.finish_run(out.run_id, outcome=outcome, **done)
            # a stop can arrive during tests/build, after the agent loop has ended. Checked after finish_run,
            # which closes the run to further requests, so none can slip in between this check and the push.
            if fx.db.stop_requested(out.run_id):
                fx.db.finish_run(out.run_id, outcome="stopped", **done)
                return _block(fx, target, issue_id, _STOPPED, out.run_id)
            if outcome == "tests_passed":
                repo.push(wt, branch)
                note = f"\n\nConflicts with {repo.main} were resolved in: {', '.join(conflicts)}" if conflicts else ""
                store.comment(issue_id, author=ORCHESTRATOR, kind="summary", run=out.run_id,
                              body=f"Implementation summary (attempt {attempt}):\n\n{summary}{note}")
                store.transition(issue_id, Status.IN_REVIEW, actor=ORCHESTRATOR, run=out.run_id,
                                 branch=branch, head_sha=done["head_sha"])
                return Status.IN_REVIEW.value
            prior = (f"Attempt {attempt} failed: {why}\n\nSummary of that attempt: {summary}\n"
                     "Your workspace still contains that attempt's changes. Fix the problem.")
    return _block(fx, target, issue_id, f"Retries exhausted after {attempts} attempts: {why.partition(chr(10))[0].rstrip(':')}\n"
                  f"Last attempt: {summary}", last_run)


def _conflict_task(main: str, conflicts: dict[str, str]) -> str:
    files = "\n".join(f"- {path} ({what})" for path, what in conflicts.items())
    return (f"{main} has moved on, and merging it into the branch left conflicts in these files:\n{files}\n"
            "Resolve them as part of this task, keeping the intent of both sides, and remove every conflict marker "
            f"(`<<<<<<<`, `=======`, `>>>>>>>`; the lower half is {main}). A deleted or binary file has no markers: "
            "the workspace holds one version, so decide whether it should stay, change or go.")


def _verify(fx, target: str, issue_id: str, run_id: str, wt, start: str | None) -> tuple[str, str, dict]:
    """Commit what the agent left and test it. Returns the outcome, why it is not good enough (for the next attempt)
    and the fields to record on the run. With `start`, a head that is still there means nothing was produced."""
    store, repo, t = fx.stores[target], fx.repos[target], fx.cfg.targets[target]
    sandbox = fx.sandbox(wt, target)
    repo.commit_all(wt, f"issue({issue_id}): {store.get(issue_id).title}\n\nIssue: {issue_id}\nRun: {run_id}")
    head = repo.head(wt)
    tests = sandbox.run(t.test_cmd)
    report = f"$ {t.test_cmd}\nexit {tests.exit_code}\n{tests.output}"
    build = None
    if tests.exit_code == 0 and t.build_cmd:  # only build what passes its tests
        build = sandbox.run(t.build_cmd)
        report += f"\n\n$ {t.build_cmd}\nexit {build.exit_code}\n{build.output}"
    if tests.exit_code != 0:
        outcome, why = "tests_failed", f"tests failed (exit {tests.exit_code}):\n{_tail(tests.output, 4000)}"
    elif build is not None and build.exit_code != 0:
        outcome, why = "tests_failed", f"the build failed (exit {build.exit_code}):\n{_tail(build.output, 4000)}"
    elif head == start or repo.ahead_count(wt) == 0:
        outcome, why = "no_changes", "no changes were produced"
    else:
        outcome, why = "tests_passed", ""
    if outcome == "tests_passed" and t.artifacts:  # screenshots and builds for the human reviewer; never fatal
        try:
            _, skipped = artifacts.collect(fx, target, run_id, wt)
            report += "".join(f"\n[artifacts] {n}" for n in skipped)
        except Exception as e:
            log.exception("artifact collection failed")
            report += f"\n[artifacts] collection failed: {type(e).__name__}: {e}"
    repo.clean_untracked(wt)  # build/test output must not be committed by the next attempt
    return outcome, why, {"head_sha": head, "test_output": _tail(report)}


def _block(fx, target, issue_id, reason: str, run_id: str) -> str:
    store = fx.stores[target]
    store.comment(issue_id, author=ORCHESTRATOR, kind="failure", body=reason, run=run_id)
    store.transition(issue_id, Status.BLOCKED, actor=ORCHESTRATOR, reason=reason.splitlines()[0][:200], run=run_id)
    return Status.BLOCKED.value
