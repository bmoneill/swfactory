"""SHA-checked merge, performed by the server on a human's explicit approval (design section 7)."""
from __future__ import annotations

import logging

from ..core.models import ORCHESTRATOR, Status, actor_class
from ..core.statemachine import TransitionError
from ..vcs.git import GitError, git_ok

log = logging.getLogger("factory.merge")


class MergeError(Exception):
    pass


class NotRecorded(MergeError):
    """Main was updated, but the issue could not be marked merged."""


def merge_issue(fx, target: str, issue_id: str, reviewed_sha: str, actor: str) -> str:
    """Merge the issue's branch to main. Any failure leaves the issue's status as it is and records the reason."""
    if actor_class(actor) != "human":
        raise MergeError("only a human can approve a merge")
    store = fx.stores[target]
    try:
        sha = _merge(fx, target, issue_id, reviewed_sha, actor)
    except (MergeError, GitError) as e:
        reason = str(e)
        try:
            store.comment(issue_id, author=ORCHESTRATOR, kind="merge_failure",
                          body=reason if isinstance(e, NotRecorded) else f"Merge failed: {reason}")
        except GitError:  # the human still has to see the reason
            log.exception("could not record the merge failure of %s/%s", target, issue_id)
        raise MergeError(reason) from e
    if fx.cfg.targets[target].is_factory and fx.cfg.deploy.enabled:
        from ..deploy.release import request_deploy
        request_deploy(fx.cfg.data_dir, sha, by=actor)
    return sha


def _merge(fx, target: str, issue_id: str, reviewed_sha: str, actor: str) -> str:
    store, repo, t = fx.stores[target], fx.repos[target], fx.cfg.targets[target]
    store.sync()
    issue = store.get(issue_id)
    if issue.status != Status.IN_REVIEW:
        raise MergeError(f"issue is {issue.status.value}, not in_review")
    repo.sync()
    head = repo.remote_head(issue.branch)
    if head is None:
        raise MergeError(f"branch {issue.branch} not found")
    if head != reviewed_sha or head != issue.head_sha:  # (1) agents may not push after review
        raise MergeError(f"branch head {head[:8]} differs from the reviewed commit {reviewed_sha[:8]}; review again")
    with repo.worktree(start=repo.main_ref) as wt:      # (2) merge onto current main in a scratch worktree
        try:
            repo.git_in(wt, "merge", "--no-ff", "-q", "-m", f"Merge issue {issue_id}: {issue.title}\n\n"
                        f"Issue: {issue_id}\nHead-SHA: {head}", head)
        except GitError as e:
            repo.git_in(wt, "merge", "--abort", check=False)
            raise MergeError(f"cannot merge cleanly onto {repo.main}: {e.out.strip()[:300]}\n"
                             f"Request changes to merge {repo.main} into the branch and have an agent resolve it.")
        r = fx.sandbox(wt, target).run(t.test_cmd)              # (3) re-run tests on the merged result
        if r.exit_code != 0:
            raise MergeError(f"tests fail after merging onto {repo.main} (exit {r.exit_code}):\n{r.output[-3000:]}")
        new = repo.head(wt)                              # read via the recorded git dir, not the worktree's .git
        with store.locked():  # the tests took a while: check again, and let nothing change the issue until (5)
            store.sync()
            now = store.get(issue_id)
            if now.status != Status.IN_REVIEW or now.head_sha != head:
                raise MergeError(f"the issue changed while its merge was being tested (it is {now.status.value}); "
                                 f"{repo.main} was not updated")
            try:                                        # (4) fast-forward main, never force
                repo.git_in(wt, "push", "-q", "origin", f"HEAD:refs/heads/{repo.main}")
            except GitError as e:
                if not _landed(repo, new):
                    raise MergeError(f"could not update {repo.main} (it moved?): {e.out.strip()[:300]}")
                log.warning("pushing %s reported a failure, but it has the merge: %s", repo.main, e)
            _record(store, issue_id, issue.branch, head, new, repo.main, actor)  # (5)
    return new


def _landed(repo, new: str) -> bool:
    """Whether main on the remote contains `new`. A push can fail, or run out of time, after the remote has taken it,
    for example while a slow server-side hook runs."""
    try:
        repo.sync()
    except GitError:
        return False
    return git_ok("merge-base", "--is-ancestor", new, repo.main_ref, cwd=repo.path)


def _record(store, issue_id: str, branch: str, head: str, new: str, main: str, actor: str) -> None:
    """Mark the issue merged. Main already has the change, so a failure must not be reported as a failed merge."""
    try:
        store.transition(issue_id, Status.MERGED, actor=actor, branch=branch, head_sha=head)
    except (GitError, TransitionError) as e:
        status = store.get(issue_id).status
        if status == Status.MERGED and isinstance(e, GitError):  # committed here; only the push failed
            log.warning("issue %s is merged, but its issue repo could not be updated yet: %s", issue_id, e)
            return
        raise NotRecorded(f"{main} now contains this change ({new[:8]}), but the issue could not be marked merged and "
                          f"no deploy was requested. The issue is {status.value}. {e}"[:1000]) from e
