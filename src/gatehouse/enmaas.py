"""Review through EnMaaS, Red Hat's AI gateway, in OpenAI's chat-completions format.

Selected with GATEHOUSE_PROVIDER=enmaas. One gateway, one key, serves Luna 6
(the default, gpt-6-luna) alongside Claude and the rest of its catalogue, so a
seat need not carry a Vertex project or an OpenRouter account to review. The
model is a runtime setting: --model, then GATEHOUSE_MODEL, then DEFAULT_MODEL,
so changing it needs no release.

EnMaaS speaks the OpenAI chat-completions API, so the reply is parsed exactly as
OpenRouter's is. It is stricter about the request, though: it refuses the
``provider`` routing block and gpt-6-luna refuses any temperature but its
default, so the payload carries only the model and the messages. The key is read
from a file (ENMAAS_API_KEY_FILE, or ~/.config/enmaas/api-key) so no secret
touches a command line or the environment, with ENMAAS_API_KEY as a fallback.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from gatehouse.llm import (
    MAX_RETRIES,
    MAX_TOTAL_BACKOFF,
    REFUSALS,
    REQUEST_TIMEOUT,
    Completion,
    _backoff,
    _finish_reason,
    _message_text,
    completions_url,
    no_review,
)
from gatehouse.vertex import PROVIDER_ENV

PROVIDER = "enmaas"
DEFAULT_BASE_URL = "https://api.enmaas.devshift.net/v1"
BASE_URL_ENV = "ENMAAS_BASE_URL"
# Luna 6. EnMaaS serves many models; --model or GATEHOUSE_MODEL picks another,
# and a model change needs no release because both are runtime settings.
DEFAULT_MODEL = "gpt-6-luna"
KEY_ENV = "ENMAAS_API_KEY"
KEY_FILE_ENV = "ENMAAS_API_KEY_FILE"
DEFAULT_KEY_FILE = Path.home() / ".config" / "enmaas" / "api-key"
# The statuses worth retrying: OpenRouter's, plus the 500/504 a gateway in front
# of several providers can return and Anthropic's own 529 overload, which EnMaaS
# passes through for its Claude models.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 529})
# The gateway's judge returns 403 with this reason when it is saturated, where a
# plain upstream would 429: a "busy" 403 is a rate limit in disguise and is
# retried with backoff. Every other 403 (a real refusal, a flagged request) is
# not retryable and raises at once.
BUSY_REASON = "busy"


def _is_busy(response: httpx.Response) -> bool:
    """True when a 403 is the gateway judge's "busy" signal, not a real refusal.

    Reads ``block_reason``/``reason`` from the JSON body, top level or under an
    ``error``/``detail`` object. A body that is not JSON, or says anything else,
    is a genuine 403.
    """
    try:
        body = response.json()
    except ValueError:
        return False
    candidates = [body]
    if isinstance(body, dict):
        candidates += [body.get("error"), body.get("detail")]
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        for key in ("block_reason", "reason"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip().lower() == BUSY_REASON:
                return True
    return False


def enabled() -> bool:
    """True when GATEHOUSE_PROVIDER selects EnMaaS; read at call time like api_url."""
    return os.environ.get(PROVIDER_ENV, "").strip().lower() == PROVIDER


def api_url() -> str:
    """The chat-completions URL, from ENMAAS_BASE_URL or the EnMaaS default.

    Read at call time so a value from the env file takes effect. Raises
    ValueError, naming the variable, when the base URL is not usable.
    """
    raw = os.environ.get(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL
    return completions_url(raw, BASE_URL_ENV)


def api_key() -> str:
    """The EnMaaS key: the key file, else ENMAAS_API_KEY.

    The file is the point of this provider -- the key lives on disk, never on a
    command line or in the environment -- so a readable key file (ENMAAS_API_KEY_FILE,
    or the default ~/.config/enmaas/api-key) wins. ENMAAS_API_KEY is the
    fallback for a setting (CI) that has no file. Warns, does not fail, when the
    key file is readable by group or others. Raises ValueError, saying what to
    set, when neither yields a key.
    """
    key_file = os.environ.get(KEY_FILE_ENV, "").strip()
    path = Path(key_file) if key_file else DEFAULT_KEY_FILE
    if key_file or path.exists():
        try:
            if path.stat().st_mode & 0o077:
                print(
                    f"Warning: {path} is readable by group or others; chmod 600 it",
                    file=sys.stderr,
                )
            key = path.read_text().strip()
        except OSError as exc:
            raise ValueError(
                f"cannot read {KEY_FILE_ENV} ({exc.strerror}): {exc.filename}"
            ) from None
        if key:
            return key
    direct = os.environ.get(KEY_ENV, "").strip()
    if direct:
        return direct
    raise ValueError(
        f"no EnMaaS key: put it in {path}, point {KEY_FILE_ENV} at it, or set {KEY_ENV}"
    )


async def call_model(
    client: httpx.AsyncClient,
    system_prompt: str,
    user_prompt: str,
    model: str,
    api_key: str,
) -> Completion:
    """Call EnMaaS chat completions and return the reply, retrying as llm.call_model does.

    The payload carries only the model and the messages: EnMaaS refuses the
    ``provider`` routing block OpenRouter takes, and gpt-6-luna refuses any
    temperature but its default. An error status that is not retryable, and a
    refusal, raise at once.

    Retries on RETRYABLE_STATUSES, on a 403 the gateway judge returns when it is
    busy (a rate limit in disguise -- see _is_busy), on a 200 that carried no
    review, and on transport errors, with jittered exponential backoff, sleeping
    at most MAX_TOTAL_BACKOFF in all. Raises the last error once retries are
    exhausted.
    """
    url = api_url()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    last_error: httpx.HTTPError | None = None
    delay = 0.0
    slept = 0.0
    for attempt in range(MAX_RETRIES):
        if attempt:
            delay = min(delay, MAX_TOTAL_BACKOFF - slept)
            await asyncio.sleep(delay)
            slept += delay
        try:
            response = await client.post(
                url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT
            )
        except httpx.TransportError as exc:
            last_error = exc
            delay = _backoff(None, attempt)
            continue
        if response.status_code in RETRYABLE_STATUSES or (
            response.status_code == 403 and _is_busy(response)
        ):
            delay = _backoff(response, attempt)
            last_error = httpx.HTTPStatusError(
                f"{response.status_code}", request=response.request, response=response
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
