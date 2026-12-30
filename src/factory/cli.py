"""`factory` command line."""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys
from contextlib import contextmanager

from .core.config import load_config
from .core.models import Status, human
from .core.statemachine import TransitionError
from .vcs.git import GitError

SHUTDOWN_DRAIN = 10.0  # seconds; the supervisor kills a server that has not stopped after 30
# Only while a human still has to decide before an agent (re)starts: accepted text must not change under the decision.
EDITABLE = (Status.PROPOSED, Status.NEEDS_INFO, Status.BLOCKED)


class CliError(Exception):
    """An expected failure: main() prints it without a traceback."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def _config(args):
    try:
        return load_config(args.config)
    except FileNotFoundError:
        raise CliError(f"no config file at {args.config}: copy factory.toml.example, or name one with --config or "
                       "FACTORY_CONFIG", 2) from None
    except (OSError, ValueError) as e:
        raise CliError(f"{args.config}: {e}", 2) from e


def _fx(args):
    from .runtime import Factory, bootstrap_repos, check_remotes
    cfg = _config(args)
    target = getattr(args, "target", None)
    if target is not None and target not in cfg.targets:
        raise CliError(f"unknown target {target!r}; use one of: {', '.join(cfg.targets)}", 2)
    try:
        bootstrap_repos(cfg)
        problem = check_remotes(cfg)
        if problem:
            raise CliError(problem)
        return Factory(cfg)
    except OSError as e:  # a data or repo directory that cannot be created or written
        raise CliError(str(e)) from e


def _issue(store, issue_id: str):
    if not issue_id.isdigit() or not (store.workdir / "issues" / issue_id / "issue.md").exists():
        raise CliError(f"no such issue {issue_id} in {store.target}")
    return store.get(issue_id)


@contextmanager
def _store_write():
    """The store checks again under its lock and may refuse a write, for example when the status has changed since."""
    try:
        yield
    except (ValueError, TransitionError) as e:
        raise CliError(str(e)) from e


def cmd_issue(args) -> int:
    fx = _fx(args)
    try:
        return _issue_action(args, fx)
    finally:  # one event at most, so every hook gets its full timeout
        fx.events.drain(sum(h.timeout_seconds for h in fx.cfg.hooks) + 5)


def _issue_action(args, fx) -> int:
    actor = human(os.environ.get("USER") or "cli")
    if args.action == "list":
        for name, store in fx.stores.items():
            if args.target in (None, name):
                for i in store.list():
                    print(f"{name}/{i.id}\t{i.status.value}\t{i.title}")
        return 0
    store = fx.stores[args.target]
    if args.action in ("create", "edit") and args.title is not None and not args.title.strip():
        raise CliError("--title must not be empty", 2)
    if args.action == "create":
        # the CLI can only ever create `proposed` issues; accepting happens in the authenticated web UI
        with _store_write():
            i = store.create(title=args.title, body=args.body or "", actor=actor)
        print(f"{args.target}/{i.id} created (proposed)")
    elif args.action == "show":
        i = _issue(store, args.id)
        print(f"{i.target}/{i.id} [{i.status.value}] {i.title}\norigin: {i.origin}\n\n{i.body}")
        for c in i.comments:
            print(f"\n--- {c.kind} by {c.author}\n{c.body}")
    elif args.action == "comment":
        if not args.body.strip():
            raise CliError("--body must not be empty", 2)
        i = _issue(store, args.id)
        with _store_write():
            c = store.comment(i.id, author=actor, body=args.body)
        print(f"{args.target}/{args.id} comment {c.n} added")
    elif args.action == "edit":
        if args.title is None and args.body is None:
            raise CliError("nothing to change: give --title, --body or both", 2)
        i = _issue(store, args.id)
        if i.status not in EDITABLE:
            raise CliError(f"{args.target}/{i.id} is {i.status.value}; only {', '.join(s.value for s in EDITABLE)} "
                           "issues can be edited. Add a comment instead")
        title = i.title if args.title is None else args.title.strip()
        body = i.body if args.body is None else args.body.strip()
        if (title, body) == (i.title, i.body):
            print(f"{args.target}/{i.id} unchanged")
            return 0
        with _store_write():
            store.edit(i.id, actor=actor, title=title, body=body)
        print(f"{args.target}/{i.id} edited")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    from .orchestrator.scheduler import Scheduler
    from .runtime import unseeded_repos
    from .web.app import create_app
    fx = _fx(args)
    cfg = fx.cfg
    if cfg.auth.two_factor == "email" and cfg.email.kind == "none":
        print("error: [auth] two_factor = \"email\" needs a mailer. Configure [email] (kind = \"smtp\"), or set "
              "[auth] two_factor = \"off\" to sign in with a password only.", file=sys.stderr)
        return 2
    from .web.auth import seed_admin_problem
    has_users = _has_users(fx)
    if not cfg.server.admin_password_hash and not has_users:
        print("warning: no admin password hash configured and no users exist; nobody can log in "
              "(run `factory hash-password`, or `factory user create`)", file=sys.stderr)
    problem = seed_admin_problem(cfg.server, cfg.auth) if cfg.server.admin_password_hash and not has_users else ""
    if problem:  # the first admin is created from the config on this start: refuse rather than seed a broken one
        print(f"error: {problem}", file=sys.stderr)
        return 2
    problem = unseeded_repos(fx)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    if cfg.auth.two_factor == "off":
        print("warning: two-factor sign-in is off (configure [email] to turn on emailed sign-in codes)",
              file=sys.stderr)
    if cfg.auth.two_factor == "email" and has_users and not _any_email(fx):
        print("warning: server.admin_email is not set; the admin cannot receive sign-in codes "
              "(set it, or run `factory user set-email`)", file=sys.stderr)
    if not cfg.server.public_url:
        print("warning: server.public_url is not set; inviting users by email will not work", file=sys.stderr)
    sch = Scheduler(fx)
    sch.start()
    app = create_app(fx, sch)

    def stop() -> None:
        sch.stop()
        fx.events.drain(SHUTDOWN_DRAIN)

    def terminated(signum, frame):  # uvicorn shuts down, then raises SIGTERM again: nothing after run() is reached
        stop()
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)  # end now, as without this handler, not when the last agent run is done
    signal.signal(signal.SIGTERM, terminated)
    try:
        uvicorn.run(app, host=fx.cfg.server.host, port=fx.cfg.server.port, log_level="info")
    finally:
        stop()
    return 0


def _has_users(fx) -> bool:
    from .core.users import UserStore
    return UserStore(fx.db).count() > 0


def _any_email(fx) -> bool:
    from .core.users import UserStore
    return any(u.email for u in UserStore(fx.db).list())


def cmd_user(args) -> int:
    """Break-glass user administration for whoever can run commands on the host (no web session needed)."""
    from .core.users import ROLES, UserError, UserStore
    from .web.app import _secret
    from .web.auth import Auth, hash_password
    from .web.mail import make_mailer
    fx = _fx(args)
    cfg = fx.cfg
    users = UserStore(fx.db, _secret(fx))
    auth = Auth(_secret(fx), users, cfg.auth, make_mailer(cfg.email, cfg.data_dir), title=cfg.server.title,
                public_url=cfg.server.public_url)
    actor = f"cli:{os.environ.get('USER', 'cli')}"
    try:
        if args.action == "list":
            for u in users.list():
                state = "disabled" if u.disabled else "must-change-password" if u.must_change else "active"
                print(f"{u.username}\t{u.role}\t{u.email or '-'}\t{state}")
            return 0
        if args.action == "create":
            if not auth.mailer.configured or not cfg.server.public_url:  # check before the user exists
                print("error: new users are invited by email: configure [email] and server.public_url first",
                      file=sys.stderr)
                return 2
            u = users.create(args.name, args.email, ROLES[args.role or "viewer"], password_hash="", created_by=actor,
                             must_change=True)
            users.audit(actor, "user_created", u.username, f"role={u.role}")
            print("invite sent" if auth.invite(u, actor) else "created, but the invitation email failed "
                  "(fix [email] and run `factory user invite`)")
            return 0
        u = users.by_name(args.name)
        if not u:
            print(f"error: no such user: {args.name}", file=sys.stderr)
            return 1
        if args.action == "invite":
            print("invite sent" if auth.invite(u, actor, reset=True) else "the invitation email failed; nothing was changed")
        elif args.action == "set-password":
            pw = getpass.getpass("New password: ")
            if pw != getpass.getpass("Again: "):
                print("passwords differ", file=sys.stderr)
                return 1
            auth.validate_new_password(pw)
            users.set_password(u.id, hash_password(pw))
            users.audit(actor, "password_set_cli", u.username)
        elif args.action == "set-email":
            users.set_email(u.id, args.email)
            users.audit(actor, "email_changed", u.username, "email changed")
        elif args.action == "set-role":
            users.set_perms(u.id, ROLES[args.role])
            users.audit(actor, "perms_changed", u.username, f"role={args.role}")
        elif args.action in ("disable", "enable"):
            users.set_disabled(u.id, args.action == "disable")
            users.audit(actor, f"user_{args.action}d", u.username)
        print("ok")
    except UserError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_supervise(args) -> int:
    from .deploy.supervisor import Supervisor
    Supervisor(_config(args), args.config).run()
    return 0


def cmd_release(args) -> int:
    """Bootstrap/force a release: build, smoke-test and point `current` at it."""
    from .deploy.supervisor import Supervisor
    sup = Supervisor(_config(args), args.config)
    t = sup.cfg.targets[sup.cfg.factory_target]
    from .vcs.git import resolve_commit
    args.sha = resolve_commit(t.code_repo, args.sha)
    from .deploy.release import build_release
    try:
        dest = build_release(sup.cfg.deploy, t.code_repo, args.sha, sup.releases)
    except GitError:
        raise
    except RuntimeError as e:  # the build or smoke test failed; the message ends with its output
        raise CliError(str(e)) from e
    sup._point_current(dest)
    print(f"current -> {dest}")
    return 0


def cmd_smoke(args) -> int:
    from .smoke import main as smoke_main
    return smoke_main()


def cmd_hash(args) -> int:
    from .web.auth import hash_password
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Again: "):
        print("passwords differ", file=sys.stderr)
        return 1
    print(hash_password(pw))
    return 0


class _Version(argparse.Action):
    def __call__(self, parser, *_):
        from importlib.metadata import packages_distributions, version
        dists = packages_distributions().get(__package__)  # the distribution need not be named like the package
        print(f"factory {version(dists[0]) if dists else '(not installed)'}")
        parser.exit()


def _action_first(argv: list[str]) -> list[str]:
    """`factory issue --target x list` worked before each action had its own options: move them behind the action."""
    i = 0
    while i < len(argv) and argv[i].startswith("-"):  # options before the command: only --config takes a value
        i += 2 if argv[i] == "--config" else 1
    if i >= len(argv) or argv[i] not in ("issue", "user"):
        return argv
    j = i + 1
    while j < len(argv) and argv[j].startswith("--") and argv[j] != "--help":
        j += 1 if "=" in argv[j] else 2
    return argv[:i + 1] + argv[j:j + 1] + argv[i + 1:j] + argv[j + 1:]


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="factory", description="Run and administer the software factory.")
    ap.add_argument("--config", metavar="FILE", default=os.environ.get("FACTORY_CONFIG", "factory.toml"),
                    help="the config file (default: $FACTORY_CONFIG, else factory.toml)")
    ap.add_argument("--version", action=_Version, nargs=0, help="show the version and exit")

    def add(sub, name: str, fn, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text[0].upper() + text[1:] + ".")
        p.add_argument("--config", metavar="FILE", default=argparse.SUPPRESS, help="the config file")
        p.set_defaults(fn=fn)
        return p

    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    add(sub, "serve", cmd_serve, "run the web UI and the orchestrator")
    add(sub, "supervise", cmd_supervise, "run the current release, and deploy new ones when asked to")
    p = add(sub, "release", cmd_release, "build a release of the factory from a commit and make it the current one")
    p.add_argument("sha", help="the commit to build, from the factory target's code repo")
    add(sub, "smoke", cmd_smoke, "run the offline end-to-end check")
    add(sub, "hash-password", cmd_hash, "prompt for a password and print its hash for FACTORY_ADMIN_PASSWORD_HASH")

    actions = add(sub, "user", cmd_user, "manage users from the host, without signing in").add_subparsers(
        dest="action", required=True, metavar="ACTION")
    add(actions, "list", cmd_user, "list users")
    for name, text in (("create", "create a user and email an invitation"),
                       ("invite", "email a new temporary password"),
                       ("set-password", "prompt for a new password and set it"),
                       ("set-email", "change the address for invitations and sign-in codes"),
                       ("set-role", "replace a user's permissions with those of a role"),
                       ("disable", "block a user from signing in"),
                       ("enable", "let a disabled user sign in again")):
        p = add(actions, name, cmd_user, text)
        p.add_argument("name", help="the user name")
        if name in ("create", "set-email"):
            p.add_argument("--email", required=True, help="the email address")
        if name in ("create", "set-role"):
            p.add_argument("--role", required=name == "set-role",
                           choices=["viewer", "contributor", "reviewer", "operator", "admin"],
                           help="the role" + (" (default: viewer)" if name == "create" else ""))

    actions = add(sub, "issue", cmd_issue, "file, read and comment on issues").add_subparsers(
        dest="action", required=True, metavar="ACTION")
    for name, text in (("create", "file a proposed issue (accept it in the web UI)"), ("list", "list issues"),
                       ("show", "show an issue and its comments"), ("comment", "add a comment to an issue"),
                       ("edit", "change the title or body of an issue that is waiting for a human")):
        p = add(actions, name, cmd_issue, text)
        p.add_argument("--target", required=name != "list", help="a [targets.<name>] of the config"
                       + (" (default: all)" if name == "list" else ""))
        if name not in ("create", "list"):
            p.add_argument("--id", required=True, help="the issue number as listed, for example 0001")
        if name in ("create", "edit"):
            p.add_argument("--title", required=name == "create", help="one line")
        if name in ("create", "edit", "comment"):
            p.add_argument("--body", required=name == "comment", help="markdown text")
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(_action_first(sys.argv[1:] if argv is None else list(argv)))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        return args.fn(args)
    except CliError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code
    except GitError as e:
        print(f"error: {' '.join(str(e).split())}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
