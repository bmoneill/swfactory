from __future__ import annotations

import unicodedata
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from ...core.models import Status, human
from ...core.statemachine import EDITABLE_STATES, TransitionError
from ...deploy.release import deploy_state, request_restart
from ...issues.store import CHANGED, revision
from ...orchestrator import artifacts as artifact_store
from ...orchestrator.budget import LIMITS
from ...orchestrator.merge import MergeError, merge_issue
from ...sandbox.base import SandboxError, confine
from .. import run_view
from ..auth import check_csrf, require_perm, require_user
from ..issue_view import build_timeline, is_live, run_rows
from ..present import run_active

router = APIRouter()


def render(request: Request, name: str, session: dict | None = None, status_code: int = 200, **ctx):
    ctx.update(session=session, csrf=(session or {}).get("csrf", ""), fx=request.app.state.fx)
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status_code)


async def form(request: Request, session: dict = Depends(require_user)) -> dict:
    """The posted fields, CSRF-checked. As a dependency (after the route's permission) it lets a route that runs git or
    a merge be a plain `def`, which runs in the threadpool instead of blocking the event loop."""
    f = await request.form()
    check_csrf(session, f.get("csrf"))
    return dict(f)


def _same_file_key(path: str) -> str:
    """Case and Unicode form do not count: on macOS and Windows a new `Auth.py` lands on top of `auth.py`."""
    return unicodedata.normalize("NFC", path.casefold())


def protected_hits(files: list[str], protected: list[str]) -> list[str]:
    keys = [_same_file_key(p).rstrip("/") for p in protected]
    hits = []
    for f in files:
        k = _same_file_key(f)
        if any(k == p or k.startswith(p + "/") for p in keys):
            hits.append(f)
    return hits


def get_issue(request: Request, target: str, iid: str):
    fx = request.app.state.fx
    if target not in fx.stores:
        raise HTTPException(404, "unknown target")
    try:
        return fx.stores[target].get(iid)
    except KeyError:
        raise HTTPException(404, "no such issue")


def _issue_url(target: str, iid: str) -> str:
    """Always a path on this server: a fixed prefix, then each part percent-encoded as one segment."""
    return "/issues/" + quote(target, safe="") + "/" + quote(iid, safe="")


def back(target: str, iid: str, msg: str = "", err: str = ""):
    q = "&".join(p for p in (f"msg={quote(msg)}" if msg else "", f"err={quote(err)}" if err else "") if p)
    q = f"?{q}" if q else ""
    return RedirectResponse(_issue_url(target, iid) + q, status_code=303)


# ---------------------------------------------------------------- issues
ATTENTION = {  # status -> (what the human must do, link suffix); order = priority
    Status.IN_REVIEW: ("Review and merge", "/review"),
    Status.NEEDS_INFO: ("Answer the agent's question", ""),
    Status.PROPOSED: ("Accept or reject", ""),
    Status.BLOCKED: ("Unblock or retry", ""),
}
RECENT_LIMIT = 10


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session=Depends(require_user)):
    fx = request.app.state.fx
    issues = [i for store in fx.stores.values() for i in store.list()]
    order = list(ATTENTION)
    attention = sorted((i for i in issues if i.status in ATTENTION),
                       key=lambda i: (order.index(i.status), i.created, i.id))
    recent = sorted(issues, key=lambda i: (i.created, i.id), reverse=True)[:RECENT_LIMIT]
    counts = {s: sum(1 for i in issues if i.status == s) for s in (Status.IN_PROGRESS, Status.IN_REVIEW)}
    active_runs = [r for r in fx.db.list_runs(limit=30) if run_active(r)]
    return render(request, "dashboard.html", session, attention=attention, recent=recent, attention_map=ATTENTION,
                  costs={(i.target, i.id): fx.db.issue_cost(i.target, i.id) for i in recent},
                  n_in_progress=counts[Status.IN_PROGRESS], n_in_review=counts[Status.IN_REVIEW],
                  active_runs=active_runs, paused=fx.budget.paused, cost_today=fx.db.cost_today())


@router.get("/issues", response_class=HTMLResponse)
def issues_list(request: Request, session=Depends(require_user), target: str = "", status: str = "",
                origin: str = "", q: str = "", sort: str = "created", dir: str = "desc"):
    fx = request.app.state.fx
    rows = []
    for name, store in fx.stores.items():
        if target and name != target:
            continue
        for i in store.list():
            if status and i.status.value != status:
                continue
            if origin == "human" and i.is_agent_origin or origin == "agent" and not i.is_agent_origin:
                continue
            if q and q.lower() not in (i.title + " " + i.body).lower():
                continue
            rows.append(i)
    costs = {(i.target, i.id): fx.db.issue_cost(i.target, i.id) for i in rows}
    keys = {"id": lambda i: (len(i.id), i.id), "target": lambda i: i.target, "title": lambda i: i.title.lower(),
            "status": lambda i: i.status.value, "origin": lambda i: i.origin,
            "cost": lambda i: costs[(i.target, i.id)], "created": lambda i: i.created}
    sort = sort if sort in keys else "created"
    dir = "asc" if dir == "asc" else "desc"
    rows.sort(key=lambda i: (i.created, i.id), reverse=True)  # stable base order for ties
    rows.sort(key=keys[sort], reverse=dir == "desc")
    return render(request, "issues.html", session, issues=rows, statuses=[s.value for s in Status],
                  targets=list(fx.stores), f={"target": target, "status": status, "origin": origin, "q": q},
                  costs=costs, sort=sort, dir=dir)


@router.get("/issues/new", response_class=HTMLResponse)
def new_issue_page(request: Request, session=Depends(require_perm("issues.create"))):
    return render(request, "issue_new.html", session, targets=list(request.app.state.fx.stores))


@router.post("/issues/new")
def new_issue(request: Request, session=Depends(require_perm("issues.create")), f: dict = Depends(form)):
    fx = request.app.state.fx
    target = f.get("target", "")
    if target not in fx.stores:
        raise HTTPException(400, "unknown target")
    if f.get("accept") and "issues.triage" not in session["perms"]:  # accepting is gate 1: it needs its own permission
        raise HTTPException(403, "you do not have permission to accept issues")
    status = Status.ACCEPTED if f.get("accept") else Status.PROPOSED
    labels = [l.strip() for l in f.get("labels", "").split(",") if l.strip()]
    try:
        issue = fx.stores[target].create(title=f.get("title", ""), body=f.get("body", ""),
                                         actor=human(session["user"]), labels=labels, status=status)
    except (ValueError, TransitionError) as e:
        raise HTTPException(400, str(e))
    return RedirectResponse(_issue_url(target, issue.id), status_code=303)


@router.get("/issues/{target}/{iid}", response_class=HTMLResponse)
def issue_detail(request: Request, target: str, iid: str, session=Depends(require_user)):
    fx = request.app.state.fx
    issue = get_issue(request, target, iid)
    runs = fx.db.list_runs(target=target, issue_id=iid)
    questions = [c for c in issue.comments if c.kind == "question"]
    return render(request, "issue.html", session, issue=issue, timeline=build_timeline(fx.stores[target], issue, runs),
                  runs=run_rows(runs), cost=fx.db.issue_cost(target, iid), question=questions[-1] if questions else None,
                  rev=revision(issue), can_comment=may_comment(session, issue), can_edit=may_edit(session, issue),
                  msg=request.query_params.get("msg", ""), err=request.query_params.get("err", ""))


LIVE_PARTS = {"header": "_issue_header.html", "timeline": "_issue_timeline.html", "runs": "_issue_runs.html"}


@router.get("/issues/{target}/{iid}/live/{part}", response_class=HTMLResponse)
def issue_live(request: Request, target: str, iid: str, part: str, session=Depends(require_user)):
    """HTML fragments polled by the issue page (see static/live.js). `X-Live-Done: 1` tells it to stop polling."""
    if part not in LIVE_PARTS:
        raise HTTPException(404)
    fx = request.app.state.fx
    issue = get_issue(request, target, iid)
    runs = fx.db.list_runs(target=target, issue_id=iid)
    resp = render(request, LIVE_PARTS[part], session, issue=issue, cost=fx.db.issue_cost(target, iid),
                  timeline=build_timeline(fx.stores[target], issue, runs) if part == "timeline" else [],
                  runs=run_rows(runs))
    resp.headers["Cache-Control"] = "no-store"
    if not is_live(issue, runs):
        resp.headers["X-Live-Done"] = "1"
    return resp


# An agent reads these issues' text and comments with no further human decision in between.
AGENT_NEXT = frozenset({Status.ACCEPTED, Status.CHANGES_REQUESTED, Status.IN_PROGRESS})


def may_comment(session: dict, issue) -> bool:
    perms = session["perms"]
    return "issues.create" in perms and ("issues.triage" in perms or issue.status not in AGENT_NEXT)


def may_edit(session: dict, issue) -> bool:
    """A triager can edit any issue in an editable state; others only their own, while it is proposed."""
    perms, own = session["perms"], issue.status == Status.PROPOSED and issue.origin == human(session["user"])
    return issue.status in EDITABLE_STATES and "issues.create" in perms and ("issues.triage" in perms or own)


def stale(f: dict, issue) -> bool:
    """The form was opened on a version of the issue that is no longer current."""
    return f.get("rev", "") not in ("", revision(issue))


def _human_transition(request, session, issue, to: Status, reason: str = "", comment: str = "", kind: str = ""):
    """`issue` is what the route checked; the store refuses if it has changed since."""
    store = request.app.state.fx.stores[issue.target]
    try:
        store.transition(issue.id, to, actor=human(session["user"]), reason=reason, comment=comment, kind=kind,
                         expect=revision(issue))
    except (TransitionError, KeyError) as e:
        return back(issue.target, issue.id, err=str(e))
    return back(issue.target, issue.id, msg=f"Issue is now {to.value}")


@router.post("/issues/{target}/{iid}/accept")
def accept(request: Request, target: str, iid: str, session=Depends(require_perm("issues.triage")),
           f: dict = Depends(form)):
    issue = get_issue(request, target, iid)
    if stale(f, issue):
        return back(target, iid, err=CHANGED)
    reason = f.get("reason", "")
    return _human_transition(request, session, issue, Status.ACCEPTED, reason, reason, "decision")


@router.post("/issues/{target}/{iid}/reject")
def reject(request: Request, target: str, iid: str, session=Depends(require_perm("issues.triage")),
           f: dict = Depends(form)):
    """Gate 1, and also how queued work (accepted or changes requested) is cancelled."""
    issue = get_issue(request, target, iid)
    if issue.status == Status.IN_REVIEW:  # gate 2 has its own permission
        return back(target, iid, err="this issue is in review; decide on the review page")
    reason = f.get("reason", "")
    return _human_transition(request, session, issue, Status.REJECTED, reason, reason, "decision")


@router.post("/issues/{target}/{iid}/answer")
def answer(request: Request, target: str, iid: str, session=Depends(require_perm("issues.triage")),
           f: dict = Depends(form)):
    issue = get_issue(request, target, iid)
    if issue.status != Status.NEEDS_INFO or not f.get("answer", "").strip():
        return back(target, iid, err="nothing to answer")
    return _human_transition(request, session, issue, Status.ACCEPTED, comment=f["answer"], kind="answer")


@router.post("/issues/{target}/{iid}/retry")
def retry(request: Request, target: str, iid: str, session=Depends(require_perm("issues.triage")),
          f: dict = Depends(form)):
    """Human re-queues a blocked issue."""
    issue = get_issue(request, target, iid)
    if issue.status != Status.BLOCKED:
        return back(target, iid, err="issue is not blocked")
    to = Status.CHANGES_REQUESTED if issue.branch else Status.ACCEPTED
    return _human_transition(request, session, issue, to, "retry after block")


@router.post("/issues/{target}/{iid}/comment")
def comment(request: Request, target: str, iid: str, session=Depends(require_perm("issues.create")),
            f: dict = Depends(form)):
    issue = get_issue(request, target, iid)
    if not may_comment(session, issue):
        raise HTTPException(403, "an agent acts on this issue next, so commenting needs permission to accept issues")
    if not f.get("body", "").strip():
        return back(target, iid, err="a comment cannot be empty")
    try:
        request.app.state.fx.stores[target].comment(iid, author=human(session["user"]), body=f["body"],
                                                    expect=revision(issue))
    except (TransitionError, KeyError) as e:
        return back(target, iid, err=str(e))
    return back(target, iid, msg="Comment added")


@router.post("/issues/{target}/{iid}/edit")
def edit(request: Request, target: str, iid: str, session=Depends(require_perm("issues.create")),
         f: dict = Depends(form)):
    issue = get_issue(request, target, iid)
    if issue.status not in EDITABLE_STATES:
        return back(target, iid, err=f"an issue that is {issue.status.value} cannot be edited")
    if not may_edit(session, issue):
        raise HTTPException(403, "you can edit only your own issues, and only while they are proposed")
    if stale(f, issue):
        return back(target, iid, err=CHANGED)
    try:
        request.app.state.fx.stores[target].edit(iid, actor=human(session["user"]), title=f.get("title"),
                                                 body=f.get("body"), expect=revision(issue))
    except (ValueError, TransitionError, KeyError) as e:
        return back(target, iid, err=str(e))
    return back(target, iid, msg="Issue saved")


# ---------------------------------------------------------------- review
@router.get("/issues/{target}/{iid}/review", response_class=HTMLResponse)
def review_page(request: Request, target: str, iid: str, session=Depends(require_user)):
    fx = request.app.state.fx
    issue = get_issue(request, target, iid)
    if issue.status != Status.IN_REVIEW:
        return back(target, iid, err="issue is not in review")
    repo = fx.repos[target]
    repo.sync()
    head = repo.remote_head(issue.branch) or ""
    files = repo.changed_files(issue.branch) if head else []
    diff = repo.diff(issue.branch) if head else ""
    impl_runs = [r for r in fx.db.list_runs(target=target, issue_id=iid, role="implement") if r["head_sha"] == issue.head_sha]
    arts = [artifact_store.describe(a) for a in fx.db.list_artifacts(impl_runs[0]["id"])] if impl_runs else []
    from .. import diffview
    dfiles = diffview.parse_diff(diff)
    return render(request, "review.html", session, issue=issue, diff=diff, files=files, head=head,
                  dfiles=dfiles, dstats=diffview.stats(dfiles), visible=diffview.visible,
                  impl=impl_runs[0] if impl_runs else None,
                  artifacts=arts, artifact_run=impl_runs[0]["id"] if impl_runs else "",
                  stale=head != issue.head_sha,
                  hits=protected_hits(files, fx.cfg.targets[target].protected_paths),
                  test_output=(impl_runs[0]["test_output"] if impl_runs else ""),
                  runs=fx.db.list_runs(target=target, issue_id=iid),
                  reviews=[c for c in issue.comments if c.kind == "review"],
                  plans=[c for c in issue.comments if c.kind == "plan"],
                  err=request.query_params.get("err", ""))


def _review_err(target: str, iid: str, err: str):
    return RedirectResponse(_issue_url(target, iid) + "/review?err=" + _q(err[:400]), status_code=303)


@router.post("/issues/{target}/{iid}/merge")
def approve(request: Request, target: str, iid: str, session=Depends(require_perm("review.merge")),
            f: dict = Depends(form)):
    with request.app.state.claims.take(target, (target, iid)) as free:  # one merge at a time per target
        if not free:
            return _review_err(target, iid, "A merge is already running for this target. Try again when it is done.")
        if get_issue(request, target, iid).status != Status.IN_REVIEW:
            return back(target, iid, err="issue is not in review")
        try:
            sha = merge_issue(request.app.state.fx, target, iid, f.get("sha", ""), human(session["user"]))
        except MergeError as e:
            return _review_err(target, iid, str(e))
    fx = request.app.state.fx
    note = f"Merged; main is now {sha[:8]}"
    if fx.cfg.targets[target].is_factory and not fx.cfg.deploy.enabled:
        note += (". Deploys are off ([deploy] enabled = false), so the running factory is unchanged. To deploy this "
                 f"by hand, run `factory release {sha[:12]}` and restart the factory.")
    elif fx.cfg.targets[target].is_factory:  # merge_issue has asked the supervisor to deploy it
        request.app.state.auth.users.audit(human(session["user"]), "deploy_requested", sha[:12], f"issue {target}/{iid}")
        if not deploy_state(fx.cfg.data_dir)["online"]:
            return back(target, iid, err=note + ". No supervisor has reported status, so this merge may not be "
                        "deployed: start one with `factory supervise`. A supervisor started before deploy status "
                        "existed still deploys it, but must be restarted by hand to report progress.")
        note += ". The factory is redeploying itself; progress is shown at the top of every page."
    return back(target, iid, msg=note)


def _q(s: str) -> str:
    return quote(s)


def _review_decision(request, session, target: str, iid: str, to: Status, reason: str, kind: str):
    issue = get_issue(request, target, iid)
    if not reason.strip():
        return _review_err(target, iid, "A reason is required")
    with request.app.state.claims.take((target, iid)) as free:  # not while this issue is being merged
        if not free:
            return _review_err(target, iid, "This issue is being merged. Try again when the merge has finished.")
        if issue.status != Status.IN_REVIEW:
            return back(target, iid, err="issue is not in review")
        return _human_transition(request, session, issue, to, reason, reason, kind)


@router.post("/issues/{target}/{iid}/request-changes")
def request_changes(request: Request, target: str, iid: str, session=Depends(require_perm("review.merge")),
                    f: dict = Depends(form)):
    return _review_decision(request, session, target, iid, Status.CHANGES_REQUESTED, f.get("reason", ""), "feedback")


@router.post("/issues/{target}/{iid}/reject-review")
def reject_review(request: Request, target: str, iid: str, session=Depends(require_perm("review.merge")),
                  f: dict = Depends(form)):
    return _review_decision(request, session, target, iid, Status.REJECTED, f.get("reason", ""), "decision")


# ---------------------------------------------------------------- runs
@router.get("/runs", response_class=HTMLResponse)
def runs_list(request: Request, session=Depends(require_user), role: str = "", state: str = ""):
    return render(request, "runs.html", session, **run_view.runs_list_context(request.app.state.fx, role, state))


@router.get("/runs/live/list", response_class=HTMLResponse)
def runs_list_live(request: Request, session=Depends(require_user), role: str = "", state: str = ""):
    """Live fragment for the runs list; declared before ``/runs/{run_id}``. Polling stops once nothing is running."""
    ctx = run_view.runs_list_context(request.app.state.fx, role, state)
    resp = render(request, "_runs_rows.html", session, **ctx)
    if not ctx["running_count"]:
        resp.headers["X-Live-Done"] = "1"
    return resp


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(request: Request, run_id: str, session=Depends(require_user)):
    ctx = run_view.run_detail_context(request.app.state.fx, run_id)
    if not ctx:
        raise HTTPException(404)
    return render(request, "run.html", session, **ctx)


@router.get("/runs/{run_id}/live", response_class=HTMLResponse)
def run_live(request: Request, run_id: str, session=Depends(require_user)):
    """Live fragment: header, stats and the activity feed. ``X-Live-Done`` once the run has finished."""
    ctx = run_view.run_detail_context(request.app.state.fx, run_id)
    if not ctx:
        raise HTTPException(404)
    resp = render(request, "_run_live.html", session, **ctx)
    if not ctx["rv"]["active"]:
        resp.headers["X-Live-Done"] = "1"
    return resp


@router.post("/runs/{run_id}/stop")
async def stop_run(request: Request, run_id: str, session=Depends(require_perm("controls.manage"))):
    """A human asks an in-progress run to stop; it ends at its next step boundary (a step already underway finishes)."""
    await form(request, session)
    db = request.app.state.fx.db
    if not db.get_run(run_id):
        raise HTTPException(404, "no such run")
    db.request_stop(run_id)
    return RedirectResponse("/runs/" + quote(run_id, safe=""), status_code=303)


@router.post("/runs/{run_id}/rerun")
async def rerun(request: Request, run_id: str, session=Depends(require_perm("issues.triage"))):
    """A human asks for a failed triage or review to run again now; the scheduler starts it on its next tick."""
    await form(request, session)
    db = request.app.state.fx.db
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "no such run")
    if not db.request_rerun(run_id):
        return RedirectResponse("/runs/" + quote(run_id, safe=""), status_code=303)
    return back(run["target"], run["issue_id"], msg="The run will start again shortly")


@router.get("/runs/{run_id}/artifacts/{path:path}")
def artifact(request: Request, run_id: str, path: str, session=Depends(require_user)):
    """Serve a file an agent's run produced. The file is untrusted (it came out of the sandbox), and this is the
    admin origin: only raster images are shown inline; everything else is an opaque download, and a CSP
    sandbox plus nosniff stop the browser from ever treating it as a page."""
    fx = request.app.state.fx
    recorded = fx.db.get_artifact(run_id, path)
    if not recorded:
        raise HTTPException(404)
    # Build the path from the database's record, not from the URL.
    root = artifact_store.artifact_dir(fx.cfg.data_dir, recorded["run_id"])
    try:
        f = confine(root, recorded["path"])
    except SandboxError:
        raise HTTPException(404)
    if not f.is_file():
        raise HTTPException(404)
    image = artifact_store.IMAGE_TYPES.get(f.suffix.lower())
    return FileResponse(f, media_type=image or "application/octet-stream", filename=f.name,
                        content_disposition_type="inline" if image else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                                 "Content-Security-Policy": "default-src 'none'; sandbox"})


# ---------------------------------------------------------------- feedback
@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request, session=Depends(require_user), status: str = "", category: str = ""):
    from ...core.db import FEEDBACK_CATEGORIES
    items = request.app.state.fx.db.list_feedback(status or None, category or None)
    return render(request, "feedback.html", session, items=items, categories=FEEDBACK_CATEGORIES,
                  f={"status": status, "category": category})


@router.post("/feedback/add")
async def feedback_add(request: Request, session=Depends(require_perm("feedback.manage"))):
    fx = request.app.state.fx
    f = await form(request, session)
    if f.get("text", "").strip():
        fx.db.add_feedback(run_id="", role=human(session["user"]), target=f.get("target") or fx.cfg.factory_target,
                           issue_id="", category=f.get("category", "other"), text=f["text"])
    return RedirectResponse("/feedback", status_code=303)


@router.post("/feedback/{fid}/dismiss")
async def feedback_dismiss(request: Request, fid: int, session=Depends(require_perm("feedback.manage"))):
    f = await form(request, session)
    request.app.state.fx.db.set_feedback_status([fid], "dismissed", reason=f.get("reason") or "dismissed by human")
    return RedirectResponse("/feedback", status_code=303)


# ---------------------------------------------------------------- controls
@router.get("/controls", response_class=HTMLResponse)
def controls(request: Request, session=Depends(require_user)):
    fx = request.app.state.fx
    in_progress = sum(len(store.list(Status.IN_PROGRESS)) for store in fx.stores.values())
    return render(request, "controls.html", session, paused=fx.budget.paused, release=fx.release,
                  limits={n: fx.budget.limit(n) for n in LIMITS}, cost_today=fx.db.cost_today(),
                  deploy=deploy_state(fx.cfg.data_dir), deploy_enabled=fx.cfg.deploy.enabled, in_progress=in_progress,
                  hooks=fx.cfg.hooks, deliveries=fx.db.list_hook_deliveries(15),
                  err=request.query_params.get("err", ""), msg=request.query_params.get("msg", ""))


@router.get("/deploy/status")
def deploy_status(request: Request, session=Depends(require_user)):
    """Polled by the page banner: what the supervisor is doing, and which release this server is."""
    fx = request.app.state.fx
    return JSONResponse({**deploy_state(fx.cfg.data_dir), "release": fx.release},
                        headers={"Cache-Control": "no-store"})


@router.post("/controls/restart")
async def restart(request: Request, session=Depends(require_perm("deploy.restart"))):
    await form(request, session)
    fx = request.app.state.fx
    d = deploy_state(fx.cfg.data_dir)
    if not d["online"]:
        err = ("No supervisor has reported status, so the factory cannot be restarted from here. Start one with "
               "`factory supervise`, or restart an older one by hand so it reports status.")
        return RedirectResponse(f"/controls?err={_q(err)}", status_code=303)
    if d["active"] or not request_restart(fx.cfg.data_dir, fx.release, by=human(session["user"])):
        return RedirectResponse(f"/controls?err={_q('A deploy or restart is already in progress.')}", status_code=303)
    request.app.state.auth.users.audit(human(session["user"]), "restart_requested", fx.release)
    return RedirectResponse(f"/controls?msg={_q('Restart requested. The page will reload when the factory is back.')}",
                            status_code=303)


@router.post("/controls/hook-test")
async def hook_test(request: Request, session=Depends(require_perm("controls.manage"))):
    """Send a sample event to every configured hook (they all receive it, whatever they subscribe to)."""
    await form(request, session)
    fx = request.app.state.fx
    if not fx.cfg.hooks:
        return RedirectResponse(f"/controls?err={_q('No hooks are configured.')}", status_code=303)
    fx.events.emit({"event": "test", "target": next(iter(fx.cfg.targets)), "title": "Test event from the factory"})
    return RedirectResponse(f"/controls?msg={_q('Test event sent. Results appear under Event hooks.')}", status_code=303)


@router.post("/controls/pause")
async def pause(request: Request, session=Depends(require_perm("controls.manage"))):
    f = await form(request, session)
    request.app.state.fx.budget.set_paused(f.get("paused") == "1")
    return RedirectResponse("/controls", status_code=303)


@router.post("/controls/budget")
async def set_budget(request: Request, session=Depends(require_perm("controls.manage"))):
    f = await form(request, session)
    fx = request.app.state.fx
    try:  # all or nothing: an invalid value (NaN, inf, negative, fractional count) stores none of them
        fx.budget.set_limits({n: f[n].strip() for n in LIMITS if f.get(n, "").strip()})
    except ValueError as e:
        return RedirectResponse(f"/controls?err={_q(str(e))}", status_code=303)
    return RedirectResponse("/controls", status_code=303)
