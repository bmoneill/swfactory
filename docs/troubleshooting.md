# Troubleshooting

- [Installing and starting](#installing-and-starting)
- [Signing in](#signing-in)
- [Runs](#runs)
- [Deploying](#deploying)

## Installing and starting

| Symptom | Likely cause and fix |
|---|---|
| `pytest` or smoke fails after a fresh clone | Check the Python version (3.11+) and that you ran `pip install -e ".[dev]"` inside the virtualenv |
| `no config file at factory.toml` | Copy `factory.toml.example`, or name a file with `--config` or `FACTORY_CONFIG` |
| `unknown config keys` or `unknown config sections` | A typo in `factory.toml`. See the [configuration reference](configuration.md) |
| `cannot read these repos` | Check the URL, the network and your git credentials. Remote repos must exist already |
| `these code repos have no main branch` | A new code repo is empty. Run the commands it prints, see [Seed the code repos](setup.md#seed-the-code-repos) |
| `two_factor = "email" needs a mailer` | Configure `[email]`, or set `[auth] two_factor = "off"` |
| `server.admin_user` or `server.admin_email` … | The first admin is seeded from these: use a valid username, and set an email address when codes are on |
| `gpg failed to sign the data` | Your git config signs every commit, and the factory commits under its own name. Start it with `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false` |

## Signing in

| Symptom | Likely cause and fix |
|---|---|
| Nobody can log in | `FACTORY_ADMIN_PASSWORD_HASH` was unset on the first start (it only seeds the admin), or there is no address or mailer for the code. Use the [host commands](users.md#manage-users-from-the-host) |
| The sign-in code never arrives | `[email]` still has the example values, or `admin_email` was wrong on the first start. Fix `[email]`, or use `factory user set-email` |
| `bad CSRF token: the browser sent no sign-in cookie` | The browser dropped a `Secure` cookie on a plain http page. Use https, or set `[server] secure_cookies = false` |
| `Too many attempts; try later.` | Five failed sign-ins in five minutes. Wait, see [Limits and sessions](users.md#limits-and-sessions) |
| `Too many codes requested; try later.` | A user is sent at most 5 codes an hour |
| Users cannot be invited | Set `[email]` and `[server] public_url` |

## Runs

| Symptom | Likely cause and fix |
|---|---|
| `LocalSandbox is unsandboxed; set FACTORY_ALLOW_UNSAFE=1` | `[sandbox] kind = "local"` without the opt-in variable. Use Docker, or set the variable for a trusted trial |
| The test output of a run is an error from `docker` | Docker is not running, or the [sandbox images](setup.md#build-the-sandbox-images) are not built |
| Tests pass for the agent but fail at merge | `test_cmd` runs in a fresh checkout at merge. Everything it needs must be in the sandbox image |
| Runs fail with a provider error | The API key for that role's provider is missing from the environment of the factory process |
| Runs stop on a budget limit | A `[budget]` cap was reached. Raise it on the **Controls** page; a limit saved there overrides `factory.toml` |
| Accepted issues are not picked up | The factory is paused (**Controls**), or a daily budget is used up |
| Issues are `blocked` after a restart | Runs in progress were interrupted. Press **Re-queue** on each issue |

## Deploying

| Symptom | Likely cause and fix |
|---|---|
| `no release at …` | Build the first release with `factory release <sha>` |
| **Restart the factory** is disabled | No supervisor is reporting status. Run the factory with `factory supervise` |
| A merge to the factory changed nothing | No supervisor is running, `[deploy] enabled = false`, or the build or smoke test failed. See the supervisor's log |
