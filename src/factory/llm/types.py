"""Provider-neutral LLM types."""
from __future__ import annotations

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
class ToolResult:
    tool_call_id: str
    content: str
    is_error: bool = False


Block = Union[TextBlock, ToolCall, ToolResult]


@dataclass
class Message:
    role: Literal["user", "assistant", "tool"]
    content: list[Block]

    @classmethod
    def user(cls, text: str) -> "Message":
        return cls("user", [TextBlock(text)])

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.content if isinstance(b, ToolCall)]

    def to_dict(self) -> dict:
        blocks = []
        for b in self.content:
            d = dict(vars(b))
            d["type"] = type(b).__name__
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

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(self.input_tokens + o.input_tokens, self.output_tokens + o.output_tokens,
                     self.cost_usd + o.cost_usd, self.cache_write_tokens + o.cache_write_tokens,
                     self.cache_read_tokens + o.cache_read_tokens, self.estimated or o.estimated)


@dataclass
class LLMResponse:
    message: Message
    stop_reason: str  # end_turn | tool_use | max_tokens
    usage: Usage = field(default_factory=Usage)
