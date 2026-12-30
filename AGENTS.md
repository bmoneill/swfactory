# Software Factory

Agents turn accepted issues into reviewed branches; humans decide (1) is the issue worth fixing and (2) is the change safe to merge. See `DESIGN.md`.

## Layout
`src/factory/`: `core/` (config, models, state machine, sqlite), `llm/` (provider-neutral; only `llm/providers/` talks to vendors), `issues/store.py` (git-backed, the only writer of issue repos), `vcs/` (git + worktrees), `sandbox/`, `agents/` (loop, tools, context, roles, `prompts/*.md`), `orchestrator/` (scheduler, runs, merge, budget, artifacts), `web/` (FastAPI + Jinja), `deploy/` (supervisor, release), `smoke.py`.

## Conventions
- Gates are enforced in `core/statemachine.py` and `IssueStore`; never add a code path that lets an agent reach `accepted` or `merged`.
- Protected paths (see factory.toml): core/{statemachine,models,config,users}, issues/store, orchestrator/{merge,budget}, vcs, web/{app,auth,mail,routes}, sandbox, docker/, prompts/common.md, deploy. Changes there get extra review.
- Work is derived from issue state (idempotent); there is no persisted job queue.
- Prompts are plain markdown with front matter and `{{var}}` substitution only.

## Test
`pytest -q && python -m factory.smoke` (smoke needs `FACTORY_ALLOW_UNSAFE=1`; it sets it itself). Everything runs offline against `FakeLLM`.
