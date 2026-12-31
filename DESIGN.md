# Software Factory — Design

A baseline, self-improving software factory in Python. Agents turn *accepted issues* into *reviewed branches*. Humans make exactly two decisions: **is this issue worth fixing?** and **is this change safe to merge?** Everything else is automated. The factory treats its own source code as just another project, so it improves itself the same way it improves the project it was deployed for.

## 1. Principles

1. **Two human gates, enforced by code, not by prompts.** Agents cannot transition an issue to `accepted` or `merged`; only the authenticated web layer can.
2. **Git is the source of truth.** Issues, code, and history live in four git repos. SQLite holds what does not belong in git: runs and their transcripts, usage, feedback, budget overrides, users, signed-out sessions, the audit log and hook deliveries. There is no job queue; work is derived from issue state.
3. **The factory is a target like any other.** One `Target` abstraction, two instances (`project`, `factory`). No special-case self-improvement code path.
4. **LLM provider is a plug-in.** Nothing outside `factory/llm/` imports a provider SDK.
5. **Small trusted kernel.** The gate logic, auth, sandbox, budget and supervisor are "protected paths": agent changes touching them get extra scrutiny at review.
6. **Simple first.** One process, SQLite, server-rendered HTML, subprocess `git`.

## 2. The four repos

| Repo | Contents | Written by |
|---|---|---|
| `factory` | This codebase (what is deployed) | agents (branches) → human merge |
| `project` | The software being built | agents (branches) → human merge |
| `factory-issues` | Issues about the factory | humans, agents, via `IssueStore` |
| `project-issues` | Issues about the project | humans, agents, via `IssueStore` |

Configured in `factory.toml` as two targets:

```toml
[targets.project]
code_repo   = "/srv/repos/project.git"
issues_repo = "/srv/repos/project-issues.git"
test_cmd    = "pytest -q"
protected_paths = []

[targets.factory]
code_repo   = "/srv/repos/factory.git"
issues_repo = "/srv/repos/factory-issues.git"
test_cmd    = "pytest -q && python -m factory.smoke"
sandbox     = { image = "factory-sandbox-self:latest" }
protected_paths = ["src/factory/core/statemachine.py", "src/factory/core/models.py",
                   "src/factory/core/config.py", "src/factory/core/users.py",
                   "src/factory/issues/store.py", "src/factory/orchestrator/merge.py",
                   "src/factory/orchestrator/budget.py", "src/factory/vcs/",
                   "src/factory/web/app.py", "src/factory/web/auth.py", "src/factory/web/mail.py",
                   "src/factory/web/routes/", "src/factory/sandbox/", "docker/",
                   "src/factory/agents/prompts/common.md", "src/factory/deploy/"]
```

Remotes can be local bare repos, or GitHub/GitLab used as dumb git hosts. The factory needs only `clone/fetch/push/merge`; review happens in our own UI, so no forge API is required.

## 3. Issue model

Directory per issue in the issues repo:

```
issues/0042/issue.md           # YAML frontmatter (id, title, origin, status, labels, created) + markdown body
issues/0042/comments/0001.md   # one file per comment / agent note / review feedback (frontmatter: author, kind)
```

`origin` is `human:<user>` or `agent:<role>:<run_id>`. `status` lives in the `issue.md` frontmatter. There is no separate event log: **git history is the audit trail.** A single writer (`IssueStore`, serialized by a file lock) makes one commit per change, so there are no merge conflicts; humans can still read the repo directly.

### Commit message format

Every `IssueStore` commit is structured so history can be parsed, for example to build the issue timeline. (Future work: index it into SQLite for reports such as time in state.)

```
issue(0042): proposed -> accepted

Issue: 0042
Action: transition            # create | transition | comment | edit
From: proposed
To: accepted
Actor: human:ben              # human:<user> | agent:<role>:<run_id> | orchestrator
Reason: valid, reproducible   # required for reject / request-changes
Run: r_20261209_0031          # optional
Branch: agent/0042-fix-login  # optional
Head-SHA: 3f9c2ab             # on in_review / merged
Fields: title, body           # on edit
```

The subject is human-readable; the trailers are the machine-readable record (git trailer syntax, readable with `git log --format=%(trailers)`). `IssueStore` is the only code that writes these commits, and it rejects a transition whose `Actor` class is not allowed by the state machine. It collapses line breaks and control characters in the subject and in every trailer value to a space, so text from a user or an agent cannot forge a trailer. The human-decision audit (who accepted, who merged, and the SHA they reviewed) is therefore just `git log --grep '^Action: transition'`. Commits to the issues repo are never rewritten or force-pushed. A change counts once it is committed: a push that fails is sent with the next sync. Whoever takes the store lock first discards what a killed or failed write left uncommitted, including git's lock files.

### State machine (`core/statemachine.py`)

```
          human             orchestrator              orchestrator               human
proposed ─accept→ accepted ─claim→ in_progress ─tests pass, push→ in_review ─approve→ merged
                                        ▲                             │
                                        └─claim─ changes_requested ◄──┘ request changes (human)
```

Two more states wait for a human. `needs_info` handles under-specified issues (see §4.2.3), and `blocked` holds issues whose run failed or was stopped:

```
in_progress ─agent asks question→ needs_info ─human answers→ accepted
in_progress ─run failed or stopped→ blocked ─human re-queues→ accepted, or changes_requested if it has a branch
```

A human can reject an issue, with a reason, in every open state except `in_progress`:

```
proposed | accepted | changes_requested | needs_info | blocked | in_review ─human rejects→ rejected
```

Each transition declares which **actor class** may perform it (`human`, `orchestrator`, `agent`). Gates:

- `proposed → accepted|rejected`: `human` only (validity decision).
- `in_progress → needs_info`: `agent`/`orchestrator` only (asks a clarifying question as a comment).
- `needs_info → accepted`: `human` only (answering; the issue is re-queued with the answer in context).
- `accepted|changes_requested → rejected`: `human` only, reason required (cancels queued work). The claim takes the same store lock, so either the cancel or the claim wins, never both.
- `in_review → merged`: `human` only, performed by the server (see §7).

A comment that explains a transition (a decision, an answer) is written under the same lock, and not at all if the transition is refused.

Agents act on an issue's text, so changing it is gated too. Only a `human` may edit an issue, and only while it is `proposed`, `needs_info` or `blocked`, where a human must decide again before an agent acts on it. The author can edit their own issue while it is `proposed`; every other edit needs the triage permission. Accepting is refused if the title, description or human comments changed after the page was opened. The title is fixed once the issue has a branch, because the branch is named after it.

Agent-created issues always enter as `proposed`. Admins creating an issue in the UI get a "create and accept" checkbox (creating it *is* their validity decision; recorded as such in the commit trailers: `Action: create`, `To: accepted`, `Actor: human:<user>`).

## 4. Components

```
src/factory/
  core/          config.py  models.py  statemachine.py  db.py  users.py  events.py  files.py
  llm/           types.py  base.py  registry.py  pricing.py  providers/{anthropic,openai,fake}.py
  issues/        store.py            # git-backed IssueStore
  vcs/           git.py  worktree.py # subprocess git, one worktree per run
  sandbox/       base.py  docker.py  local.py  process.py   # tool execution isolation
  agents/        loop.py  tools.py  context.py  roles/{triage,implement,review,retro}.py
                 prompts/            # one markdown prompt per role, see §4.2.2
                   common.md  triage.md  implement.md  review.md  retro.md
                 prompts.py          # loader / renderer
  orchestrator/  scheduler.py  runs.py  merge.py  budget.py  artifacts.py
  web/           app.py  auth.py  mail.py  routes/  templates/  static/   # FastAPI + Jinja2
  deploy/        supervisor.py  release.py
  cli.py  runtime.py                 # the `factory` command; wiring of config, stores, repos and models
  smoke.py                           # end-to-end check against a toy project
docker/                              # sandbox images
tests/
```

### 4.1 LLM abstraction (`factory/llm`)

Provider-neutral types and a tiny protocol. The **tool-use loop lives in the agent, not in the provider**, so providers only translate one request/response.

```python
@dataclass
class Message:  role: Literal["user","assistant","tool"]; content: list[Block]   # text | tool_call | tool_result | provider
@dataclass
class ToolSpec: name: str; description: str; json_schema: dict
@dataclass
class LLMResponse: message: Message; stop_reason: str; usage: Usage; detail: str   # tokens in/out, cost est.

class LLMClient(Protocol):
    def complete(self, *, system: str, messages: list[Message],
                 tools: list[ToolSpec] = (), max_tokens: int = 4096,
                 temperature: float | None = None) -> LLMResponse: ...
```

- `registry.py` maps `"anthropic:<model>"`, `"openai:<model>"`, `"fake:<script>"` to constructors; providers register via entry points so third-party packages can add more.
- Config chooses a model **per role** (`triage = "openai:..."`, `implement = "anthropic:..."`). `[max_output_tokens]` sets the longest reply per role.
- A `ProviderBlock` carries reply content that only its own provider understands, such as signed thinking. The loop sends it back unchanged and other adapters skip it.
- `FakeLLM` replays scripted/recorded transcripts. It powers unit tests and `factory.smoke`, so the whole factory is testable offline.
- A unit test fails if anything outside `llm/providers/` imports a provider SDK. The built-in adapters use plain HTTP.
- Retries/backoff, rate-limit handling and usage accounting live in a wrapper (`MeteredClient`) that feeds `budget.py`.

### 4.2 Agent loop and roles

`agents/loop.py`: generic loop — call LLM → execute tool calls → append results → stop on `finish` tool, step limit, or budget exhaustion. Tool calls in a reply that was cut off at the output limit are not run: the agent is told to take smaller steps, and the third cut-off reply in a row ends the run. A refusal or a full context window ends it at once. Every step is persisted to the run log.

Tools: `run_command` and `run_tests` run in the sandbox. `read_file`, `list_dir`, `search`, `view_image`, `write_file` and `apply_patch` run on the host, confined to the run's worktree. They load no file over 5 MB (`read_file` still reads a line range of one), and `search` matches in a process of its own, which is killed after 10 seconds, so that no pattern can freeze the server. The others are `post_plan` (a comment on the issue), `create_issue` (→ `proposed` only), `ask_question` (→ `needs_info`, §4.2.3), `give_feedback` (see §4.2.1), `dismiss_feedback` (Retro only) and `finish`. No tool can touch the issues state machine except `create_issue` and `ask_question`, and neither can reach `accepted` or `merged`.

Roles:

| Role | Trigger | Output |
|---|---|---|
| **Triage** | new `proposed` issue | advisory note on the issue: duplicate? reproducible? scope/risk estimate. Does *not* decide. |
| **Implement** | `accepted` issue claimed by scheduler | commits on branch `agent/<id>-<slug>`; tests run; issue → `in_review` |
| **Review** (advisory) | issue enters `in_review` | review notes on the diff, shown beside the human review UI |
| **Retro** | schedule / on repeated failures / feedback backlog threshold | analyzes run logs **and agent feedback**, files improvement issues in `factory-issues` (and tooling pain points in `project-issues`) |

#### 4.2.1 Agent → Retro feedback channel

Agents are the ones who hit the friction (a confusing tool, a vague prompt, missing context, a flaky test command), so they get a cheap, low-ceremony way to say so without filing an issue.

- **Tool:** `give_feedback(category, text, severity?, step_ref?)`, available to every role. `category` is one of `tool_problem | prompt_unclear | missing_context | slow_or_costly | process | suggestion | other`. The loop also prompts for an optional feedback field on `finish`, so end-of-run reflection is the default habit.
- **Storage:** a `feedback` table in SQLite (runtime state): `id, run_id, role, target, issue_id, category, severity, text, step_ref, status (new|clustered|dismissed), retro_run_id, created`. `step_ref` points into the run transcript, for whoever follows it up.
- **Not an issue, not a gate.** Feedback never enters the issue state machine and never needs human action. It is raw input to Retro only.
- **Consumption:** Retro reads `new` feedback together with a one-line summary of each run that finished since the last retro, clusters it (many agents hitting the same tool problem is strong signal), and either files a single `proposed` issue citing the feedback ids and run ids, or marks items `dismissed` with a reason. Items it leaves untouched are dismissed when it finishes. (Future work: let Retro read transcripts.) Humans still accept or reject the resulting issue as usual.
- **Closing the loop:** when a Retro-filed issue is later rejected (reason in the commit trailers) or merged, Retro sees that on its next run, so it learns what humans consider worth fixing. (Future work: show agents in later runs that their feedback was "fixed in release X".)
- **Safeguards:** feedback text is untrusted data. It may quote project files, so Retro's prompt treats it as evidence, never as instructions. Per-run and per-day caps limit volume, and exact duplicates are collapsed. Issues that Retro files count towards the daily cap on agent-created issues.
- **UI:** a *Feedback* page lists items, filtered by status and category, with a *Dismiss* action for humans and an "Add feedback" form so humans can feed Retro too. (Future work: a filter by cluster.)

#### 4.2.2 Role prompts (`agents/prompts/*.md`)

Each agent type has its own system prompt, written for that job and stored as a markdown file in the **factory repo**. Prompts are code: versioned, diffed and reviewed like any other change.

- **One file per role**: `triage.md`, `implement.md`, `review.md`, `retro.md`, plus `common.md` (shared rules every agent gets: the trust boundary, how to use `give_feedback` and `create_issue`, output conventions). New roles add a new file and a role module.
- **Composition**: the system prompt is `common.md` + the role file + any role-specific sections injected by `ContextBuilder` (target `AGENTS.md`, test command, protected paths). Role files say what the agent's job is, what good output looks like, what it must not do, and when to stop or ask.
- **Templating**: plain `{{variable}}` substitution only (target name, test command, step limits); no logic in prompts. Missing variables fail loudly at load time.
- **Front matter** in each file: `role`, `version`, `tools` (the tool allowlist for the role), and optionally a preferred `model_hint` (read but not used yet: `[models]` decides). The loop enforces the tool allowlist, so a Review agent cannot be given `write_file` by editing prompt text alone.
- **Prompt version is recorded on every run** (file path + git SHA of the factory release), so changes in outcomes can be traced to prompt changes, and Retro can compare runs before and after a prompt edit.
- **Self-improvement**: because they are plain files, prompt edits are the cheapest, lowest-risk factory improvements, and flow through the normal factory-issue → branch → human review → merge path. The deployed factory reads prompts from the current release, so a merged prompt change takes effect after the normal deploy.
- **Protection**: `common.md` carries the trust-boundary rules, so it is added to the factory target's `protected_paths`; changes to it get the extra review warning. Role prompts are unprotected by default.
- **Tests**: a unit test loads every prompt, checks front matter and variables, and asserts each role's tool allowlist excludes anything outside its remit. The smoke test runs each role against `FakeLLM` using the real prompt files.

#### 4.2.3 Context assembly (`agents/context.py`)

A fresh Implement agent knows nothing about the project, so a `ContextBuilder` assembles what it needs. Principle: **give it a map and the task, let it fetch details with tools**; do not stuff the repo into the prompt.

Layers, in priority order (truncated from the bottom when over the token budget; an issue too long on its own loses older comments, agents' before humans'):

1. **Task**: the issue body, all comments, the Triage note, the human's accept reason. On retry: the prior attempt's summary and failure output. On `changes_requested`: the reviewer's feedback plus the existing branch diff. After `needs_info`: the human's answer.
2. **Standing project knowledge**: `AGENTS.md` at the target repo root (what the project is, architecture, conventions, glossary, how to build and test, what not to touch), plus an index of `docs/` (agents read individual docs on demand). Versioned and reviewed like code; agents may propose edits via normal issues; for a new project a human writes v1 (or a bootstrap issue has an agent draft it for review).
3. **Code map**: generated each run from the worktree: file tree plus a symbol outline (classes/functions per file, via `ast`, Python only; other languages via tree-sitter are future work). Gives orientation at a few thousand tokens.
4. **History**: `git log` for paths the issue mentions, and up to three similar merged issues (keyword overlap over the issues repo) with the start of their description. (Future work: their merged diffs as worked examples.)
5. **Run parameters**: `test_cmd`, `build_cmd`, protected paths, step limit.

Behaviors:

- **Plan first.** The Implement role begins with a planning phase: files to change, approach, test plan. The plan is posted as a comment on the issue (so the human can spot misunderstandings and it appears at review), then execution begins. The prompt asks for the plan; nothing enforces it. (Future work: for large tasks, a running summary in place of the full transcript.)
- **Asking for clarification.** If the issue is too vague to act on safely, the agent calls `ask_question(text)`: it posts a comment and the issue moves to `needs_info`, the run ends without spending more budget, and the question shows in the UI as awaiting a human. When a human answers, the issue returns to `accepted` and is re-queued with the answer in context. Triage also flags missing information *before* a human accepts, to catch vague issues earlier.
- **Transparency.** The exact assembled context (layer sizes, files included, truncations) is recorded in the run log. A bad outcome can then be classified as a context failure or a model failure. (Future work: show it to Retro, so that it can see which layers matter.)
- **Learning.** `give_feedback(category="missing_context")` from any agent flows to Retro (§4.2.1), which can turn it into edits to `AGENTS.md`, `docs/`, or the context builder itself.
- **Config**: per-target `[context]` section: `knowledge_files`, `max_tokens`, `include_similar_issues`, `code_map = "ast" | "none"`.
- **Tests**: unit tests for budget truncation order and determinism; the smoke test checks the context for a known fixture issue includes the expected layers.
- **Not built yet**: that smoke test check. `tests/test_context.py` checks the layers today.

### 4.3 Orchestrator

A loop in the web process (a thread with a worker pool; can be split into its own process later):

1. Poll the issue repos and derive the work from issue state. Nothing is indexed or queued, so a tick can be repeated safely.
2. Claim next `accepted` issue per target (concurrency limit per target, default 1 for the factory target).
3. Create a fresh worktree on a new branch from `main`; run Implement; run `test_cmd`; if red, loop up to N attempts feeding failures back. A rework starts from the existing branch with current `main` merged in on the host; conflict markers are left for the agent to resolve.
4. Push branch, record head SHA, move issue to `in_review` (or `blocked` with a failure summary). Only a run that called `finish`, left no conflict markers and added something to the branch is pushed. A model error blocks the issue at once; other attempts are used up first.
5. Enforce budgets: max tokens/cost per run, per day, per target; max agent-created issues per day; kill switch in UI.
6. Retry failed Triage, Review and Retro runs with growing delays read from the runs table. After the last retry a human can start a triage or review again from the issue page.
7. Clean up after merged and rejected issues, if configured. `delete_closed_branches` deletes the issue's `agent/*` branch on the remote if its head is still the recorded one. `artifact_keep_days` deletes its run artifacts after that many days. By default both are kept.

At startup, runs that were still going are marked `interrupted` and their issues `blocked`. If the issue host is down, the server starts anyway and blocks them once it can. A job that ends without being able to record its result leaves its issue to the next tick, which blocks it.

### 4.4 Sandbox

Tool execution runs in a Docker container with the worktree mounted, no network (or an allowlist for package mirrors), CPU/mem/time limits, and **no credentials**. LLM calls and git pushes happen in the host orchestrator, so keys never enter the container. `test_cmd` also runs in a fresh worktree at merge (§7), so the image must contain everything it needs: `docker/sandbox.Dockerfile` is the generic image, `docker/factory.Dockerfile` the one for the factory target. Only the first and last part of a command's output is kept, and a command that prints more than 64 MB is killed. A container also ends itself shortly after its time limit, in case the factory that started it is gone, and at startup the factory removes the containers and worktrees an earlier process left. Git commands on the host have time limits too. `local.py` (unsandboxed) exists for tests only and refuses to start unless `FACTORY_ALLOW_UNSAFE=1`.

### 4.4.1 Event hooks (`core/events.py`)

The one outbound integration seam. `IssueStore` calls an `on_event` callback after each committed create, transition or comment, and the scheduler raises `budget.cap_hit` when a daily cap starts blocking a target (on the edge, not every tick). `EventBus` matches events against `[[hooks]]` in `factory.toml` and runs each hook's argv (no shell) with the event as JSON on stdin, on one background thread.

- **Subscriptions:** event types, `attention` (the issue entered `proposed`, `needs_info`, `in_review` or `blocked`, or a cap was hit), or `to:<status>`.
- **Payload:** `event, target, issue, title, from, to, actor, reason, run, head_sha, kind, attention, time, url`. Never the issue body or comments. `url` needs `server.public_url`.
- **Trust:** hooks come only from human-owned config, run on the host with a minimal environment plus the hook's own `env`, and are outbound only: they cannot change issue state. Payload text is untrusted data and only ever travels on stdin.
- **Failure:** best effort, at most once. A slow hook is killed (whole process group) at `timeout_seconds`; failures are logged to `hook_deliveries` (last 500, shown on Controls) and never block the store or the orchestrator. CLI commands and a stopping server wait for queued deliveries, for a limited time.

### 4.5 Web UI (`factory/web`)

FastAPI + Jinja2, with a few small scripts that refresh the live parts of a page (future work: HTMX); everything except `/login` (and `/healthz`) requires a signed-in user with the permission for that route.

- **Dashboard** — what waits for a human, recent issues, active runs, cost today.
- **Issues** — one list across all targets; filter by target, status, origin (human/agent); search.
- **New issue** — title, body, target, labels, optional "create and accept".
- **Issue detail** — body, timeline (rendered from the issue's git history: transitions and comments, with actor and reason), runs and costs. Triage buttons when `proposed`: *Accept* / *Reject (reason required)*. When `needs_info`: the agent's question with an answer box that re-queues the issue. When `accepted` or `changes_requested`: *Cancel issue (reason required)*. Comment and edit forms, subject to the edit rules in §3; commenting needs `issues.create`, plus `issues.triage` once an agent acts on the issue next (`accepted`, `changes_requested`, `in_progress`).
- **Review** (when `in_review`) — diff of branch vs `main`, test output, advisory agent review, protected-path warnings, run transcript link. Buttons: *Approve & merge*, *Request changes* (comment → back to `accepted`/in_progress with feedback), *Reject*. One merge runs at a time per target, in a worker thread so the UI keeps answering. A second approval is refused, not queued, and so is any other decision on an issue that is being merged.
- **Runs** — transcripts, token/cost, outcome.
- **Controls** — pause/resume orchestrator, budgets, current deployed factory version, supervisor status and a restart button (`deploy.restart`; runs in progress are interrupted and their issues marked `blocked`), recent hook deliveries.
- **Feedback**, **Users**, **Audit** and **Account** — see §4.2.1 and Auth below.

Auth: users live in the `users` table (argon2 hashes); the config/env admin hash only seeds the first admin. Sign-in is password then an emailed 6-digit code (`[auth] two_factor`); the code is stored only as an HMAC, lives 10 minutes, works once and allows 5 tries. Admins create users with a generated temporary password that is emailed with a sign-in link (the admin never sees it) and must be changed at first sign-in. Permissions (`issues.create`, `issues.triage` = gate 1, `review.merge` = gate 2, `feedback.manage`, `controls.manage`, `deploy.restart`, `users.manage`) are checked on every request by a per-route dependency, and a test fails if any route lacks one. Sessions are signed HttpOnly SameSite=Strict cookies (Secure when `server.public_url` is https; `[server] secure_cookies` overrides) re-validated against the user row each request (disabling a user, resetting or changing a password ends their sessions; signing out revokes that session on the server), CSRF tokens on all POSTs, login rate limiting by IP and user, an audit log of security events (never secrets). The data directory is private to the factory's user (mode 0700; the database, signing key and outbox files 0600). Default bind `127.0.0.1` (put behind a TLS reverse proxy for remote use). Agents have no web credentials and no network path to the admin endpoints.

## 5. Self-improvement loop

```
runs/transcripts ──Retro agent──► issue in factory-issues (proposed)
                                         │ human accepts
                                         ▼
                      Implement agent on `factory` repo (branch)
                         tests + smoke (FakeLLM vs toy project)
                                         │ human reviews & merges
                                         ▼
                 supervisor: build new release → health check → switch
                                         │ fail
                                         └──► automatic rollback to last good release
```

- **Sources of improvement**: agent feedback (§4.2.1), failed/blocked runs, rejected reviews (human feedback is the highest-signal data), and issues humans file about the factory. (Future work: cost outliers.)
- **Cheapest improvements first**: prompts and tool descriptions are markdown files, so many fixes are text-only diffs.
- **Deploy** (`deploy/supervisor.py`, small and rarely changed): releases are checkouts in `releases/<sha>/`; `current` symlink points at the live one. After a factory merge the supervisor builds the new release, runs `factory.smoke`, restarts the service, polls `/healthz`, and reverts the symlink on failure, also when the new release cannot be started at all. A build or smoke command that runs longer than `[deploy] build_timeout` fails the deploy, and a server that crashes during a build is restarted without waiting for it. With `[deploy] enabled = false` a merge requests no deploy and the supervisor refuses one; restarts still work. `[deploy] keep_releases` prunes old releases after a successful deploy (0, the default, keeps all; the running release, the one before it and anything that is not an untouched release checkout are never deleted). The server and each build run in process groups of their own; on SIGTERM, SIGINT or SIGHUP the supervisor stops them, points `current` back at the previous release if the new one was not yet verified, and reports the deploy as failed. Last-known-good tag is kept in the factory repo. The server and supervisor talk through two files in `data/deploy/`: `request.json` (`deploy` or `restart`, one pending at a time, claimed by an atomic rename) and `status.json` (state and action plus a heartbeat thread, so the UI knows whether a supervisor is alive during long builds; the supervisor marks itself `queued` before claiming a request so the UI never sees a gap). A restart request is created with a hard link so it can never replace a pending deploy. Status messages are fixed text, never build output. A banner on every page polls `/deploy/status` and reloads when the release changes. Changes to `supervisor.py` take effect only when the supervisor itself is restarted by hand.
- **Runaway prevention**: agent-created issues are always `proposed`, capped per day, de-duplicated by Triage, and need a human to accept. Retro is rate-limited and budgeted.

## 6. Trust boundary

| Can do | Agents | Orchestrator/server | Human admin |
|---|---|---|---|
| Create issue (`proposed`) | ✔ | ✔ | ✔ |
| Accept/reject issue | ✘ | ✘ | ✔ |
| Push `agent/*` branches | via orchestrator | ✔ | — |
| Merge to `main` | ✘ | only on admin action | ✔ (click) |
| Edit protected paths | can propose, flagged | — | must review |
| Change budgets / auth | ✘ | ✘ | ✔ |

## 7. Merge safety

On *Approve & merge* the server: (1) checks the branch head SHA equals the SHA the human reviewed (agents may not push after review); (2) rebases/merges onto current `main` in a scratch worktree; (3) re-runs `test_cmd`; (4) fast-forwards `main` with the server's own git credentials; (5) commits `merged` plus `Head-SHA` trailer to the issues repo and triggers deploy if the target is `factory`. Any failure leaves the issue in `in_review` with the reason shown. If the branch conflicts with `main`, *Request changes* has an agent resolve it (see §4.3).

## 8. Testing strategy

- Unit: state machine (parametrized over actor × transition, asserting gate invariants), IssueStore, git wrapper, LLM providers (mocked HTTP), auth/CSRF.
- Invariant test: no agent tool or agent code path can reach `accepted`/`merged`.
- `factory.smoke`: FakeLLM + toy project repo → files issue → accept → implement → review → merge, entirely offline. Run on every change to the factory (it is part of the factory target's `test_cmd`).

## 9. Milestones

1. **M0 Skeleton** — config, models, state machine, `IssueStore`, FakeLLM, CLI to create/list issues.
2. **M1 Web UI** — login, issue list/create/triage.
3. **M2 Implementer** — worktrees, sandbox, agent loop, tools, branch + tests → `in_review`.
4. **M3 Review & merge** — diff view, request changes, SHA-checked merge.
5. **M4 Providers** — Anthropic, OpenAI adapters, per-role model config, metering/budgets.
6. **M5 Self-improvement** — Retro + Review agents, supervisor/release/rollback, smoke test.
7. **M6 Hardening** — protected-path warnings, rate limits, kill switch, audit log of human decisions.

## 10. Defaults chosen (override if you disagree)

- Plain git repos (local bare or any git host), no forge API dependency.
- FastAPI + Jinja2, SQLite, Docker sandbox.
- Users, permissions and email 2FA are implemented (see Auth above). Not included: self-service email change, "remember this device", per-target permissions.
- Human-created issues can be created pre-accepted.
- Review is per issue/branch (one branch ↔ one issue).
