"""Claude on Google Vertex AI, in Anthropic's Messages format, using httpx (no SDK).

Selected with GATEHOUSE_PROVIDER=vertex. The project is ANTHROPIC_VERTEX_PROJECT_ID
and the region CLOUD_ML_REGION (default `global`), the names Claude Code itself
reads, so a seat that runs Claude Code on Vertex needs nothing new. Credentials
are Google's Application Default Credentials -- GOOGLE_APPLICATION_CREDENTIALS,
or gcloud's own -- exchanged for an access token that lives about an hour and
is refreshed before it expires. No key is sent anywhere but Google's token
endpoint, and nothing is written to disk.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import google.auth
import google.auth.exceptions
import google.auth.transport
import httpx

from gatehouse.llm import (
    MAX_RETRIES,
    MAX_TOTAL_BACKOFF,
    REFUSALS,
    REQUEST_TIMEOUT,
    Completion,
    _backoff,
    no_review,
    review_text,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

PROVIDER_ENV = "GATEHOUSE_PROVIDER"
PROJECT_ENV = "ANTHROPIC_VERTEX_PROJECT_ID"
REGION_ENV = "CLOUD_ML_REGION"
DEFAULT_REGION = "global"
# Sonnet, not Haiku: the pre-push review exists to find what CI's review would,
# before a push pays for a CI round, so a reviewer that misses more costs more
# than it saves. Sonnet 5 rather than 5.5 because it is the Sonnet the seats'
# Vertex project serves: 5.5 answers 404 there. --model picks another.
DEFAULT_MODEL = "claude-sonnet-5"
# Asked when DEFAULT_MODEL answers with something that is no review. A different
# tier on purpose, so it does not share the quirk, and one the seats' project
# serves. GATEHOUSE_FALLBACK_MODEL picks another.
FALLBACK_MODEL = "claude-opus-4-8"
ANTHROPIC_VERSION = "vertex-2023-10-16"
# Thinking counts against it: 16,000 ran out before the findings on a prompt of
# about 65k tokens. The current models allow 128,000 and only what is written is
# billed. A reply that still hits it fails to parse and goes to the fallback
# model, as any malformed reply does.
MAX_TOKENS = 64_000
# Thinking is on by default on the current models and cannot be turned off;
# medium keeps a review's cost near the OpenRouter one without starving it.
EFFORT = "medium"
SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
TOKEN_TIMEOUT = 30.0
# Anthropic's own overload status, which Vertex passes through, on top of the
# statuses OpenRouter retries.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 529})
# List price per PRICE_UNIT tokens (input, output), for the usage report only.
# A model not listed reports a cost of 0.
PRICE_UNIT = 1_000_000
# Cached input is billed as a multiple of the input price: writing the
# five-minute cache costs more, reading it far less.
CACHE_WRITE_RATE = 1.25
CACHE_READ_RATE = 0.1
PRICES: dict[str, tuple[float, float]] = {
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-opus-4-8": (5.00, 25.00),
}
# They go into the URL's host and path, so nothing else is let through.
_REGION = re.compile(r"[a-z][a-z0-9-]*")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9.:-]*")
_MODEL = re.compile(r"[a-z0-9][a-z0-9.@-]*")


def enabled() -> bool:
    """True when GATEHOUSE_PROVIDER selects Vertex; read at call time like llm_url."""
    return os.environ.get(PROVIDER_ENV, "").strip().lower() == "vertex"


def check_provider() -> None:
    """Raise ValueError, naming the variable, for a provider gatehouse does not know.

    The one gate over every provider's name (enmaas lives in its own module).
    """
    value = os.environ.get(PROVIDER_ENV, "").strip().lower()
    if value not in ("", "openrouter", "vertex", "enmaas"):
        raise ValueError(f"{PROVIDER_ENV} must be openrouter, vertex or enmaas, got {value!r}")


@dataclass(frozen=True)
class Target:
    """Where a Vertex request goes: the project and the region."""

    project: str
    region: str

    def url(self, model: str) -> str:
        """The streamRawPredict URL for model; `global` has no region in its host."""
        if not _MODEL.fullmatch(model):
            raise ValueError(f"not a Vertex model id: {model!r}")
        host = (
            "aiplatform.googleapis.com"
            if self.region == "global"
            else f"{self.region}-aiplatform.googleapis.com"
        )
        return (
            f"https://{host}/v1/projects/{self.project}/locations/{self.region}"
            f"/publishers/anthropic/models/{model}:streamRawPredict"
        )


def target() -> Target:
    """The project and region from the environment.

    Raises ValueError, naming the variable, when the project is missing or
    either value could not be a Google Cloud project or region.
    """
    project = os.environ.get(PROJECT_ENV, "").strip()
    region = os.environ.get(REGION_ENV, "").strip() or DEFAULT_REGION
    if not project:
        raise ValueError(f"{PROJECT_ENV} must name the Google Cloud project for Vertex")
    if not _PROJECT.fullmatch(project):
        raise ValueError(f"{PROJECT_ENV} is not a Google Cloud project id, got {project!r}")
    if not _REGION.fullmatch(region):
        raise ValueError(f"{REGION_ENV} is not a Google Cloud region, got {region!r}")
    return Target(project, region)


class _Response(google.auth.transport.Response):
    """An httpx response as google-auth reads one."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def status(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> Mapping[str, str]:
        return self._response.headers

    @property
    def data(self) -> bytes:
        return self._response.content


class _Request(google.auth.transport.Request):
    """google-auth's token refresh over httpx, so it honours the same proxy settings.

    Its own transports need `requests` or `urllib3`; this saves a dependency.
    An httpx error is left as it is: Token.fresh handles both kinds.
    """

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> _Response:
        del kwargs
        response = httpx.request(
            method, url, content=body, headers=headers, timeout=timeout or TOKEN_TIMEOUT
        )
        return _Response(response)


class Token:
    """A Vertex access token from Application Default Credentials, refreshed as it expires.

    Refreshing is a blocking call, so it runs in a thread, one at a time:
    every agent that finds the token stale waits for the one refresh.
    """

    def __init__(self) -> None:
        self._credentials: Any = None
        self._lock = threading.Lock()

    def fresh(self) -> str:
        """A token valid for at least a few more minutes, refreshed here if not.

        Blocks while it refreshes. Raises ValueError, naming only the kind of
        failure, when there are no credentials or Google refuses them.
        """
        with self._lock:
            try:
                if self._credentials is None:
                    self._credentials, _ = google.auth.default(scopes=list(SCOPES))
                if not self._credentials.valid:
                    self._credentials.refresh(_Request())
            except (google.auth.exceptions.GoogleAuthError, httpx.HTTPError) as exc:
                raise ValueError(f"no usable Google credentials for Vertex: {_why(exc)}") from None
            return str(self._credentials.token)

    async def get(self) -> str:
        """fresh(), in a thread; a failure raises httpx.TransportError, retried like a drop."""
        try:
            return await asyncio.to_thread(self.fresh)
        except ValueError as exc:
            raise httpx.TransportError(str(exc)) from None


def _why(exc: Exception) -> str:
    """The kind of auth failure, never its text: a refresh error can quote the token response."""
    return type(exc).__name__


_token = Token()


def token() -> Token:
    """The process's one token, shared by every agent."""
    return _token


def _reply_text(body: Any) -> str | None:
    """The reply's text blocks joined, fences stripped, or None if there are none.

    Thinking blocks carry no text unless asked to, and a refusal carries none.
    """
    error = not isinstance(body, dict) or body.get("type") == "error"
    content = None if error else body.get("content")
    blocks = content if isinstance(content, list) else []
    return review_text(
        "".join(
            block["text"]
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    )


def _usage(model: str, usage: Any) -> dict[str, Any]:
    """Anthropic's usage block in the OpenRouter shape Completion.tokens reads."""
    if not isinstance(usage, dict):
        return {}

    def count(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    fresh, written, read = (
        count("input_tokens"),
        count("cache_creation_input_tokens"),
        count("cache_read_input_tokens"),
    )
    completion = count("output_tokens")
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    billed_in = fresh + written * CACHE_WRITE_RATE + read * CACHE_READ_RATE
    return {
        "prompt_tokens": fresh + written + read,
        "completion_tokens": completion,
        "cost": (billed_in * price_in + completion * price_out) / PRICE_UNIT,
    }


def _object(value: Any) -> dict[str, Any]:
    """value if it is a JSON object, else {}."""
    return value if isinstance(value, dict) else {}


async def _events(response: httpx.Response) -> AsyncGenerator[dict[str, Any]]:
    """The JSON object on each `data:` line of a server-sent event stream.

    Splits the bytes itself: httpx's aiter_lines also breaks at U+2028 and
    other characters that JSON allows unescaped inside a string.
    """
    pending = b""
    async for chunk in response.aiter_bytes():
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            if line.startswith(b"data:"):
                try:
                    yield _object(json.loads(line.removeprefix(b"data:")))
                except ValueError:
                    raise httpx.RemoteProtocolError("Vertex sent a malformed event") from None


async def _read_message(response: httpx.Response) -> dict[str, Any]:
    """The streamed reply, put back together as the message rawPredict would return.

    Only its text blocks are kept. Raises httpx.RemoteProtocolError, retried
    like a dropped connection, for an error event or a stream that ends before
    message_stop: half a review must not pass for a whole one.
    """
    message: dict[str, Any] = {}
    usage: dict[str, Any] = {}
    text: list[Any] = []
    async with aclosing(_events(response)) as events:
        async for event in events:
            kind = event.get("type")
            delta = _object(event.get("delta"))
            if kind == "message_start":
                message = _object(event.get("message"))
                usage.update(_object(message.get("usage")))
            elif kind == "content_block_start":
                text.append(_object(event.get("content_block")))
            elif kind == "content_block_delta" and delta.get("type") == "text_delta":
                text.append({"type": "text", "text": delta.get("text")})
            elif kind == "message_delta":
                message = {**message, **delta}
                # Cumulative counts, so they replace the ones message_start gave.
                counts = _object(event.get("usage"))
                usage.update({key: count for key, count in counts.items() if count is not None})
            elif kind == "message_stop":
                return {**message, "content": text, "usage": usage}
            elif kind == "error":
                reason = _object(event.get("error")).get("type")
                raise httpx.RemoteProtocolError(f"Vertex ended the stream: {reason}")
    raise httpx.RemoteProtocolError("Vertex's stream ended before message_stop")


async def call_model(
    client: httpx.AsyncClient,
    system_prompt: str,
    user_prompt: str,
    model: str,
) -> Completion:
    """Call Claude on Vertex and return the reply, retrying as llm.call_model does.

    The reply is streamed, so REQUEST_TIMEOUT bounds the wait for each event
    and not the whole reply: a long review of a large diff takes minutes.
    Vertex keeps sending events while the model thinks.

    Retries on RETRYABLE_STATUSES, on a 200 that carried no text, on transport
    errors and on a failed token refresh, with jittered exponential backoff,
    sleeping at most MAX_TOTAL_BACKOFF in all. Any other error status, and a
    refusal, raise at once. Raises the last error once retries are exhausted.
    """
    url = target().url(model)
    payload: dict[str, Any] = {
        "anthropic_version": ANTHROPIC_VERSION,
        "max_tokens": MAX_TOKENS,
        "stream": True,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
        # The default on Sonnet 5, but Opus 4.8 needs it said, or it reasons
        # in the reply itself and the findings no longer parse.
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": EFFORT},
    }
    last_error: httpx.HTTPError | None = None
    delay = 0.0
    slept = 0.0
    for attempt in range(MAX_RETRIES):
        if attempt:
            delay = min(delay, MAX_TOTAL_BACKOFF - slept)
            await asyncio.sleep(delay)
            slept += delay
        try:
            bearer = await token().get()
            async with client.stream(
                "POST",
                url,
                headers={"Authorization": f"Bearer {bearer}"},
                json=payload,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status_code in RETRYABLE_STATUSES:
                    delay = _backoff(response, attempt)
                    last_error = httpx.HTTPStatusError(
                        f"{response.status_code}", request=response.request, response=response
                    )
                    continue
                response.raise_for_status()
                body = await _read_message(response)
        except httpx.TransportError as exc:
            last_error = exc
            delay = _backoff(None, attempt)
            continue
        text = _reply_text(body)
        stop = body.get("stop_reason")
        stop_reason = stop if isinstance(stop, str) else ""
        if stop_reason in REFUSALS:
            raise no_review(response, stop_reason, text)
        if text is None:
            delay = _backoff(response, attempt)
            last_error = no_review(response, stop_reason, text)
            continue
        served = body.get("model")
        return Completion(
            text=text,
            requested=model,
            model=served if isinstance(served, str) else "",
            usage=_usage(model, body.get("usage")),
            stop_reason=stop_reason,
        )

    if last_error is not None:
        raise last_error
    return Completion(text="[]", requested=model)
