<div align="center">
    <h1><b>swfactory: A self-improving, git-based software factory</b></h1>
    <a href="https://github.com/bmoneill/swfactory/actions/workflows/ci.yml">
    <img alt="CI" src="https://github.com/bmoneill/swfactory/actions/workflows/ci.yml/badge.svg?branch=main" />
    </a>
    <a href="https://coveralls.io/github/bmoneill/swfactory?branch=main">
    <img alt="Coverage Status" src="https://coveralls.io/repos/github/bmoneill/swfactory/badge.svg?branch=main" />
    </a>
</div>

<img alt="Dashboard Image" src="https://oneill.sh/img/swfactory-dashboard.png" />

## Table of contents

- [Overview](#overview)
- [How it works](#how-it-works)
  - [Self-improvement](#self-improvement)
  - [Issue lifecycle](#issue-lifecycle)
- [Setup](#setup)
  - [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [License](#license)

Every configuration key is described in [docs/configuration.md](docs/configuration.md).

## Overview

This is a proof-of-concept for a self-improving software factory that can manage
the entire lifecycle of a software project, from issue tracking to code review and
deployment. It is designed to be self-improving, meaning it can learn from past
experiences and improve its processes over time.

## How it works

- The factory is meant to be used for a single project. It then tailors itself
  to that project and its team.
- The factory can be run in a sandboxed environment, such as Docker, to ensure
  that it does not interfere with the host system.
- Projects are represented as git repositories, with separate repositories for
  code and issues.
- Agents manage the vast majority of the work, with humans only needed for
  triage, final review, and deployment.

### Self-improvement

This repository is the base. It is most likely not the best solution for your project.
Many features are intentionally missing because they may not apply to your project.
For example, you may want to have a different issue lifecycle, you may want multiple
models to review changes, or maybe you are building a UI-heavy app and want
agents to generate and display screenshots and videos for review. You can ask
the factory to add new features, and it will implement them, test them, and
deploy them to itself.

### Issue lifecycle

Each box is a stage in an issue's lifecycle. Arrows are the transitions, and
the labels show who triggers them. Only humans accept, reject and merge issues.

```mermaid
flowchart TD
    P["Proposed"] -->|human accepts| A["Accepted"]
    A -->|orchestrator starts agent| I["In progress"]
    I -->|tests pass| V["In review"]
    V -->|human approves and merges| M(["Merged"])
    V -->|human requests changes| C["Changes requested"]
    C -->|orchestrator starts agent| I
    I -->|agent asks question| N["Needs info"]
    N -->|human answers| A
    I -->|run fails or is stopped| B["Blocked"]
    B -->|human re-queues| A
    B -->|human re-queues, branch exists| C
    P -->|human rejects| R(["Rejected"])
    A -->|human cancels| R
    C -->|human cancels| R
    V -->|human rejects| R
    N -->|human rejects| R
    B -->|human rejects| R
```

Agents create new issues only as `proposed`, so a human always accepts work
before an agent starts on it. A human who may accept issues can also create one as
`accepted`. After a merge to the factory's own repository, the supervisor
[deploys it](#8-deploy-changes-to-the-factory-optional). That is not an issue
state.

## Setup

This guide takes a fresh clone to a running factory with one target project.

### 1. Prerequisites

| Requirement                        | Why                                                                                                           |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Linux, macOS or another Unix       | file locks use `fcntl`, which Windows does not have. On Windows, use WSL                                      |
| Python 3.11 or newer               | `requires-python` in `pyproject.toml`; CI tests 3.11–3.13                                                     |
| `git`                              | every repo operation is a subprocess `git` call                                                               |
| Docker                             | runs agent tool commands in the sandbox (`[sandbox] kind = "docker"`). Not needed for tests or the smoke test |
| An Anthropic and/or OpenAI API key | only for the providers your `[models]` section uses. Not needed for offline runs                              |

### 2. Install

```bash
git clone https://github.com/bmoneill/swfactory.git
cd swfactory
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

This installs the `factory` command and the dev tools (`pytest`, `ruff`).

### 3. Verify the install

Run the unit tests and the offline end-to-end smoke test. Neither needs an API
key or Docker:

```bash
pytest -q
python -m factory.smoke
```

The smoke test sets `FACTORY_ALLOW_UNSAFE=1` itself, because it uses the
unsandboxed local executor. You do not need to export it. The smoke test
files an issue, accepts it, implements, reviews and merges it against a toy
project, using the scripted `FakeLLM`. A successful run prints `SMOKE OK`.

Lint with `ruff check src tests`. CI runs the same lint, tests and smoke test on
every push and pull request (`.github/workflows/ci.yml`).

### 4. Create the configuration

```bash
cp factory.toml.example factory.toml
```

`factory.toml` is git-ignored. The example does not run as it is: its repo
paths, addresses and mail server are placeholders. Edit it before first use
([docs/configuration.md](docs/configuration.md) describes every key), or start
with the [local trial](#local-trial) below:

- **Repos.** The example points at `/srv/repos/...`. Point `code_repo` and
  `issues_repo` at paths you own, such as `~/factory-trial/project.git`, or at
  remote URLs (GitHub, GitLab). The factory creates missing local bare repos on
  start. Remote repos must already exist, and `git` must be able to push to
  them without a prompt.
- **Server and mail.** Set `public_url` to the address users open, `admin_email`
  to your own address, and `[email]` to your mail server. The example has
  sign-in codes switched on, so you cannot sign in until mail works. See
  [Email sign-in codes](#email-sign-in-codes).
- **Targets.** `[targets.project]` is the software being built. The
  `[targets.factory]` entry is this factory itself, which lets the factory
  improve its own code. You can delete it to run with the project target only.
- **Models.** `[models]` sets a `provider:model` per role. `fake:<script>`
  needs no key and calls no model.
- **Sandbox.** `kind = "docker"` is the default and needs Docker running and the
  [images](#build-the-sandbox-images) below. Set `kind = "local"` only for a
  trusted local trial. In that mode every run fails unless
  `FACTORY_ALLOW_UNSAFE=1` is set.
- **Budgets.** `[budget]` caps spending per run, per issue, per day and per
  target. Review these before you enable a real provider.
- **Event hooks.** `[[hooks]]` runs a command of your own when something needs a
  human (a proposed issue, a question, a branch ready for review, a blocked
  issue, a budget cap). The event arrives as JSON on stdin, so a notifier for
  Slack, email or a pager is a short script you write for your deployment. See
  `factory.toml.example`; the Controls page lists recent deliveries and has a
  test button.

#### Build the sandbox images

With `kind = "docker"`, build the images that the example names. Run this in the
checkout:

```bash
docker build -t factory-sandbox:latest -f docker/sandbox.Dockerfile .
docker build -t factory-sandbox-self:latest -f docker/factory.Dockerfile .
```

The first image has Python, git and pytest, and is used for the project target.
The second builds on it and adds this repository's own dependencies. Only the
`factory` target uses it, so skip it if you deleted that target. The sandbox has
no network, and `test_cmd` runs again in a fresh checkout at merge. If your
project needs more than pytest, build an image that contains it and name it in
`[targets.project.sandbox]`.

#### Local trial

To try the factory on your own machine without Docker, mail or API keys, delete
`[targets.factory]` from `factory.toml` (up to the desktop game example) and
change these values. Leave the rest of the file as it is:

```toml
[server]
public_url = "http://127.0.0.1:8000"     # plain http, so cookies work without TLS

[auth]
two_factor = "off"                       # password only

[email]
kind = "none"                            # or "outbox", to read codes and invitations in data/outbox/

[models]
triage    = "fake:trial"
implement = "fake:trial"
review    = "fake:trial"
retro     = "fake:trial"

[sandbox]
kind = "local"                           # commands run unsandboxed, as your user

[targets.project]
code_repo   = "~/factory-trial/project.git"
issues_repo = "~/factory-trial/project-issues.git"
```

Then run `export FACTORY_ALLOW_UNSAFE=1` in the shell that starts the factory.
The fake model does nothing, so an accepted issue ends as `blocked`. That is
enough to see the UI and the first gate; the smoke test in step 3 shows a whole
cycle. For real work, name real models and go back to `kind = "docker"`.

### 5. Set the secrets

Secrets come from the environment, never from `factory.toml`. Set them in your
shell or a secrets manager:

```bash
export FACTORY_ADMIN_PASSWORD_HASH="$(factory hash-password)"   # prompts for a password twice
export FACTORY_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"  # optional; if unset, a key is generated under data/
export ANTHROPIC_API_KEY="sk-ant-..."     # only if a role uses anthropic:
export OPENAI_API_KEY="sk-..."            # only if a role uses openai:
export FACTORY_SMTP_PASSWORD="..."        # only if [email] has a username
```

`factory hash-password` needs an interactive terminal. The admin password
lives only in the hash, and the admin username is `admin` by default (set in
`[server]`). The hash, `admin_user` and `admin_email` only **seed the first
admin**: once that user exists, users live in the database and later changes to
these settings are ignored. Change passwords in the UI or with
`factory user set-password`, and the address with `factory user set-email`. API
keys stay in the host process. They never enter the sandbox.

To name your deployment, set `title` (shown in the nav bar and page titles) and
`project_name` (what the project target is called throughout the UI, e.g.
`overachiever`) in `[server]`. The target key in `[targets.<key>]` stays the
internal identifier, so changing `project_name` never touches your data.

### 6. Start the factory

```bash
factory serve
```

#### Seed the code repos

A new code repo is empty, and agents need a main branch to start from. The first
`factory serve` creates the missing local repos, then stops and prints the
commands for each code repo that has no main branch. They look like this. To use
existing code, run this in a checkout of it:

```bash
git push ~/factory-trial/project.git HEAD:refs/heads/main
```

To start with nothing:

```bash
git init project-seed && git -C project-seed commit --allow-empty -m "Initial commit" && git -C project-seed push ~/factory-trial/project.git HEAD:refs/heads/main
```

For the `factory` target, push this checkout to its `code_repo` with the first
command. The issues repos need no seeding. In an empty project `pytest` finds no
tests and fails, so the first issue should ask for a test as well.

#### First sign-in

Run `factory serve` again.

Open <http://127.0.0.1:8000>, sign in as the admin, and check the Issues page. `serve`
starts the web UI and the orchestrator in one process. It binds to `127.0.0.1`
by default. To reach it from another machine, put a TLS reverse proxy in front
of it. Do not change the bind address without one.

If you see `warning: no admin password hash configured`, step 5 was skipped.
Set the variable and restart.

When `public_url` is an https address, cookies carry the `Secure` flag. Some
browsers, such as Safari, then refuse to sign in at `http://127.0.0.1:8000`.
Use the https address, or set `secure_cookies = false` in `[server]` for a
trial without TLS.

#### Email sign-in codes

With the example configuration, signing in is a password followed by a 6-digit
code emailed to the user. That needs a working mail server and an address for
the first admin:

```toml
[server]
public_url = "https://factory.example.com"   # used for the sign-in link in invitations
admin_email = "you@example.com"              # where the first admin gets codes (or FACTORY_ADMIN_EMAIL)

[email]
kind = "smtp"
host = "smtp.example.com"
port = 587                                   # STARTTLS; port 465 uses implicit TLS
username = "factory"
from_addr = "factory@example.com"
```

Put the SMTP password in `FACTORY_SMTP_PASSWORD`, never in the file. For a
local trial use `kind = "outbox"`, which writes messages (codes and
passwords included, in plaintext) to `data/outbox/`, or set
`[auth] two_factor = "off"` to sign in with a password only. With
`two_factor = "email"` and no `[email]`, `factory serve` refuses to start. When
`two_factor` is not set, codes are on exactly when `[email]` is configured, so
an existing install without a mailer keeps starting (password only, with a
warning). Email 2FA protects against a guessed or leaked password, not a
compromised mailbox.

#### Users and permissions

Admins invite people from **Users**: pick a username, an email address and a
role (`viewer`, `contributor`, `reviewer`, `operator`, `admin`, or custom
permissions). The factory generates a secure temporary password and emails it
to the user with a sign-in link; the admin never sees it. The user signs in,
enters the emailed code, and must choose their own password before doing
anything else. The temporary password expires after `[auth] temp_password_hours`
(default 72); use **Resend invite** to issue a new one. Everyone can change
their own password under **account**. The **Audit** page records sign-ins and
every user change (never passwords or codes).

If you are locked out, anyone who can run commands on the host can recover:

```bash
factory user list
factory user set-password <name>           # prompts; no email needed
factory user set-email <name> --email you@example.com
factory user invite <name>                 # emails a new temporary password
factory user create <name> --email a@b.com --role admin
```

### 7. File your first issue

From the CLI, or in the web UI's New issue form:

```bash
factory issue create --target project --title "Login button ignores Enter key" --body "Pressing Enter on the login form does nothing."
factory issue list
factory issue show --target project --id 0001
factory issue comment --target project --id 0001 --body "Only in Firefox."
factory issue edit --target project --id 0001 --title "Login button ignores the Enter key in Firefox"
```

CLI-created issues always start as `proposed`. Accept or reject them in the web
UI. Acceptance is the human gate, and the orchestrator then picks the issue up.
Review the agent's branch and its test output in the Review page, then approve
and merge, request changes, or reject. `factory issue edit` works only while an
issue waits for a human (`proposed`, `needs_info` or `blocked`).

### 8. Deploy changes to the factory (optional)

The supervisor runs the live factory from `releases/<sha>/`, with a `current`
symlink. After a merge to the `factory` target it builds a new release, runs
the smoke test, restarts the service, polls `/healthz`, and rolls back on
failure. While it works, a banner at the top of every page shows its progress
and the page reloads when the new release is up. The default build installs the
versions pinned in `constraints.txt`.

With `enabled = false` in `[deploy]`, a merge is not deployed. Restarts still
work, and `factory release <sha>` still builds a release by hand. Set
`keep_releases` to delete old releases after a successful deploy. The running
release and the one before it are always kept. The default, 0, deletes nothing.

Stopping the supervisor (Ctrl-C or `kill`) also stops the server and any build
in progress.

**Controls → Restart the factory** (permission `deploy.restart`) restarts the
running release, for example to pick up changes to `factory.toml`. Runs in
progress are interrupted: their issues are marked `blocked` and need to be
re-accepted. Restart and deploy status need a supervisor that reports status;
without one the button is disabled, and merging a factory issue warns that the
merge may not be deployed. A supervisor started before this feature still
deploys merges but reports nothing until it is restarted by hand.

```bash
factory release <sha>        # bootstrap: build a release from a commit and point `current` at it
factory supervise            # long-running deploy loop
```

You can skip this step while you learn the workflow. Nothing else depends on
the supervisor.

### Troubleshooting

| Symptom                                                             | Likely cause                                                                                                                                          |
| ------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LocalSandbox is unsandboxed; set FACTORY_ALLOW_UNSAFE=1`           | `[sandbox] kind = "local"` without the opt-in variable. Use Docker, or set the variable for a trusted trial                                           |
| Nobody can log in                                                   | `FACTORY_ADMIN_PASSWORD_HASH` was unset on the first start (it only seeds the admin), or no email address / mailer for the code. Use `factory user …` |
| `factory serve` exits: `two_factor = "email" needs a mailer`        | configure `[email]`, or set `[auth] two_factor = "off"`                                                                                               |
| `factory serve` exits: `server.admin_user` / `server.admin_email` … | the first admin is seeded from these on the first start: use a valid username, and set an email address when codes are on                             |
| `factory serve` exits: `these code repos have no main branch`       | a new code repo is empty. Run the commands it prints, see [Seed the code repos](#seed-the-code-repos)                                                 |
| The sign-in code never arrives                                      | `[email]` still has the example values, or `admin_email` was wrong on the first start. Fix `[email]`, or use `factory user set-email`                 |
| The test output of a run is an error from `docker`                  | Docker is not running, or the [sandbox images](#build-the-sandbox-images) are not built                                                               |
| `gpg failed to sign the data`                                       | your git config signs every commit, and the factory commits under its own name. Start it with `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false` |
| Runs fail with a provider error                                     | the API key for that role's provider is missing from the environment of the `factory serve` process                                                   |
| Runs stop on a budget limit                                         | a `[budget]` cap was reached. Raise it on the Controls page; a limit saved there overrides `factory.toml`                                             |
| `pytest` or smoke fails after a fresh clone                         | check the Python version (3.11+) and that you ran `pip install -e ".[dev]"` inside the venv                                                           |

## Contributing

This is meant to be a template repository, so any enhancements specific to your
project (or a type of project) should not be committed here.

General improvements to the factory itself are welcome. Please open an issue
for any bug or feature request, and submit a pull request for any code change.

### Next steps

- Read [docs/configuration.md](docs/configuration.md) for every configuration
  key and environment variable.
- Read [DESIGN.md](DESIGN.md) for the trust boundary, state machine and
  milestones.
- Read [AGENTS.md](AGENTS.md) for the conventions agents follow in this repo.

## License

Copyright (c) 2026 Ben O'Neill <ben@oneill.sh>. This work is released under
the terms of the MIT License. See [LICENSE](LICENSE) for the license terms.
