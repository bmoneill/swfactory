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
- [How it compares](#how-it-compares)
- [Install](#install)
- [Local trial](#local-trial)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [License](#license)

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
[deploys it](docs/deployment.md). That is not an issue
state.

## How it compares

swfactory is a small proof of concept that you own and change. The other tools
here are far more mature and connect to many more services.

|                                          | swfactory                      | [Copilot cloud agent][copilot]                | [Codex Cloud][codex]                | [Devin][devin]                                     | [OpenHands][openhands]                  |
| ---------------------------------------- | ------------------------------ | --------------------------------------------- | ----------------------------------- | -------------------------------------------------- | --------------------------------------- |
| Open source                              | ✅ MIT                         | ❌                                            | ❌ (only the CLI)                   | ❌                                                 | ✅ MIT (Enterprise is paid)             |
| Self-host the whole service              | ✅                             | ❌ (your own runners only)                    | ❌                                  | ❌ (planning stays in Cognition's cloud)           | ✅                                      |
| Models                                   | Anthropic, OpenAI or a plugin  | Several vendors, from GitHub's list           | OpenAI                              | Cognition's; no API keys of your own               | Any, including local                    |
| Git hosts                                | Any (plain git)                | GitHub                                        | GitHub, GitLab (beta)               | GitHub, GitLab, Bitbucket and more                 | GitHub, GitLab, Bitbucket and more      |
| Issue tracker                            | Built in, stored in git        | GitHub Issues, Jira, Linear                   | Linear                              | GitHub, GitLab, Jira, Linear                       | GitHub Issues and others                |
| Human approval before code is written    | ✅ enforced in code            | ❌ automations can start work                 | ❌ scheduled tasks can run unattended | ❌ automations can start work                    | ❌ automations can start work           |
| A human approves every merge             | ✅ enforced in code            | ✅ the agent does not merge                   | Up to your git host's rules         | Up to your git host's rules                        | ❌ an automation can merge              |
| Sandbox                                  | Docker, no network by default  | Cloud sandbox with firewall                   | Cloud VM per task                   | Own machine per session                            | Docker is opt-in when self-hosted       |
| Spending limits                          | Per run, issue, day and target | User and org budgets; per run for automations | Plan usage limits and credits       | Per session and per month                          | Monthly budgets, in Enterprise          |
| Deploys changes to itself, with rollback | ✅                             | ❌                                            | ❌                                  | ❌                                                 | ❌                                      |
| Chat and issue tracker integrations      | ❌ web UI, CLI and hooks only  | ✅                                            | ✅                                  | ✅                                                 | ✅                                      |
| Hosted service, nothing to run           | ❌                             | ✅                                            | ✅                                  | ✅                                                 | ✅                                      |

This table is based on each product's public documentation, checked on
31 December 2026. ❌ means that a feature is not offered or not documented.
These products change quickly, so check their documentation before you decide.

[copilot]: https://docs.github.com/en/copilot/concepts/copilot-surfaces/copilot-on-github
[codex]: https://learn.chatgpt.com/docs/cloud
[devin]: https://docs.devin.ai/
[openhands]: https://docs.openhands.dev/

## Install

### Prerequisites

| Requirement                        | Why                                                                                                           |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Linux, macOS or another Unix       | file locks use `fcntl`, which Windows does not have. On Windows, use WSL                                      |
| Python 3.11 or newer               | `requires-python` in `pyproject.toml`; CI tests 3.11–3.13                                                     |
| `git`                              | every repo operation is a subprocess `git` call                                                               |
| Docker                             | runs agent tool commands in the sandbox (`[sandbox] kind = "docker"`). Not needed for tests or the smoke test |
| An Anthropic and/or OpenAI API key | only for the providers your `[models]` section uses. Not needed for offline runs                              |

### Set up

```bash
git clone https://github.com/bmoneill/swfactory.git
cd swfactory
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

This installs the `factory` command and the dev tools (`pytest`, `ruff`).

### Verify the install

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

## Local trial

To try the factory on your own machine without Docker, mail or API keys, copy
the example configuration:

```bash
cp factory.toml.example factory.toml
```

In `factory.toml`, delete `[targets.factory]` (up to the desktop game example)
and change these values. Leave the rest of the file as it is:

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

Then, in the shell that starts the factory, create the admin password and allow
the unsandboxed executor. The first command prompts for a password twice:

```bash
export FACTORY_ADMIN_PASSWORD_HASH="$(factory hash-password)"
```

```bash
export FACTORY_ALLOW_UNSAFE=1
```

```bash
factory serve
```

The first start creates the repos, then stops because the code repo has no main
branch. Give it one, then start the factory again:

```bash
git init project-seed && git -C project-seed commit --allow-empty -m "Initial commit" && git -C project-seed push ~/factory-trial/project.git HEAD:refs/heads/main
```

```bash
factory serve
```

Open <http://127.0.0.1:8000> and sign in as `admin`. File an issue with **New
issue** and accept it. The fake model does nothing, so the issue ends as
`blocked`. That is enough to see the UI and the first gate; the smoke test above
shows a whole cycle.

For real work, name real models and go back to `kind = "docker"`, as described
in [Setup](docs/setup.md).

## Documentation

| Page                                             | What is in it                                                        |
| ------------------------------------------------ | -------------------------------------------------------------------- |
| [Setup](docs/setup.md)                           | Repos, server, targets, models, sandbox, budgets, hooks and secrets  |
| [Users and sign-in](docs/users.md)               | Email codes, invitations, roles and account recovery                 |
| [Working with issues](docs/issues.md)            | Issue commands, triage, review and merge                             |
| [Deploying the factory](docs/deployment.md)      | The supervisor, releases, rollback and restarts                      |
| [Troubleshooting](docs/troubleshooting.md)       | Symptoms, likely causes and fixes                                    |
| [Configuration reference](docs/configuration.md) | Every configuration key and environment variable                     |
| [DESIGN.md](DESIGN.md)                           | Trust boundary, state machine and milestones                         |
| [AGENTS.md](AGENTS.md)                           | Conventions that agents follow in this repo                          |

## Contributing

This is meant to be a template repository, so any enhancements specific to your
project (or a type of project) should not be committed here.

General improvements to the factory itself are welcome. Please open an issue
for any bug or feature request, and submit a pull request for any code change.

## License

Copyright (c) 2026 Ben O'Neill <ben@oneill.sh>. This work is released under
the terms of the MIT License. See [LICENSE](LICENSE) for the license terms.
