from factory.agents.context import ContextBuilder, Layer, assemble, code_map
from factory.core.config import TargetConfig
from factory.core.models import Issue, Status


def test_truncation_order_and_determinism():
    layers = [Layer("Task", "T" * 100), Layer("Knowledge", "K" * 100, "system"), Layer("Map", "M" * 100)]
    a = assemble(layers, 150)
    b = assemble(layers, 150)
    assert a.user_message == b.user_message and a.report == b.report
    rep = {l["layer"]: l for l in a.report["layers"]}
    assert not rep["Task"]["truncated"] and rep["Knowledge"]["truncated"]
    assert rep["Map"]["chars"] == 0 and "T" * 100 in a.user_message


def test_builder_layers(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Proj\nrules")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "arch.md").write_text("# Architecture\n")
    (tmp_path / "m.py").write_text("class A:\n    def f(self): pass\n\ndef g(): pass\n")
    t = TargetConfig(name="p", test_cmd="pytest", protected_paths=["x/"])
    issue = Issue("0001", "p", "Fix m.py", "body", Status.ACCEPTED, "human:ben")
    ctx = ContextBuilder(t, tmp_path).build(issue, extra_task="prior failure")
    assert "rules" in ctx.system_sections["Project knowledge"] and "docs/arch.md" in ctx.system_sections["Project knowledge"]
    assert "class A(f)" in ctx.user_message and "prior failure" in ctx.user_message
    assert "test command: pytest" in ctx.system_sections["Run parameters"]
    assert [l["layer"] for l in ctx.report["layers"]] == ["Task", "Project knowledge", "Code map", "History", "Run parameters"]
