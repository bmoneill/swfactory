"""Shared HTTP handling for the provider adapters: error classification and billing-safe failure reporting.

A failure is attributed usage when the provider may have processed (and billed) the request without us
seeing the usage numbers: the response was lost after the request was fully sent, or it arrived but could
not be read. Those failures carry an upper-bound estimate so the budget is never under-counted."""
from __future__ import annotations

from collections.abc import Callable

import httpx

from ..base import LLMError, TransientLLMError
from ..types import Usage

# Replies are not streamed, so a read lasts as long as the model takes to write one: minutes for a long reply.
TIMEOUT = httpx.Timeout(600, connect=30)

# The request was fully sent and the server may have run it; only the response was lost.
_MAYBE_BILLED = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError)


def post_json(http: httpx.Client, url: str, body: dict, headers: dict, estimate: Callable[[], Usage]) -> dict:
    try:
        r = http.post(url, json=body, headers=headers)
    except _MAYBE_BILLED as e:
        raise TransientLLMError(f"response lost, request may have been billed: {e!r}", usage=estimate()) from e
    except httpx.TransportError as e:  # connect/pool/write failures: the request never reached the model
        raise TransientLLMError(f"request not delivered: {e!r}") from e
    if r.status_code == 429 or r.status_code >= 500:
        raise TransientLLMError(f"{r.status_code}: {r.text[:200]}")
    if r.status_code >= 400:
        raise LLMError(f"{r.status_code}: {r.text[:500]}")
    try:
        d = r.json()
        if not isinstance(d, dict):
            raise ValueError("response body is not a JSON object")
        return d
    except ValueError as e:
        raise LLMError(f"unreadable {r.status_code} response: {e}", usage=estimate()) from e


def malformed(what: str, e: Exception, usage: Usage) -> LLMError:
    return LLMError(f"malformed response ({what}): {type(e).__name__}: {e}", usage=usage)
