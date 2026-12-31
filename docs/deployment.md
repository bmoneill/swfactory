# Deploying the factory

This is optional. It lets the factory deploy the changes that you merge into its
own code. You can skip it while you learn the workflow, because nothing else
depends on it.

- [How it works](#how-it-works)
- [Start the supervisor](#start-the-supervisor)
- [What a deploy does](#what-a-deploy-does)
- [Restart the factory](#restart-the-factory)
- [Turn deploys off, or build by hand](#turn-deploys-off-or-build-by-hand)

## How it works

The supervisor runs the live factory from `releases/<sha>/`, with a `current`
symlink that points at the running release. It needs a `[targets.factory]` entry
whose `code_repo` has this code. See [Targets](setup.md#targets).

## Start the supervisor

Build the first release from a commit in the factory target's `code_repo`, then
start the supervisor. It runs the server itself, so stop `factory serve` first.
Replace `main` with another commit if you like.

```bash
factory release main
```

```bash
factory supervise
```

Run it in an environment that has the [secrets](setup.md#secrets), because the
server inherits it. Stopping the supervisor (Ctrl-C or `kill`) also stops the
server and any build in progress.

## What a deploy does

After a merge into the `factory` target, the supervisor:

1. builds a new release with `[deploy] build_cmd`, which by default creates a
   virtualenv and installs the versions pinned in `constraints.txt`;
2. runs the smoke test (`smoke_cmd`) in it;
3. points `current` at it and restarts the server;
4. polls `health_url` (`/healthz`);
5. goes back to the previous release if the new one does not become healthy.

A failed build or smoke test leaves the running release as it is. While the
supervisor works, a banner at the top of every page shows its progress, and the
page reloads when the new release is up.

If you change `server.port`, change `[deploy] health_url` too. A change to the
supervisor's own code takes effect only when you restart it by hand.

Set `[deploy] keep_releases` to delete old releases after a successful deploy.
The running release and the one before it are always kept. The default, 0,
deletes nothing.

## Restart the factory

**Controls → Restart the factory** (permission `deploy.restart`) restarts the
running release, for example to pick up changes to `factory.toml`. Runs in
progress are interrupted: their issues are marked `blocked` and need to be
re-queued.

Restart and deploy status need a supervisor that reports status. Without one the
button is disabled, and merging a factory issue warns that the merge may not be
deployed. An older supervisor that does not report status still deploys merges,
until it is restarted by hand.

## Turn deploys off, or build by hand

With `enabled = false` in `[deploy]`, a merge is not deployed. Restarts still
work, and `factory release <sha>` still builds a release, smoke-tests it and
points `current` at it. Restart the factory afterwards to run it.

All `[deploy]` keys are in the
[configuration reference](configuration.md#deploy).
