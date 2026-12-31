"""Configuration loading (factory.toml)."""
from __future__ import annotations

import json
import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import get_type_hints

from .events import HookConfig, validate_hook

ROLES = ("triage", "implement", "review", "retro")
# Room for thinking plus a large file in one write_file call. Every model the built-in adapters price accepts it (the
# lowest output limit is 16,384), and the budget reserves it in full before each call, so more would strand more budget.
DEFAULT_MAX_OUTPUT_TOKENS = 16_000
CODE_MAPS = ("ast", "none")  # what agents/context.py implements
SANDBOX_KINDS = ("docker", "local")


@dataclass
class ContextConfig:
    knowledge_files: list[str] = field(default_factory=lambda: ["AGENTS.md"])
    max_tokens: int = 12000
    include_similar_issues: bool = True
    code_map: str = "ast"  # one of CODE_MAPS


@dataclass
class TargetConfig:
    name: str = ""
    code_repo: str = ""
    issues_repo: str = ""
    test_cmd: str = "true"
    build_cmd: str = ""
    protected_paths: list[str] = field(default_factory=list)
    main_branch: str = "main"
    concurrency: int = 2
    is_factory: bool = False
    context: ContextConfig = field(default_factory=ContextConfig)
    # globs (relative to the worktree) of files to keep from a run: screenshots, builds. See orchestrator/artifacts.py
    artifacts: list[str] = field(default_factory=list)
    artifact_max_mb: int = 200
    # this target's sandbox: the global [sandbox] section with this target's overrides applied (set by from_dict)
    sandbox: SandboxConfig | None = None


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: str = "data"
    admin_user: str = "admin"
    admin_password_hash: str = ""
    secret_key: str = ""
    title: str = "Software Factory"  # the factory's own name: nav bar, page titles
    project_name: str = ""           # what the project target is called in the UI; "" shows the target key
    public_url: str = ""             # where users reach this server; used for sign-in links in email, never the Host header
    admin_email: str = ""            # the seeded admin's address (also FACTORY_ADMIN_EMAIL); needed for email 2FA
    secure_cookies: bool | str = "auto"  # the Secure flag on cookies: true, false, or "auto": when public_url is https


def display_name(name: str, value, *, default: str = "") -> str:
    """Validate a name that is shown in the UI. Rendering escapes it; this keeps it to one short printable line."""
    if not isinstance(value, str):
        raise ValueError(f"{name}: must be a string")
    v = value.strip() or default
    if len(v) > 80 or not v.isprintable():
        raise ValueError(f"{name}: must be at most 80 printable characters on one line")
    return v


@dataclass
class AuthConfig:
    two_factor: str = "auto"         # "email": a code is emailed after the password; "off"; "auto" (the default):
                                     # "email" when [email] is configured, else "off", so configs without a mailer
                                     # keep starting
    code_ttl_minutes: int = 10
    temp_password_hours: int = 72
    min_password_length: int = 12


@dataclass
class EmailConfig:
    """Outgoing mail. The SMTP password is read from FACTORY_SMTP_PASSWORD, never from this file."""
    kind: str = "none"               # "smtp" | "outbox" (writes files under data_dir/outbox: dev and tests only) | "none"
    host: str = ""
    port: int = 587
    starttls: bool = True            # port 465 always uses implicit TLS
    username: str = ""
    from_addr: str = ""


@dataclass
class BudgetConfig:
    max_cost_per_run: float = 2.0
    max_cost_per_issue: float = 10.0       # across all runs (attempts, re-queues, reviews) of one issue
    max_tokens_per_run: int = 2_000_000
    max_cost_per_day: float = 20.0
    max_cost_per_day_per_target: float = 15.0
    max_agent_issues_per_day: int = 10
    max_feedback_per_run: int = 5
    max_feedback_per_day: int = 50


def budget_value(name: str, value, kind: type) -> float | int:
    """Validate one budget limit. Rejects NaN and infinity (NaN compares false with everything, which would
    silently switch the limit off), negatives, and fractions for count limits. Raises ValueError."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: not a number: {value!r}") from None
    if not math.isfinite(v):
        raise ValueError(f"{name}: must be a finite number, got {value!r}")
    if v < 0:
        raise ValueError(f"{name}: must be >= 0, got {value!r}")
    if kind is int:
        if v != int(v):
            raise ValueError(f"{name}: must be a whole number, got {value!r}")
        return int(v)
    return v


def price_value(spec: str, value) -> list[float]:
    """[input, output] or [input, output, cache_read, cache_write], USD per million tokens."""
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 4):
        raise ValueError(f"prices.{spec}: expected [input, output] or [input, output, cache_read, cache_write]")
    return [budget_value(f"prices.{spec}", v, float) for v in value]


@dataclass
class OrchestratorConfig:
    poll_seconds: float = 5.0
    workers: int = 4
    max_attempts: int = 3
    max_steps: int = 60
    retro_interval_hours: float = 24.0
    retro_feedback_threshold: int = 10
    retro_failure_threshold: int = 3
    artifact_keep_days: float = 0    # delete a closed issue's run artifacts after this many days; 0 keeps them
    delete_closed_branches: bool = False  # delete the remote agent/* branch of a merged or rejected issue


@dataclass
class SandboxConfig:
    kind: str = "docker"  # "docker" | "local" (tests only)
    image: str = "python:3.12-slim"
    memory: str = "2g"
    cpus: str = "2"
    timeout: int = 600
    network: str = "none"
    # extra environment for sandboxed commands (e.g. SDL_VIDEODRIVER). Not for secrets: the sandbox has none.
    env: dict[str, str] = field(default_factory=dict)


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")


def sandbox_env(env: dict) -> dict[str, str]:
    """Validate `[sandbox] env`. Sandboxed code must never see credentials, so names that look like secrets
    are refused outright rather than trusted to be harmless."""
    if not isinstance(env, dict):
        raise ValueError("sandbox.env must be a table of NAME = \"value\"")
    out = {}
    for k, v in env.items():
        if not _ENV_NAME.match(str(k)):
            raise ValueError(f"sandbox.env: invalid variable name {k!r}")
        if any(w in k.upper() for w in _SECRET_WORDS):
            raise ValueError(f"sandbox.env: {k} looks like a credential; the sandbox must not receive secrets")
        if not isinstance(v, str) or "\0" in v:
            raise ValueError(f"sandbox.env.{k}: value must be a string")
        out[str(k)] = v
    return out


@dataclass
class DeployConfig:
    enabled: bool = True             # false: a factory merge is not deployed (restarts from Controls still work)
    releases_dir: str = "releases"
    keep_releases: int = 0           # after a deploy, delete all but this many of the newest releases; 0 keeps all
    # a release of an older commit has no constraints.txt: its dependencies are then not pinned
    build_cmd: str = ("python3 -m venv .venv && .venv/bin/pip install -q -e . "
                      "$(test ! -f constraints.txt || echo -c constraints.txt)")
    smoke_cmd: str = ".venv/bin/python -m factory.smoke"
    serve_cmd: str = ".venv/bin/python -m factory.cli serve"
    health_url: str = "http://127.0.0.1:8000/healthz"
    health_timeout: float = 60.0
    build_timeout: float = 1800.0    # seconds for build_cmd, and again for smoke_cmd


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    models: dict[str, str] = field(default_factory=dict)
    max_output_tokens: dict[str, int] = field(default_factory=dict)  # role -> most tokens in one model reply
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    orchestrator: OrchestratorConfig = field(default_factory=OrchestratorConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    deploy: DeployConfig = field(default_factory=DeployConfig)
    targets: dict[str, TargetConfig] = field(default_factory=dict)
    hooks: list[HookConfig] = field(default_factory=list)
    prices: dict[str, list[float]] = field(default_factory=dict)  # "provider:model" -> USD per 1M tokens
    base_dir: Path = field(default_factory=Path.cwd)

    @property
    def data_dir(self) -> Path:
        p = Path(self.server.data_dir)
        return p if p.is_absolute() else self.base_dir / p

    @property
    def factory_target(self) -> str:
        for t in self.targets.values():
            if t.is_factory:
                return t.name
        return next(iter(self.targets))

    def target_label(self, target: str) -> str:
        """How a target is named in the UI. `server.project_name` labels the project (the first target that is not
        the factory); every other target, and the project when no name is set, shows its key. The key stays the
        identifier in URLs, data paths and git history."""
        t = self.targets.get(target)
        if t and not t.is_factory and self.server.project_name:
            if target == next((n for n, x in self.targets.items() if not x.is_factory), None):
                return self.server.project_name
        return target

    def sandbox_for(self, target: str | None) -> SandboxConfig:
        t = self.targets.get(target) if target else None
        return (t.sandbox if t and t.sandbox else None) or self.sandbox

    def model_for(self, role: str) -> str:
        return self.models.get(role) or "anthropic:claude-sonnet-5-5"

    def max_output_for(self, role: str) -> int:
        return self.max_output_tokens.get(role, DEFAULT_MAX_OUTPUT_TOKENS)


def is_local_repo(url: str) -> bool:
    """A path on this machine, as opposed to a URL (scheme://...) or an scp-like host:path."""
    return "://" not in url and ":" not in url.split("/")[0]


def repo_location(url: str, base_dir: Path) -> str:
    """Local repo paths are relative to the config file, like data_dir, not to wherever the command was started."""
    if not url or not is_local_repo(url):
        return url
    return os.path.join(base_dir, os.path.expanduser(url))


def _table(name: str, value) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name}: must be a table, got {value!r}")
    return value


def _build(cls, data: dict):
    known = {f.name for f in fields(cls)}
    unknown = set(_table(cls.__name__, data)) - known
    if unknown:
        raise ValueError(f"unknown config keys for {cls.__name__}: {sorted(unknown)}")
    return cls(**data)


_TYPES = {str: "a string", bool: "true or false", int: "a whole number", float: "a number"}


def _typed(where: str, obj):
    """Check a section's values against its dataclass, so that a wrong type fails at load and not in the middle of
    a run. Only plain types and lists of strings are checked here."""
    for name, kind in get_type_hints(type(obj)).items():
        v = getattr(obj, name)
        if kind == list[str]:
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{where}.{name}: must be a list of strings, got {v!r}")
        elif kind in _TYPES:
            ok = isinstance(v, (int, float) if kind is float else kind)
            if not ok or (isinstance(v, bool) and kind is not bool):  # a bool is an int to Python
                raise ValueError(f"{where}.{name}: must be {_TYPES[kind]}, got {v!r}")
    return obj


def _one_of(name: str, value, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise ValueError(f"{name}: must be {' or '.join(map(json.dumps, allowed))}, got {value!r}")


def _sandbox(where: str, data: dict) -> SandboxConfig:
    sb = _build(SandboxConfig, data)
    sb.env = sandbox_env(sb.env)
    _typed(where, sb)
    _one_of(f"{where}.kind", sb.kind, SANDBOX_KINDS)
    return sb


def _models(raw: dict) -> dict[str, str]:
    unknown = set(raw) - set(ROLES)
    if unknown:
        raise ValueError(f"unknown roles in models: {sorted(unknown)}; use {sorted(ROLES)}")
    for role, spec in raw.items():
        if not isinstance(spec, str) or (spec and not all(spec.partition(":"))):  # "" means the default model
            raise ValueError(f"models.{role}: must look like \"provider:model\", got {spec!r}")
    return dict(raw)


def from_dict(raw: dict, base_dir: Path | None = None) -> Config:
    raw = dict(raw)
    sections = {f.name for f in fields(Config)} - {"base_dir"}
    unknown = set(raw) - sections
    if unknown:
        raise ValueError(f"unknown config sections: {sorted(unknown)}; use {sorted(sections)}")
    cfg = Config(base_dir=base_dir or Path.cwd())
    cfg.server = _typed("server", _build(ServerConfig, raw.get("server", {})))
    if not 0 <= cfg.server.port <= 65535:
        raise ValueError(f"server.port: must be between 0 and 65535, got {cfg.server.port}")
    cfg.server.title = display_name("server.title", cfg.server.title, default=ServerConfig.title)
    cfg.server.project_name = display_name("server.project_name", cfg.server.project_name)
    cfg.auth = _build(AuthConfig, raw.get("auth", {}))
    if cfg.auth.two_factor not in ("auto", "email", "off"):
        raise ValueError(f"auth.two_factor: must be \"email\", \"off\" or \"auto\", got {cfg.auth.two_factor!r}")
    for name, lo in (("code_ttl_minutes", 1), ("temp_password_hours", 1), ("min_password_length", 8)):
        v = getattr(cfg.auth, name)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= 100_000:
            raise ValueError(f"auth.{name}: must be a whole number >= {lo}, got {v!r}")
    cfg.email = _typed("email", _build(EmailConfig, raw.get("email", {})))
    if cfg.email.kind not in ("none", "smtp", "outbox"):
        raise ValueError(f"email.kind: must be \"smtp\", \"outbox\" or \"none\", got {cfg.email.kind!r}")
    if cfg.email.kind == "smtp" and not (cfg.email.host and cfg.email.from_addr):
        raise ValueError("email: kind \"smtp\" needs host and from_addr")
    if cfg.auth.two_factor == "auto":
        cfg.auth.two_factor = "off" if cfg.email.kind == "none" else "email"
    cfg.models = _models(_table("models", raw.get("models", {})))
    for role, v in raw.get("max_output_tokens", {}).items():
        if role not in ROLES:
            raise ValueError(f"max_output_tokens: unknown role {role!r} (expected one of {', '.join(ROLES)})")
        cfg.max_output_tokens[role] = budget_value(f"max_output_tokens.{role}", v, int)
        if not cfg.max_output_tokens[role]:
            raise ValueError(f"max_output_tokens.{role}: must be at least 1")
    cfg.budget = _build(BudgetConfig, raw.get("budget", {}))
    for f in fields(BudgetConfig):
        setattr(cfg.budget, f.name, budget_value(f"budget.{f.name}", getattr(cfg.budget, f.name), type(f.default)))
    cfg.prices = {spec: price_value(spec, v) for spec, v in _table("prices", raw.get("prices", {})).items()}
    cfg.orchestrator = _typed("orchestrator", _build(OrchestratorConfig, raw.get("orchestrator", {})))
    if cfg.orchestrator.workers < 1:
        raise ValueError(f"orchestrator.workers: must be at least 1, got {cfg.orchestrator.workers}")
    cfg.sandbox = _sandbox("sandbox", raw.get("sandbox", {}))
    cfg.deploy = _typed("deploy", _build(DeployConfig, raw.get("deploy", {})))
    keep = cfg.deploy.keep_releases
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0:
        raise ValueError(f"deploy.keep_releases: must be a whole number >= 0, got {keep!r}")
    if not cfg.deploy.build_timeout > 0:
        raise ValueError(f"deploy.build_timeout: must be above 0, got {cfg.deploy.build_timeout!r}")
    for name, t in _table("targets", raw.get("targets", {})).items():
        t = dict(_table(f"targets.{name}", t))
        ctx = _typed(f"targets.{name}.context", _build(ContextConfig, t.pop("context", {})))
        _one_of(f"targets.{name}.context.code_map", ctx.code_map, CODE_MAPS)
        overrides = dict(_table(f"targets.{name}.sandbox", t.pop("sandbox", {})))
        if "env" in overrides:  # a target's env is added to the global one, not a replacement for it
            overrides["env"] = {**cfg.sandbox.env, **sandbox_env(overrides["env"])}
        sandbox = _sandbox(f"targets.{name}.sandbox", {**vars(cfg.sandbox), **overrides})
        t.setdefault("is_factory", name == "factory")
        t.setdefault("concurrency", 1 if t["is_factory"] else 2)
        tc = _typed(f"targets.{name}", _build(TargetConfig, {**t, "name": name}))
        if not tc.code_repo:
            raise ValueError(f"targets.{name}.code_repo: required")
        tc.code_repo, tc.issues_repo = (repo_location(u, cfg.base_dir) for u in (tc.code_repo, tc.issues_repo))
        tc.context = ctx
        tc.sandbox = sandbox
        for g in tc.artifacts:  # patterns are matched inside the worktree: no escaping it
            if g.startswith("/") or ".." in Path(g).parts:
                raise ValueError(f"targets.{name}.artifacts: pattern must be relative and stay inside the "
                                 f"workspace: {g!r}")
        cfg.targets[name] = tc
    names = set()
    if not isinstance(raw.get("hooks", []), list):
        raise ValueError("hooks: must be an array of tables; write each hook as [[hooks]]")
    for i, h in enumerate(raw.get("hooks", [])):
        hook = validate_hook(_build(HookConfig, h), i)
        if hook.name in names:
            raise ValueError(f"hooks[{i}]: duplicate hook name {hook.name!r}")
        names.add(hook.name)
        cfg.hooks.append(hook)
    if not cfg.targets:
        raise ValueError("config defines no targets")
    cfg.server.admin_password_hash = os.environ.get(
        "FACTORY_ADMIN_PASSWORD_HASH", cfg.server.admin_password_hash)
    cfg.server.secret_key = os.environ.get("FACTORY_SECRET_KEY", cfg.server.secret_key)
    cfg.server.admin_email = os.environ.get("FACTORY_ADMIN_EMAIL", cfg.server.admin_email)
    cfg.server.public_url = cfg.server.public_url.strip().rstrip("/")
    if cfg.server.public_url and not cfg.server.public_url.startswith(("http://", "https://")):
        raise ValueError("server.public_url: must start with http:// or https://")
    if cfg.server.secure_cookies != "auto" and not isinstance(cfg.server.secure_cookies, bool):
        raise ValueError(f"server.secure_cookies: must be true, false or \"auto\", got {cfg.server.secure_cookies!r}")
    return cfg


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    return from_dict(raw, base_dir=path.parent)
