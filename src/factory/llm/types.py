"""Provider-neutral LLM types."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Literal, Union


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ImageBlock:
    """An image the model should look at. `data` is base64; it is never written to run records (see to_dict)."""
    media_type: str   # image/png | image/jpeg | image/gif | image/webp
    data: str


@dataclass
class ToolResult:
    tool_call_id: str
    content: str
    is_error: bool = False
    images: list[ImageBlock] = field(default_factory=list)


@dataclass
class ProviderBlock:
    """Part of a reply that only the provider that wrote it understands, e.g. the model's signed reasoning. It goes
    back to that provider unchanged and in the same place on every later request; other adapters skip it."""
    provider: str
    data: dict


Block = Union[TextBlock, ToolCall, ToolResult, ProviderBlock]


@dataclass
class Message:
    role: Literal["user", "assistant", "tool"]
    content: list[Block]

    @classmethod
    def user(cls, text: str) -> Message:
        return cls("user", [TextBlock(text)])

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.content if isinstance(b, ToolCall)]

    def to_dict(self) -> dict:
        """JSON-safe form for run records. Image bytes and provider blocks (mostly ciphertext) are replaced by their
        size: a transcript is for reading."""
        blocks = []
        for b in self.content:
            d = dict(vars(b))
            d["type"] = type(b).__name__
            if isinstance(b, ToolResult):
                d["images"] = [{"media_type": i.media_type, "bytes": len(i.data) * 3 // 4} for i in b.images]
            elif isinstance(b, ProviderBlock):
                d["data"] = {"type": b.data.get("type"), "bytes": len(json.dumps(b.data))}
            blocks.append(d)
        return {"role": self.role, "content": blocks}


@dataclass
class ToolSpec:
    name: str
    description: str
    json_schema: dict


@dataclass
class Usage:
    input_tokens: int = 0          # uncached input
    output_tokens: int = 0
    cost_usd: float = 0.0
    cache_write_tokens: int = 0    # input written to the prompt cache
    cache_read_tokens: int = 0     # input served from the prompt cache
    estimated: bool = False        # an upper-bound estimate (request may have been billed; real usage unknown)

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens

    def __add__(self, o: Usage) -> Usage:
        return Usage(self.input_tokens + o.input_tokens, self.output_tokens + o.output_tokens,
                     self.cost_usd + o.cost_usd, self.cache_write_tokens + o.cache_write_tokens,
                     self.cache_read_tokens + o.cache_read_tokens, self.estimated or o.estimated)


@dataclass
class LLMResponse:
    message: Message
    # end_turn | tool_use | max_tokens | refusal | context_window, or the provider's own word for anything else.
    # Tool calls are only complete, and safe to run, with end_turn or tool_use.
    stop_reason: str
    usage: Usage = field(default_factory=Usage)
    detail: str = ""  # the provider's explanation of a refusal, if it gave one
