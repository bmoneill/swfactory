"""`factory` command line."""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys

from .core.config import load_config
from .core.models import human


def _fx(args):
    from .runtime import Factory, bootstrap_repos
    cfg = load_config(args.config)
    bootstrap_repos(cfg)
    return Factory(cfg)


def cmd_issue(args) -> int:
    fx = _fx(args)
    user = os.environ.get("USER", "cli")
    if args.action == "create":
        # the CLI can only ever create `proposed` issues; accepting happens in the authenticated web UI
        i = fx.stores[args.target].create(title=args.title, body=args.body or "", actor=human(user))
        print(f"{args.target}/{i.id} created (proposed)")
    elif args.action == "list":
        for name, store in fx.stores.items():
            if args.target in (None, name):
                for i in store.list():
                    print(f"{name}/{i.id}\t{i.status.value}\t{i.title}")
    elif args.action == "show":
        i = fx.stores[args.target].get(args.id)
        print(f"{i.target}/{i.id} [{i.status.value}] {i.title}\norigin: {i.origin}\n\n{i.body}")
        for c in i.comments:
            print(f"\n--- {c.kind} by {c.author}\n{c.body}")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    from .orchestrator.scheduler import Scheduler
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
    uvicorn.run(app, host=fx.cfg.server.host, port=fx.cfg.server.port, log_level="info")
    sch.stop()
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
        if not args.name:
            print("error: a user name is required", file=sys.stderr)
            return 2
        if args.action == "create":
            if not args.email:
                print("error: --email is required", file=sys.stderr)
                return 2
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
            users.set_email(u.id, args.email or "")
            users.audit(actor, "email_changed", u.username, "email changed")
        elif args.action == "set-role":
            if not args.role:
                print("error: --role is required", file=sys.stderr)
                return 2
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
    Supervisor(load_config(args.config), args.config).run()
    return 0


def cmd_release(args) -> int:
    """Bootstrap/force a release: build, smoke-test and point `current` at it."""
    from .deploy.supervisor import Supervisor
    sup = Supervisor(load_config(args.config), args.config)
    t = sup.cfg.targets[sup.cfg.factory_target]
    from .vcs.git import resolve_commit
    args.sha = resolve_commit(t.code_repo, args.sha)
    from .deploy.release import build_release
    dest = build_release(sup.cfg.deploy, t.code_repo, args.sha, sup.releases)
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="factory")
    ap.add_argument("--config", default=os.environ.get("FACTORY_CONFIG", "factory.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("serve", cmd_serve), ("supervise", cmd_supervise), ("smoke", cmd_smoke),
                     ("hash-password", cmd_hash)):
        p = sub.add_parser(name)
        p.add_argument("--config", dest="config", default=argparse.SUPPRESS)
        p.set_defaults(fn=fn)
    p = sub.add_parser("release")
    p.add_argument("sha")
    p.set_defaults(fn=cmd_release)
    p = sub.add_parser("user")
    p.add_argument("action", choices=["list", "create", "invite", "set-password", "set-email", "set-role",
                                      "disable", "enable"])
    p.add_argument("name", nargs="?")
    p.add_argument("--email")
    p.add_argument("--role", choices=["viewer", "contributor", "reviewer", "operator", "admin"],
                   help="create: defaults to viewer; set-role: required")
    p.set_defaults(fn=cmd_user)
    p = sub.add_parser("issue")
    p.add_argument("action", choices=["create", "list", "show"])
    p.add_argument("--target")
    p.add_argument("--title")
    p.add_argument("--body")
    p.add_argument("--id")
    p.set_defaults(fn=cmd_issue)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
