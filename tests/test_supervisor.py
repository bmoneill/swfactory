from pathlib import Path

from factory.core.config import load_config
from factory.deploy import supervisor


def test_server_gets_absolute_config_path(tmp_path, monkeypatch):
    """The server runs inside releases/current, which has no factory.toml (it is gitignored)."""
    (tmp_path / "factory.toml").write_text('[targets.factory]\ncode_repo = "unused"\n')
    monkeypatch.chdir(tmp_path)
    started = []
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))

    sup = supervisor.Supervisor(load_config("factory.toml"), "factory.toml")
    sup._start()

    cmd, kw = started[0]
    assert kw["cwd"] == sup.current
    assert Path(cmd[cmd.index("--config") + 1]) == (tmp_path / "factory.toml").resolve()
