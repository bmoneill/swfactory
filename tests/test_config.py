"""Config loading: the example file, validation and repo paths."""
import re
import tomllib
from pathlib import Path

import pytest

from factory.core.config import from_dict, is_local_repo, load_config

ROOT = Path(__file__).resolve().parent.parent
TARGET = {"code_repo": "c", "issues_repo": "i"}


def test_example_config_loads_with_every_commented_example():
    text = (ROOT / "factory.toml.example").read_text()
    from_dict(tomllib.loads(text))
    # uncomment "# key = value" and "# [table]" lines; prose comments stay
    full = re.sub(r'^# (?=(\[+[\w.]+\]+|"?[\w:.-]+"?\s*=\s))', "", text, flags=re.M)
    cfg = from_dict(tomllib.loads(full))
    assert cfg.hooks and cfg.prices and cfg.targets["game"].sandbox.timeout == 1800


@pytest.mark.parametrize("raw,needle", [
    ({"budgets": {}}, r"unknown config sections: \['budgets'\]"),
    ({"base_dir": "/"}, "unknown config sections"),
    ({"models": {"implment": "fake:x"}}, r"unknown roles in models: \['implment'\]"),
    ({"models": {"review": "claude"}}, "models.review: must look like"),
    ({"sandbox": {"kind": "dokcer"}}, 'sandbox.kind: must be "docker" or "local"'),
    ({"sandbox": {"cpus": 2}}, "sandbox.cpus: must be a string"),
    ({"server": {"port": "8000"}}, "server.port: must be a whole number"),
    ({"server": {"port": 80000}}, "server.port: must be between"),
    ({"server": 3}, "must be a table"),
    ({"orchestrator": {"max_steps": True}}, "orchestrator.max_steps: must be a whole number"),
    ({"orchestrator": {"workers": 0}}, "orchestrator.workers: must be at least 1"),
    ({"deploy": {"enabled": "no"}}, "deploy.enabled: must be true or false"),
    ({"hooks": {"name": "h"}}, r"\[\[hooks\]\]"),
    ({"targets": {"p": {**TARGET, "context": {"code_map": "tree-sitter"}}}},
     'targets.p.context.code_map: must be "ast" or "none", got \'tree-sitter\''),
    ({"targets": {"p": {**TARGET, "sandbox": {"kind": "vm"}}}}, "targets.p.sandbox.kind"),
    ({"targets": {"p": {**TARGET, "protected_paths": "src/"}}}, "targets.p.protected_paths: must be a list of strings"),
    ({"targets": {"p": {"issues_repo": "i"}}}, "targets.p.code_repo: required"),
])
def test_config_mistakes_are_refused(tmp_path, raw, needle):
    with pytest.raises(ValueError, match=needle):
        from_dict({"targets": {"p": TARGET}, **raw}, tmp_path)


def test_values_that_loaded_before_still_do(tmp_path):
    cfg = from_dict({"targets": {"p": {"code_repo": "c"}}, "models": {"triage": ""}, "budget": {"max_cost_per_day": "5"},
                     "orchestrator": {"poll_seconds": 5}}, tmp_path)
    assert cfg.model_for("triage").startswith("anthropic:") and cfg.budget.max_cost_per_day == 5.0
    assert cfg.targets["p"].issues_repo == ""  # issues kept only in data_dir


def test_local_repo_paths_are_relative_to_the_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/me")
    (tmp_path / "conf").mkdir()
    path = tmp_path / "conf" / "factory.toml"
    path.write_text('[targets.project]\ncode_repo = "repos/project.git"\n')
    monkeypatch.chdir(tmp_path)
    t = load_config(path).targets["project"]
    assert Path(t.code_repo) == (tmp_path / "conf" / "repos" / "project.git").resolve()
    for url, want in (("/srv/p.git", "/srv/p.git"), ("~/p.git", "/home/me/p.git"), ("a/b:c", f"{tmp_path}/a/b:c"),
                      ("git@github.com:o/r.git", None), ("host:p.git", None), ("https://h/r.git", None), ("file:///r", None)):
        got = from_dict({"targets": {"p": {"code_repo": url}}}, tmp_path).targets["p"].code_repo
        assert got == (want or url) and is_local_repo(url) == bool(want)
