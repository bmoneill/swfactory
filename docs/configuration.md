# Configuration reference

The factory reads one TOML file. The default is `factory.toml` in the current
directory; `--config FILE` or `FACTORY_CONFIG` names another. Start from
[factory.toml.example](../factory.toml.example) and the setup steps in the
[README](../README.md#setup).

- The file is read once, at start. Restart the factory after a change.
- An unknown section or key, or a value of the wrong type, is an error.
- The defaults below apply when a key is not set. The example file sets some
  keys to other values.
- `data_dir`, `releases_dir` and local repo paths are relative to the directory of
  the config file.
- Secrets belong in [environment variables](#environment-variables), not in the
  file.

Sections: [server](#server), [auth](#auth), [email](#email), [models](#models),
[max_output_tokens](#max_output_tokens), [budget](#budget), [prices](#prices),
[orchestrator](#orchestrator), [sandbox](#sandbox), [hooks](#hooks),
[deploy](#deploy), [targets](#targets).

## server

| Key | Type | Default | Meaning |
|---|---|---|---|
| `host` | string | `"127.0.0.1"` | Address the web UI listens on. Keep it local and put a TLS reverse proxy in front for remote use. |
| `port` | integer | `8000` | Port the web UI listens on, 0 to 65535. If you change it, change `[deploy] health_url` too. |
| `data_dir` | string | `"data"` | Directory for the database, clones, worktrees, artifacts and the signing key. It is made private to the factory's user on every start. |
| `admin_user` | string | `"admin"` | Username of the first admin. Read only when that user is created, on the first start with a password hash. |
| `admin_password_hash` | string | `""` | Password hash of the first admin, from `factory hash-password`. Read only when that user is created. Prefer `FACTORY_ADMIN_PASSWORD_HASH`. |
| `admin_email` | string | `""` | Address of the first admin, for sign-in codes. Read only when that user is created; use `factory user set-email` later. |
| `secret_key` | string | `""` | Key that signs session cookies. Prefer `FACTORY_SECRET_KEY`. When empty, a key is generated and kept in `data_dir`. |
| `title` | string | `"Software Factory"` | Name of the factory in the nav bar, page titles and emails. At most 80 characters. |
| `project_name` | string | `""` | Name of the project target in the UI. When empty, the target's key is shown. |
| `public_url` | string | `""` | Address where users reach the server, starting with `http://` or `https://`. Used for links in invitations and hook events. Users cannot be invited without it. |
| `secure_cookies` | `true`, `false` or `"auto"` | `"auto"` | Whether browsers send the cookies over https only. `"auto"` means yes when `public_url` is https. |

## auth

| Key | Type | Default | Meaning |
|---|---|---|---|
| `two_factor` | `"email"`, `"off"` or `"auto"` | `"auto"` | Whether a 6-digit code is emailed after the password. `"auto"` means `"email"` when `[email]` is configured, else `"off"`. |
| `code_ttl_minutes` | integer | `10` | Minutes a sign-in code stays valid. |
| `temp_password_hours` | integer | `72` | Hours the temporary password in an invitation stays valid. |
| `min_password_length` | integer | `12` | Shortest password a user may choose. At least 8. |

## email

The SMTP password comes from `FACTORY_SMTP_PASSWORD`.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `kind` | `"smtp"`, `"outbox"` or `"none"` | `"none"` | How mail is sent. `"outbox"` writes messages, with their codes and passwords, to files in `data_dir/outbox`; use it for development only. |
| `host` | string | `""` | SMTP server. Required for `"smtp"`. |
| `port` | integer | `587` | SMTP port. Port 465 always uses implicit TLS. |
| `starttls` | boolean | `true` | Switch to TLS after connecting, on ports other than 465. |
| `username` | string | `""` | SMTP user. When empty, the factory does not log in. It refuses to send credentials without TLS, except to the local host. |
| `from_addr` | string | `""` | Sender address. Required for `"smtp"`. |

## models

One key per agent role. The value is `"provider:model"`. The built-in providers
are `anthropic`, `openai` and `fake`. A Python package can add others through the
`factory.llm_providers` entry point group.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `triage` | string | `"anthropic:claude-sonnet-5-5"` | Model that writes the advisory note on a proposed issue. |
| `implement` | string | `"anthropic:claude-sonnet-5-5"` | Model that implements accepted issues. |
| `review` | string | `"anthropic:claude-sonnet-5-5"` | Model that writes the advisory review of a branch. |
| `retro` | string | `"anthropic:claude-sonnet-5-5"` | Model that turns feedback and failed runs into proposed issues. |

`fake:<name>` replays a script that is registered in Python code, as the tests
and the smoke test do. Any other name finishes every run at once without doing
anything.

## max_output_tokens

| Key | Type | Default | Meaning |
|---|---|---|---|
| `triage`, `implement`, `review`, `retro` | integer | `16000` | Most tokens in one model reply of that role, thinking included. The budget reserves this much output before every call. |

## budget

Costs are in US dollars. A day is a UTC day. The factory reserves the highest
possible cost of a model call before it makes the call, so a run stops a little
below its limit. `0` allows nothing; it does not mean "no limit".

These limits can also be changed on the Controls page. A value saved there is
kept in the database and overrides this file.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `max_cost_per_run` | number | `2.0` | Most that one agent run may cost. |
| `max_cost_per_issue` | number | `10.0` | Most that all runs of one issue may cost together. |
| `max_tokens_per_run` | integer | `2000000` | Most tokens that one run may use, input and output together. |
| `max_cost_per_day` | number | `20.0` | Most that all runs may cost in a day. When it is reached, no new work starts until the next day. |
| `max_cost_per_day_per_target` | number | `15.0` | The same limit for each target. |
| `max_agent_issues_per_day` | integer | `10` | Most issues that agents may file in a day. |
| `max_feedback_per_run` | integer | `5` | Most feedback items that are recorded from one run. |
| `max_feedback_per_day` | integer | `50` | Most feedback items that are recorded in a day. |

## prices

| Key | Type | Default | Meaning |
|---|---|---|---|
| `"provider:model"` | list of 2 or 4 numbers | built-in table | Price of a model in dollars per million tokens: `[input, output]` or `[input, output, cache_read, cache_write]`. |

The key must equal the value in `[models]`. With two numbers, a cache read costs
0.1 times and a cache write 1.25 times the input price. A model that has no price
here or in the built-in table is budgeted at a high fallback price, with a
warning in the log.

## orchestrator

| Key | Type | Default | Meaning |
|---|---|---|---|
| `poll_seconds` | number | `5.0` | Pause between two looks at the issue repos. |
| `workers` | integer | `4` | Most agent runs at the same time, over all targets. At least 1. |
| `max_attempts` | integer | `3` | Attempts to implement an issue before it is blocked. |
| `max_steps` | integer | `60` | Most model replies in one run of any role. |
| `retro_interval_hours` | number | `24.0` | Hours between scheduled Retro runs. They run only when there is new feedback. `0` switches the schedule off. |
| `retro_feedback_threshold` | integer | `10` | New feedback items that start a Retro run before its time. |
| `retro_failure_threshold` | integer | `3` | Failed runs since the last Retro that start one before its time. |
| `artifact_keep_days` | number | `0` | Days after which the artifacts of merged and rejected issues are deleted. `0` keeps them. |
| `delete_closed_branches` | boolean | `false` | Delete the remote `agent/*` branch of a merged or rejected issue, if its head is still the one recorded on the issue. |

## sandbox

Where agent commands, `test_cmd` and `build_cmd` run. `[targets.<name>.sandbox]`
overrides any of these keys for one target.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `kind` | `"docker"` or `"local"` | `"docker"` | `"local"` runs commands on the host without isolation, and only when `FACTORY_ALLOW_UNSAFE=1` is set. |
| `image` | string | `"python:3.12-slim"` | Docker image. It must contain everything that `test_cmd` needs. The default has neither git nor pytest, so build and name an image as the README describes. |
| `memory` | string | `"2g"` | Memory limit of a container, as for `docker run --memory`. |
| `cpus` | string | `"2"` | CPU limit of a container, as for `docker run --cpus`. Write it in quotes. |
| `timeout` | integer | `600` | Seconds after which a command is killed. |
| `network` | string | `"none"` | Docker network of a container. `"bridge"` gives agents internet access. |
| `env` | table of strings | `{}` | Extra variables for sandboxed commands. Names that look like credentials, such as `*_KEY` or `*_TOKEN`, are refused. A target's `env` is added to the global one. |

`"local"` ignores `image`, `memory`, `cpus` and `network`.

## hooks

Each `[[hooks]]` entry runs a command when something happens. The event is
written to its standard input as JSON. See section 4.4.1 of
[DESIGN.md](../DESIGN.md) for the fields.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | required | Unique name, shown on the Controls page. At most 60 characters. |
| `on` | list of strings | required | Events to send: `issue.created`, `issue.transition`, `issue.comment`, `budget.cap_hit`, `attention` (a human has something to do) or `to:<status>`. |
| `command` | list of strings | required | Program and arguments. No shell is used. |
| `timeout_seconds` | number | `10.0` | Seconds after which the command is killed. At most 300. |
| `env` | table of strings | `{}` | Variables for the command. A value `"$NAME"` is read from the server's environment. Apart from these the command gets only `PATH`, `HOME`, `LANG`, `LC_ALL` and `TZ`. |

## deploy

Used by `factory supervise` and `factory release`.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `enabled` | boolean | `true` | Deploy the factory after a merge to the factory target. When false, restarts and `factory release` still work. |
| `releases_dir` | string | `"releases"` | Directory of the releases and the `current` symlink. |
| `keep_releases` | integer | `0` | Releases to keep after a successful deploy. The running release and the one before it are always kept. `0` keeps all. |
| `build_cmd` | string | see below | Shell command that builds a release, run in its checkout. |
| `smoke_cmd` | string | `".venv/bin/python -m factory.smoke"` | Shell command that must succeed before a release goes live. |
| `serve_cmd` | string | `".venv/bin/python -m factory.cli serve"` | Command that starts the server. `--config` and the path of this file are added to it. No shell is used. |
| `health_url` | string | `"http://127.0.0.1:8000/healthz"` | Address that must answer with status 200 after a restart. |
| `health_timeout` | number | `60.0` | Seconds to wait for that answer before the previous release is restored. |
| `build_timeout` | number | `1800.0` | Seconds `build_cmd` may run, and again `smoke_cmd`, before the deploy fails. |

The default `build_cmd` creates `.venv` in the release and installs the factory
into it, with the versions in `constraints.txt` if that file exists.

## targets

One `[targets.<name>]` table per project. At least one is required. The name is
used in URLs, in `data_dir` and on the command line, so do not change it later.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `code_repo` | string | required | Path or URL of the git repo with the code. A path may start with `~`. A missing local repo is created. |
| `issues_repo` | string | `""` | Path or URL of the git repo with the issues, on its `main` branch. A missing local repo is created. When empty, the issues are kept only in `data_dir`, without a second copy. |
| `test_cmd` | string | `"true"` | Shell command that must succeed before a branch goes to review, and again at merge. The default accepts everything. |
| `build_cmd` | string | `""` | Shell command that runs after the tests pass. If it fails, the attempt fails. It does not run again at merge. |
| `artifacts` | list of strings | `[]` | Globs, relative to the checkout, of files to keep from a successful run and show on the review page, such as screenshots and builds. |
| `artifact_max_mb` | integer | `200` | Most megabytes of artifacts to keep per run. At most 500 files are kept. |
| `protected_paths` | list of strings | `[]` | Files and directories whose changes get a warning on the review page. |
| `main_branch` | string | `"main"` | Branch that agents start from and that approved work is merged into. |
| `concurrency` | integer | `2`, or `1` for the factory target | Most issues of this target that are implemented at the same time. |
| `is_factory` | boolean | `true` for the name `factory`, else `false` | This target is the factory's own code: merges are deployed, and Retro runs are charged to it. Set it on one target at most. |

Without a factory target, Retro uses the first target.

### targets.\<name\>.context

What an agent is told about the project at the start of a run.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `knowledge_files` | list of strings | `["AGENTS.md"]` | Files whose full text is given to the agent. Missing files are skipped. The title of every `docs/*.md` file is listed as well. |
| `max_tokens` | integer | `12000` | Approximate size limit of the context, at 4 characters per token. The task is kept first, then project knowledge, code map, history and run parameters. |
| `include_similar_issues` | boolean | `true` | Include up to three similar merged issues. |
| `code_map` | `"ast"` or `"none"` | `"ast"` | `"ast"` lists the files and the classes and functions of Python files. `"none"` leaves both out. |

### targets.\<name\>.sandbox

Any key of [sandbox](#sandbox). Keys that are not set keep the global value.

## Environment variables

| Variable | Meaning |
|---|---|
| `FACTORY_CONFIG` | Path of the config file when `--config` is not given. |
| `FACTORY_ADMIN_PASSWORD_HASH` | Overrides `[server] admin_password_hash`. |
| `FACTORY_ADMIN_EMAIL` | Overrides `[server] admin_email`. |
| `FACTORY_SECRET_KEY` | Overrides `[server] secret_key`. |
| `FACTORY_SMTP_PASSWORD` | Password for the SMTP server. |
| `ANTHROPIC_API_KEY` | Key for `anthropic:` models. |
| `OPENAI_API_KEY` | Key for `openai:` models. |
| `FACTORY_ALLOW_UNSAFE` | `1` allows `[sandbox] kind = "local"`. |
| `FACTORY_RELEASE` | Name of the running release, set by the supervisor. Do not set it yourself. |
| `FACTORY_TEST_DOCKER` | `1` makes the test suite run its Docker tests. They need the sandbox images. |

`git` runs with the environment of the factory, so credential helpers and SSH
agents work as usual. The factory never answers a password prompt.
