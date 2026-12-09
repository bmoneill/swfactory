# Software Factory

A baseline, self-improving, git-based software factory. See [DESIGN.md](DESIGN.md).

## What it is

This is a proof-of-concept for a software factory that can manage the entire
lifecycle of a software project, from issue tracking to code review and
deployment. It is designed to be self-improving, meaning it can learn from past
experiences and improve its processes over time.

## How it works

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                 # unit tests, offline
.venv/bin/python -m factory.smoke   # end-to-end: issue -> triage -> accept -> implement -> review -> merge -> retro
cp factory.toml.example factory.toml   # edit repos, models, sandbox
.venv/bin/factory hash-password        # put the hash in FACTORY_ADMIN_PASSWORD_HASH
.venv/bin/factory serve                # web UI + orchestrator
.venv/bin/factory supervise            # (production) run `current` release with auto-rollback
```

Repos: each target needs a code repo and an issues repo (local bare repos or any git host). Missing local bare repos are created on start. The `docker` sandbox needs Docker and an image containing your project's toolchain.
