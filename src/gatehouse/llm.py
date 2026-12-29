"""OpenRouter chat-completions client using httpx (no SDK)."""

from __future__ import annotations

import asyncio
import http
import ipaddress
import os
import random
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
COMPLETIONS_PATH = "/chat/completions"
OPENROUTER_API_URL = DEFAULT_BASE_URL + COMPLETIONS_PATH
BASE_URL_ENV = "GATEHOUSE_LLM_BASE_URL"
DEFAULT_MODEL = "openai/gpt-6-luna"
# Served when the requested model is rate-limited or down upstream. A
# different vendor on purpose: Luna's only zero-retention route is Azure.
# Offered on the last attempt only: OpenRouter moves to the next model on any
# error, so listing it every time hands a burst's 429s straight to the
# fallback before Gatehouse's own backoff can retry the requested model.
FALLBACK_MODELS: tuple[str, ...] = ("google/gemini-3.5-flash-lite",)
# Zero data retention, no training on prompts. The reviewed diff is often
# private code, so no provider that keeps it may serve the request.
PROVIDER_POLICY: dict[str, Any] = {"zdr": True, "data_collection": "deny"}
REQUEST_TIMEOUT = 120.0
MAX_RETRIES = 5
INITIAL_BACKOFF = 2.0
MAX_RETRY_AFTER = 90.0
# All the backoff one call may sleep, Retry-After included. The semaphore in
# review.py is held across the sleeps, so a long wait also starves other agents.
MAX_TOTAL_BACKOFF = 45.0
RETRYABLE_STATUSES = frozenset(
    {
        http.HTTPStatus.TOO_MANY_REQUESTS,
        http.HTTPStatus.BAD_GATEWAY,
        http.HTTPStatus.SERVICE_UNAVAILABLE,
    }
)
# Errors the fallback model cannot fix: the key, its credit, or its permissions.
NO_FALLBACK_STATUSES = frozenset(
    {
        http.HTTPStatus.UNAUTHORIZED,
        http.HTTPStatus.PAYMENT_REQUIRED,
        http.HTTPStatus.FORBIDDEN,
    }
)
# Stop reasons that mean the model declined: Anthropic's, and the OpenAI shape's.
REFUSALS = frozenset({"refusal", "content_filter"})
# How much of a reply that is no review goes to the log.
REPLY_HEAD_CHARS = 200
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")


@dataclass(frozen=True)
class Completion:
    """One model reply: its text, the model asked for, the model that served it, and usage.

    ``stop_reason`` is why the model stopped, as the provider reports it.
    ``fell_back`` is set when the review itself moved to the fallback model,
    which the names alone cannot show if one is a prefix of the other.
    """

    text: str
    requested: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str = ""
    fell_back: bool = False

    @property
    def fallback(self) -> bool:
        """True when a model other than the one requested served the reply.

        OpenRouter may report a dated variant of the requested slug, so a
        served model that starts with the requested one is not a fallback.
        """
        return self.fell_back or (bool(self.model) and not self.model.startswith(self.requested))

    def tokens(self) -> tuple[int, int, int, float]:
        """Return (prompt, completion, reasoning, cost); anything missing counts as 0."""
        usage = self.usage if isinstance(self.usage, dict) else {}
        details = usage.get("completion_tokens_details")
        reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
        return (
            int(_number(usage.get("prompt_tokens"))),
            int(_number(usage.get("completion_tokens"))),
            int(_number(reasoning)),
            _number(usage.get("cost")),
        )


#: Networks an operator runs themselves, and the only ones plaintext may carry
#: an API key to. Enumerated rather than taken from `ipaddress.is_private`,
#: which answers the different question of whether an address is globally
#: reachable and so also admits special-purpose ranges -- benchmarking
#: (198.18.0.0/15), documentation (192.0.2.0/24), reserved (240.0.0.0/4) --
#: that nobody's gateway is on. Gatehouse's own review of 0.24.0 caught that.
PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",  # loopback
        "10.0.0.0/8",  # RFC1918
        "172.16.0.0/12",  # RFC1918
        "192.168.0.0/16",  # RFC1918
        "169.254.0.0/16",  # link-local
        "::1/128",  # loopback
        "fc00::/7",  # unique-local
        "fe80::/10",  # link-local
    )
)


def _is_private(host: str) -> bool:
    """True for a host on a network the operator runs themselves.

    `localhost`, or an address in `PRIVATE_NETWORKS`. The question this answers
    is whether plaintext may carry an API key to `host`, so a NAME other than
    `localhost` is False: it resolves wherever DNS says, which is not a
    property this can check.
    """
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in PRIVATE_NETWORKS)


def completions_url(raw: str, env_name: str) -> str:
    """A non-empty base URL validated and turned into its chat-completions URL.

    Shared by every OpenAI-shaped provider (OpenRouter here, EnMaaS in
    ``enmaas``) so the http/key-leak guard lives in one place. Raises
    ValueError, naming ``env_name``, when ``raw`` is not an http(s) base URL
    with a host, carries an API key over plain http to a host this machine does
    not control, or already ends in /chat/completions.
    """
    try:
        parts = urlsplit(raw)
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if parts is None or parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"{env_name} must be an http(s) URL with a host, got {raw!r}")
    if parts.scheme == "http" and not _is_private(host):
        raise ValueError(
            f"{env_name} must use https unless the host is loopback or on a "
            f"private network; plain http would send the API key unencrypted "
            f"across a network this host does not control, got {raw!r}"
        )
    base = raw.rstrip("/")
    if base.endswith(COMPLETIONS_PATH):
        raise ValueError(
            f"{env_name} must be a base URL; {COMPLETIONS_PATH} is appended for you, got {raw!r}"
        )
    return base + COMPLETIONS_PATH


def llm_url() -> str:
    """The chat-completions URL, from GATEHOUSE_LLM_BASE_URL or the OpenRouter default.

    Read at call time so a value loaded from the env file takes effect.
    Raises ValueError, naming the variable, when the value is not an http(s)
    base URL with a host, or already ends in /chat/completions.
    """
    raw = os.environ.get(BASE_URL_ENV, "").strip()
    if not raw:
        return OPENROUTER_API_URL
    return completions_url(raw, BASE_URL_ENV)


def _number(value: Any) -> float:
    """A usage value as a float, or 0.0 when it is absent or not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header value (seconds). Returns None if unparseable."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER)


def _backoff(response: httpx.Response | None, attempt: int) -> float:
    """Seconds to wait before the next attempt, with jitter when unhinted."""
    if response is not None:
        hinted = _parse_retry_after(response.headers.get("Retry-After"))
        if hinted is not None:
            return hinted
    return INITIAL_BACKOFF * (2.0**attempt) * (0.5 + random.random())


def _models_for(model: str) -> list[str]:
    """The requested model first, then any fallback that isn't it."""
    return [model, *(m for m in FALLBACK_MODELS if m != model)]


def review_text(content: Any) -> str | None:
    """A reply's text with any Markdown code fence removed, or None if it has none."""
    if not isinstance(content, str) or not content.strip():
        return None
    return _FENCE.sub("", content.strip())


def reply_head(text: str | None) -> str:
    """The start of a reply for the log, quoted so it stays on one line."""
    return repr((text or "")[:REPLY_HEAD_CHARS])


def no_review(
    response: httpx.Response, stop_reason: str, text: str | None
) -> httpx.HTTPStatusError:
    """The error for a 200 that carried no review, saying what came back instead."""
    return httpx.HTTPStatusError(
        f"no review in 200 response: stop_reason={stop_reason or 'unknown'} "
        f"reply={reply_head(text)}",
        request=response.request,
        response=response,
    )


def _first_choice(body: Any) -> dict[str, Any]:
    """The body's first choice, or {} when the body is of the wrong shape."""
    choices = body.get("choices") if isinstance(body, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return {}
    return choices[0]


def _finish_reason(body: Any) -> str:
    """Why the first choice stopped, or "" if the body does not say.

    A message with a ``refusal`` is a refusal whatever its finish_reason:
    OpenAI's shape reports one as a normal stop.
    """
    choice = _first_choice(body)
    message = choice.get("message")
    if isinstance(message, dict) and message.get("refusal"):
        return "refusal"
    reason = choice.get("finish_reason")
    return reason if isinstance(reason, str) else ""


def _message_text(body: Any) -> str | None:
    """Return the first choice's content, fences stripped, or None if there is none.

    OpenRouter can answer 200 with an ``error`` object when the upstream
    provider fails mid-request, so the status code alone is not enough. A body
    of the wrong shape, or an empty reply, is no more a review than an error.
    """
    if not isinstance(body, dict) or "error" in body:
        return None
    message = _first_choice(body).get("message")
    return review_text(message.get("content") if isinstance(message, dict) else None)


async def call_model(
    client: httpx.AsyncClient,
    system_prompt: str,
    user_prompt: str,
    model: str,
    api_key: str,
) -> Completion:
    """Call OpenRouter chat completions and return the reply.

    The reply carries the serving model and the usage block from the response
    body, so a fallback to FALLBACK_MODELS is visible to the caller. The
    fallback is offered on the last attempt, or at once after an error that
    retrying the requested model will not fix (a 400 for a diff too long for
    it, a 404 when no zero-retention endpoint serves it, a 5xx outside
    RETRYABLE_STATUSES). NO_FALLBACK_STATUSES raise at once.

    Retries on 429/502/503, on 200 responses carrying an upstream error, and
    on transport errors (timeouts, dropped connections), with exponential
    backoff and random jitter so concurrent agents do not retry in lockstep
    (thundering herd), sleeping at most MAX_TOTAL_BACKOFF in all. Raises the
    last error once retries are exhausted. A refusal raises at once: the same
    model would only decline again.
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "provider": PROVIDER_POLICY,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-Title": "gatehouse",
    }

    url = llm_url()
    last_error: httpx.HTTPError | None = None
    delay = 0.0
    slept = 0.0
    fallback = False
    for attempt in range(MAX_RETRIES):
        # Back off between attempts only; the last failure raises at once.
        if attempt:
            delay = min(delay, MAX_TOTAL_BACKOFF - slept)
            await asyncio.sleep(delay)
            slept += delay
        fallback = fallback or attempt == MAX_RETRIES - 1
        payload["models"] = _models_for(model) if fallback else [model]
        try:
            response = await client.post(
                url,
                headers=headers,
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.TransportError as exc:
            # A large diff can outlast the read timeout; a retry usually lands.
            last_error = exc
            delay = _backoff(None, attempt)
            continue
        if response.status_code in RETRYABLE_STATUSES:
            delay = _backoff(response, attempt)
            last_error = httpx.HTTPStatusError(
                f"{response.status_code}",
                request=response.request,
                response=response,
            )
            continue
        if (
            response.is_error
            and response.status_code not in NO_FALLBACK_STATUSES
            and payload["models"] != _models_for(model)
        ):
            # Retrying the requested model won't help; offer the fallback now.
            fallback = True
            delay = 0.0
            last_error = httpx.HTTPStatusError(
                f"{response.status_code}",
                request=response.request,
                response=response,
            )
            continue
        response.raise_for_status()
        body = response.json()
        text = _message_text(body)
        stop_reason = _finish_reason(body)
        if stop_reason in REFUSALS:
            raise no_review(response, stop_reason, text)
        if text is None:
            delay = _backoff(response, attempt)
            last_error = no_review(response, stop_reason, text)
            continue
        served = body.get("model")
        usage = body.get("usage")
        return Completion(
            text=text,
            requested=model,
            model=served if isinstance(served, str) else "",
            usage=usage if isinstance(usage, dict) else {},
            stop_reason=stop_reason,
        )

    if last_error is not None:
        raise last_error
    return Completion(text="[]", requested=model)
