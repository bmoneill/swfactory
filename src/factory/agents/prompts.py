"""Role prompt loader/renderer. Prompts are markdown files in the factory repo, versioned like code."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

PROMPT_DIR = Path(__file__).parent / "prompts"
VAR_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class PromptError(Exception):
    pass


@dataclass
class Prompt:
    role: str
    version: int
    tools: list[str]
    model_hint: str | None
    body: str
    path: str


@dataclass
class RenderedPrompt:
    system: str
    tools: list[str]
    version: int
    path: str
    model_hint: str | None


def load_prompt(role: str, directory: Path = PROMPT_DIR) -> Prompt:
    p = directory / f"{role}.md"
    if not p.exists():
        raise PromptError(f"no prompt file for role {role!r}")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", p.read_text(), re.S)
    if not m:
        raise PromptError(f"{p.name}: missing front matter")
    fm = yaml.safe_load(m.group(1)) or {}
    if fm.get("role") != role:
        raise PromptError(f"{p.name}: front matter role {fm.get('role')!r} != {role!r}")
    if "version" not in fm:
        raise PromptError(f"{p.name}: front matter needs a version")
    tools = fm.get("tools", [])
    if role != "common" and not tools:
        raise PromptError(f"{p.name}: front matter needs a tools allowlist")
    return Prompt(role, int(fm["version"]), list(tools), fm.get("model_hint"), m.group(2).strip(),
                  f"src/factory/agents/prompts/{role}.md")


def substitute(text: str, variables: dict) -> str:
    missing = {v for v in VAR_RE.findall(text) if v not in variables}
    if missing:
        raise PromptError(f"missing prompt variables: {sorted(missing)}")
    return VAR_RE.sub(lambda m: str(variables[m.group(1)]), text)


def render(role: str, variables: dict, sections: dict[str, str] | None = None,
           directory: Path = PROMPT_DIR) -> RenderedPrompt:
    common, prompt = load_prompt("common", directory), load_prompt(role, directory)
    parts = [substitute(common.body, variables), substitute(prompt.body, variables)]
    for title, text in (sections or {}).items():
        if text.strip():
            parts.append(f"## {title}\n\n{text.strip()}")
    return RenderedPrompt("\n\n".join(parts), prompt.tools, prompt.version, prompt.path, prompt.model_hint)


def all_roles(directory: Path = PROMPT_DIR) -> list[str]:
    return sorted(p.stem for p in directory.glob("*.md") if p.stem != "common")
