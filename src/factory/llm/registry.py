"""Maps "provider:model" specs to client constructors. Third-party providers register via the
`factory.llm_providers` entry-point group (each entry point is a callable `model -> LLMClient`)."""
from __future__ import annotations

from importlib.metadata import entry_points
from collections.abc import Callable

from .base import LLMClient

_PROVIDERS: dict[str, Callable[[str], LLMClient]] = {}


def register(name: str, ctor: Callable[[str], LLMClient]) -> None:
    _PROVIDERS[name] = ctor


def _load_builtin() -> None:
    from .providers import anthropic, fake, openai  # noqa: F401  (they self-register)


def get_client(spec: str) -> LLMClient:
    provider, sep, model = spec.partition(":")
    if not sep:
        raise ValueError(f"model spec must look like 'provider:model', got {spec!r}")
    _load_builtin()
    if provider not in _PROVIDERS:
        for ep in entry_points(group="factory.llm_providers"):
            if ep.name == provider:
                _PROVIDERS[provider] = ep.load()
    if provider not in _PROVIDERS:
        raise ValueError(f"unknown LLM provider {provider!r}")
    return _PROVIDERS[provider](model)
