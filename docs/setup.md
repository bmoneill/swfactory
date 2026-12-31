# Setup: configuration and secrets

This guide takes an installed factory to a running one with real repos and
models. Install it first, as described in the [README](../README.md#install).
To only look around, use the [local trial](../README.md#local-trial).

- [Create the configuration](#create-the-configuration)
- [Repositories](#repositories)
- [Server and remote access](#server-and-remote-access)
- [Targets](#targets)
- [Models](#models)
- [Sandbox](#sandbox)
- [Budgets](#budgets)
- [Event hooks](#event-hooks)
- [Secrets](#secrets)
- [Start the factory](#start-the-factory)

Every key is listed in the [configuration reference](configuration.md).

## Create the configuration

```bash
cp factory.toml.example factory.toml
```

`factory.toml` is git-ignored. The factory reads it once, at start, so restart
after a change. An unknown section or key is an error. To keep the file
elsewhere, pass `--config FILE` or set `FACTORY_CONFIG`.

The example does not run as it is: its repo paths, addresses and mail server are
placeholders. The sections below cover what to change.

## Repositories

Each target has two git repos: one for the code and one for the issues. The
example points at `/srv/repos/...`. Point `code_repo` and `issues_repo` at paths
you own, or at remote URLs (GitHub, GitLab or any other git host). The factory
only needs to clone, fetch and push, so it uses no forge API.

- A missing **local** repo is created on start.
- A **remote** repo must already exist, and `git` must be able to push to it
  without a prompt. Credential helpers and SSH agents work as usual.
- A new code repo must be given a main branch. See
  [Start the factory](#start-the-factory).

## Server and remote access

```toml
[server]
public_url = "https://factory.example.com"   # the address users open
admin_email = "you@example.com"              # where the first admin gets sign-in codes
title = "Software Factory"                   # shown in the nav bar and page titles
project_name = ""                            # what the project target is called in the UI
```

`factory serve` binds to `127.0.0.1` by default. To reach it from another
machine, put a TLS reverse proxy in front of it. Do not change the bind address
without one. With [Caddy](https://caddyserver.com/), for example:

```
factory.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

When `public_url` is an https address, cookies carry the `Secure` flag. Some
browsers, such as Safari, then refuse to sign in at `http://127.0.0.1:8000`. Use
the https address, or set `secure_cookies = false` for a trial without TLS.

The target key in `[targets.<key>]` is the internal identifier. Changing
`project_name` only changes what the UI shows, so it never touches your data.

The example turns emailed sign-in codes on, so you cannot sign in until mail
works. Set up `[email]` as described in
[Users and sign-in](users.md#email-sign-in-codes).

## Targets

A target is a project that the factory works on.

- `[targets.project]` is the software being built.
- `[targets.factory]` is this factory itself, which lets the factory improve its
  own code. Delete it to run with the project target only. To deploy what you
  merge to it, see [Deployment](deployment.md).

You can add more targets. The keys that matter most:

| Key | What it does |
|---|---|
| `test_cmd` | Must succeed before a branch goes to review, and again at merge. The default accepts everything |
| `build_cmd` | Runs after the tests pass. If it fails, the attempt fails |
| `artifacts` | Files to keep from a run, such as screenshots, and show on the review page |
| `protected_paths` | Changes to these files get a warning on the review page |
| `main_branch` | Branch that agents start from and that approved work is merged into |

Add an `AGENTS.md` to the root of each project to tell agents about its
conventions, how to build and test it, and what not to touch. Agents also see an
index of `docs/*.md`. See `factory.toml.example` for a commented target that
builds a desktop game and keeps screenshots.

## Models

`[models]` sets a `provider:model` per role. The built-in providers are
`anthropic`, `openai` and `fake`. A Python package can add others through the
`factory.llm_providers` entry point group.

| Role | What it does |
|---|---|
| `triage` | Adds an advisory note to a proposed issue |
| `implement` | Writes the change on a branch |
| `review` | Adds advisory review notes to a branch |
| `retro` | Turns agent feedback and failed runs into proposed issues |

`fake:<script>` needs no API key and calls no model. Use `[prices]` to set the
price of a model that is not in the built-in table.

## Sandbox

`kind = "docker"` is the default. It runs agent commands, `test_cmd` and
`build_cmd` in a container with no network and no credentials, and needs Docker
to be running.

Set `kind = "local"` only for a trusted local trial. Commands then run on the
host as your user, and every run fails unless `FACTORY_ALLOW_UNSAFE=1` is set.

### Build the sandbox images

Build the images that the example names. Run this in the checkout:

```bash
docker build -t factory-sandbox:latest -f docker/sandbox.Dockerfile .
```

```bash
docker build -t factory-sandbox-self:latest -f docker/factory.Dockerfile .
```

The first image has Python, git and pytest, and is used for the project target.
The second builds on it and adds this repository's own dependencies. Only the
`factory` target uses it, so skip it if you deleted that target. Rebuild it when
the dependencies in `pyproject.toml` change.

`test_cmd` also runs in a fresh checkout at merge, without anything an agent
installed. If your project needs more than pytest, build an image that contains
it and name it for that target:

```toml
[targets.project.sandbox]
image = "my-project-ci:latest"
```

With `network = "bridge"`, agents can also reach the internet and install
packages into a virtualenv in their workspace.

## Budgets

`[budget]` caps spending in US dollars per run, per issue, per day and per
target, and limits how many issues agents may file in a day. Review these before
you enable a real provider. Admins and operators can change the limits on the
**Controls** page. A value saved there overrides `factory.toml`.

## Event hooks

`[[hooks]]` runs a command of your own when something needs a human: a proposed
issue, a question, a branch ready for review, a blocked issue or a budget cap.
The event arrives as JSON on stdin, so a notifier for Slack, email or a pager is
a short script you write for your deployment.

```toml
[[hooks]]
name = "notify"
on = ["attention", "budget.cap_hit"]
command = ["/opt/hooks/notify.sh"]
timeout_seconds = 10
env = { WEBHOOK_URL = "$NOTIFY_URL" }   # "$NAME" is read from the server's environment
```

The JSON has `event`, `target`, `issue`, `title`, `from`, `to`, `actor`,
`reason`, `run`, `head_sha`, `kind`, `attention`, `time` and `url`. It never
holds the issue body or comments. Treat its text as untrusted input. Delivery is
best effort: a failing hook is logged and does not stop the factory. The
**Controls** page lists recent deliveries and has a test button.

## Secrets

Keep secrets in the environment, not in `factory.toml`. Set them in your shell or
a secrets manager:

| Variable | When you need it |
|---|---|
| `FACTORY_ADMIN_PASSWORD_HASH` | On the first start, to create the first admin |
| `FACTORY_SECRET_KEY` | Optional. Signs session cookies. If unset, a key is generated under `data/` |
| `ANTHROPIC_API_KEY` | A role uses an `anthropic:` model |
| `OPENAI_API_KEY` | A role uses an `openai:` model |
| `FACTORY_SMTP_PASSWORD` | `[email]` has a `username` |

```bash
export FACTORY_ADMIN_PASSWORD_HASH="$(factory hash-password)"
```

```bash
export FACTORY_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

`factory hash-password` prompts for a password twice, so it needs an interactive
terminal. The admin password lives only in the hash, and the admin username is
`admin` unless `[server] admin_user` says otherwise.

The hash, `admin_user` and `admin_email` only **seed the first admin**. Once that
user exists, users live in the database and later changes to these settings are
ignored. To change them afterwards, see [Users and sign-in](users.md).

API keys stay in the host process. They never enter the sandbox.

## Start the factory

```bash
factory serve
```

This runs the web UI and the orchestrator in one process.

### Seed the code repos

A new code repo is empty, and agents need a main branch to start from. The first
`factory serve` creates the missing local repos, then stops and prints the
commands for each code repo that has no main branch. They look like this. To use
existing code, run this in a checkout of it:

```bash
git push /srv/repos/project.git HEAD:refs/heads/main
```

To start with nothing:

```bash
git init project-seed && git -C project-seed commit --allow-empty -m "Initial commit" && git -C project-seed push /srv/repos/project.git HEAD:refs/heads/main
```

For the `factory` target, push this checkout to its `code_repo` with the first
command. The issues repos need no seeding. In an empty project `pytest` finds no
tests and fails, so the first issue should ask for a test as well.

### First sign-in

Run `factory serve` again. Open your `public_url` (or
<http://127.0.0.1:8000> on the same machine), sign in as the admin, and check the
Issues page.

If you see `warning: no admin password hash configured`, set
`FACTORY_ADMIN_PASSWORD_HASH` and restart.

Next: [file your first issue](issues.md), or see
[Troubleshooting](troubleshooting.md).
