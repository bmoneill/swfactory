"""Token prices for budgeting. Provider-neutral: providers own their tables, this module owns the arithmetic.

Prices are USD per million tokens. A model with no entry is priced at the table's `fallback`, which is chosen
to be at least as expensive as anything in the table, and a warning is logged once: an unknown model must
never be cheaper on paper than in reality. Operators can override any model with `[prices]` in factory.toml.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .types import Usage

log = logging.getLogger("factory.llm.pricing")
_warned: set[str] = set()


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float | None = None     # default: 0.1 x input
    cache_write: float | None = None    # default: 1.25 x input (5-minute cache TTL)
    long_threshold: int = 0             # prompt size above which the long-context rates apply (0: never)
    long_input: float | None = None
    long_output: float | None = None

    @classmethod
    def from_list(cls, v: list[float]) -> Price:
        return cls(*v) if len(v) == 4 else cls(v[0], v[1])

    def cost(self, u: Usage) -> float:
        pin, pout = self.input, self.output
        if self.long_threshold and u.prompt_tokens > self.long_threshold:
            pin, pout = self.long_input or pin, self.long_output or pout
        cr = self.cache_read if self.cache_read is not None else 0.1 * pin
        cw = self.cache_write if self.cache_write is not None else 1.25 * pin
        return (u.input_tokens * pin + u.output_tokens * pout + u.cache_read_tokens * cr
                + u.cache_write_tokens * cw) / 1e6


_SNAPSHOT = re.compile(r"(-\d{8}|-\d{4}-\d{2}-\d{2}|@.+)\Z")   # model-20250929, model-2024-08-06, model@20251101


def lookup(table: dict[str, Price], model: str, fallback: Price, provider: str) -> Price:
    """Exact id, else the id without its snapshot date, else `fallback`. Any other suffix names a different model
    ("-mini", "-pro", a newer minor version), whose price can't be guessed from the shorter id."""
    for key in (model, _SNAPSHOT.sub("", model)):
        if key in table:
            return table[key]
    return unpriced(f"{provider}:{model}", fallback)


def unpriced(spec: str, fallback: Price) -> Price:
    """Log once that `spec` has no price, and return the fallback to budget it at."""
    if spec not in _warned:
        _warned.add(spec)
        log.warning("no price for %s; budgeting at the conservative fallback $%s/$%s per 1M tokens "
                    "(set [prices] in factory.toml)", spec, fallback.input, fallback.output)
    return fallback


def priced(u: Usage, price: Price) -> Usage:
    return Usage(u.input_tokens, u.output_tokens, price.cost(u), u.cache_write_tokens, u.cache_read_tokens,
                 u.estimated)


IMAGE_TOKENS = 2000   # upper bound for one image (providers bill roughly width x height / 750, capped near 1600)


def estimate_body_tokens(body) -> int:
    """`estimate_prompt_tokens` for a request body that may carry base64 images. Image data is billed by
    dimensions, not by the length of its encoding, so each image counts as IMAGE_TOKENS instead of as text."""
    n = [0]

    def strip(o):
        if isinstance(o, dict):
            src = o.get("source")
            if o.get("type") == "image" and isinstance(src, dict) and src.get("type") == "base64":
                n[0] += 1
                return {"type": "image"}
            url = o.get("image_url")
            if isinstance(url, dict) and str(url.get("url", "")).startswith("data:"):
                n[0] += 1
                return {"type": "image_url"}
            return {k: strip(v) for k, v in o.items()}
        if isinstance(o, list):
            return [strip(v) for v in o]
        return o

    import json
    return estimate_prompt_tokens(json.dumps(strip(body))) + n[0] * IMAGE_TOKENS


def estimate_prompt_tokens(body_json: str) -> int:
    """Upper-ish bound on prompt tokens from the serialized request (about 3 characters per token;
    real tokenizers average closer to 4 on prose and code, so this errs high)."""
    return len(body_json) // 3 + 1
