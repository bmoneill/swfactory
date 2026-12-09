"""`factory` command line."""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys

from .core.config import load_config
from .core.models import Status, human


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
    if not fx.cfg.server.admin_password_hash:
        print("warning: no admin password hash configured; nobody can log in "
              "(run `factory hash-password`)", file=sys.stderr)
    sch = Scheduler(fx)
    sch.start()
    app = create_app(fx, sch)
    uvicorn.run(app, host=fx.cfg.server.host, port=fx.cfg.server.port, log_level="info")
    sch.stop()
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
