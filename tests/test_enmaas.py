"""Review through EnMaaS: URL, key, request shape, retries and CLI selection (mocked)."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from gatehouse import enmaas, vertex
from gatehouse.cli import main
from gatehouse.llm import MAX_RETRIES

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def on_enmaas(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select EnMaaS, with a key in the environment so no key file is read."""
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "enmaas")
    monkeypatch.setenv("ENMAAS_API_KEY", "enmaas-key")


def _reply(text: str = "[]", status: int = 200, **extra: Any) -> httpx.Response:
    body = {
        "model": "gpt-6-luna",
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        **extra,
    }
    return httpx.Response(status, json=body, request=httpx.Request("POST", "https://x"))


def _status(code: int) -> httpx.Response:
    return httpx.Response(code, request=httpx.Request("POST", "https://x"))


def test_default_url_is_the_enmaas_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENMAAS_BASE_URL", raising=False)
    assert enmaas.api_url() == "https://api.enmaas.devshift.net/v1/chat/completions"


def test_base_url_override_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENMAAS_BASE_URL", "https://gw.example/v2")
    assert enmaas.api_url() == "https://gw.example/v2/chat/completions"


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://gw.example/v1",
        "https:///v1",
        "http://api.enmaas.devshift.net/v1",  # plaintext to a public host leaks the key
        "https://gw.example/v1/chat/completions",  # path is appended for you
    ],
)
def test_base_url_that_is_not_usable_is_refused(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("ENMAAS_BASE_URL", raw)
    with pytest.raises(ValueError, match="ENMAAS_BASE_URL"):
        enmaas.api_url()


def test_key_file_wins_and_a_loose_one_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = tmp_path / "api-key"
    key.write_text("from-file\n")
    key.chmod(0o644)
    monkeypatch.setenv("ENMAAS_API_KEY_FILE", str(key))
    monkeypatch.setenv("ENMAAS_API_KEY", "from-env")
    assert enmaas.api_key() == "from-file"
    assert "readable by group or others" in capsys.readouterr().err


def test_default_key_file_is_read_when_it_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key = tmp_path / "api-key"
    key.write_text("default-file\n")
    key.chmod(0o600)
    monkeypatch.setattr(enmaas, "DEFAULT_KEY_FILE", key)
    monkeypatch.delenv("ENMAAS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("ENMAAS_API_KEY", raising=False)
    assert enmaas.api_key() == "default-file"


def test_env_key_is_the_fallback_without_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(enmaas, "DEFAULT_KEY_FILE", tmp_path / "missing")
    monkeypatch.delenv("ENMAAS_API_KEY_FILE", raising=False)
    monkeypatch.setenv("ENMAAS_API_KEY", "from-env")
    assert enmaas.api_key() == "from-env"


def test_no_key_anywhere_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(enmaas, "DEFAULT_KEY_FILE", tmp_path / "missing")
    monkeypatch.delenv("ENMAAS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("ENMAAS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="no EnMaaS key"):
        enmaas.api_key()


def test_a_named_key_file_that_cannot_be_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ENMAAS_API_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="cannot read ENMAAS_API_KEY_FILE"):
        enmaas.api_key()


def test_enmaas_is_a_known_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "enmaas")
    vertex.check_provider()  # does not raise
    assert enmaas.enabled()
    assert not vertex.enabled()


@pytest.mark.asyncio
async def test_request_sends_only_model_and_messages_with_a_bearer(on_enmaas: None) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_reply('```json\n[{"a": 1}]\n```'))

    reply = await enmaas.call_model(client, "sys", "diff", "gpt-6-luna", "k")

    args, kwargs = client.post.call_args
    assert args[0] == "https://api.enmaas.devshift.net/v1/chat/completions"
    assert kwargs["headers"] == {"Authorization": "Bearer k"}
    body = kwargs["json"]
    assert body["model"] == "gpt-6-luna"
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "diff"},
    ]
    # EnMaaS refuses the provider block, and gpt-6-luna refuses a temperature.
    assert "provider" not in body
    assert "temperature" not in body
    assert "models" not in body
    assert reply.text == '[{"a": 1}]'
    assert reply.model == "gpt-6-luna"
    assert not reply.fallback
    assert reply.tokens() == (1000, 200, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, 500, 502, 504, 529])
async def test_a_retryable_status_is_retried_with_backoff(on_enmaas: None, status: int) -> None:
    """503 and 429 (what the gateway returns under load), and the rest, back off and retry."""
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[_status(status), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock) as slept:
        reply = await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert reply.text == "[]"
    assert client.post.call_count == 2
    slept.assert_awaited()  # it waited before the retry


@pytest.mark.asyncio
async def test_a_reply_with_no_review_is_retried(on_enmaas: None) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    empty = _reply(status=200, choices=[])
    client.post = AsyncMock(side_effect=[empty, _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert reply.text == "[]"


@pytest.mark.asyncio
async def test_a_client_error_raises_at_once(on_enmaas: None) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_status(400))
    with pytest.raises(httpx.HTTPStatusError):
        await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert client.post.call_count == 1


def _forbidden(body: Any) -> httpx.Response:
    return httpx.Response(403, json=body, request=httpx.Request("POST", "https://x"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"block_reason": "busy"},
        {"reason": "BUSY"},
        {"error": {"reason": "busy"}},
        {"detail": {"block_reason": "busy"}},
    ],
)
async def test_a_busy_403_is_retried(on_enmaas: None, body: Any) -> None:
    """The gateway judge 403s with reason "busy" when saturated -- a rate limit, so retry it."""
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[_forbidden(body), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock) as slept:
        reply = await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert reply.text == "[]"
    assert client.post.call_count == 2
    slept.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{"reason": "flagged"}, {"block_reason": "credential_in_request"}, {}, "forbidden"],
)
async def test_a_non_busy_403_raises_at_once(on_enmaas: None, body: Any) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_forbidden(body))
    with pytest.raises(httpx.HTTPStatusError):
        await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert client.post.call_count == 1


@pytest.mark.asyncio
async def test_rate_limits_raise_after_max_retries(on_enmaas: None) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_status(429))
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(httpx.HTTPStatusError):
        await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert client.post.call_count == MAX_RETRIES


@pytest.mark.asyncio
async def test_a_dropped_connection_is_retried(on_enmaas: None) -> None:
    del on_enmaas
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert reply.text == "[]"
    assert client.post.call_count == 2


@pytest.mark.asyncio
async def test_agents_call_enmaas_when_it_is_selected(on_enmaas: None) -> None:
    """run_agent sends to EnMaaS, and never to OpenRouter or Vertex, once it is selected."""
    from gatehouse.agents import BUG_HUNTER
    from gatehouse.llm import Completion
    from gatehouse.review import run_agent

    del on_enmaas
    with (
        patch(
            "gatehouse.enmaas.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]", "gpt-6-luna"),
        ) as on_enmaas_call,
        patch("gatehouse.review.call_model", new_callable=AsyncMock) as openrouter,
        patch("gatehouse.vertex.call_model", new_callable=AsyncMock) as on_vertex,
    ):
        run = await run_agent(
            AsyncMock(spec=httpx.AsyncClient),
            BUG_HUNTER,
            user_prompt="diff",
            model="gpt-6-luna",
            api_key="k",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
        )
    assert run.findings == []
    on_enmaas_call.assert_awaited_once()
    openrouter.assert_not_called()
    on_vertex.assert_not_called()


def test_cli_on_enmaas_reads_the_key_and_defaults_the_model(
    monkeypatch: pytest.MonkeyPatch, on_enmaas: None
) -> None:
    del on_enmaas
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 0
    assert review.call_args.kwargs["model"] == enmaas.DEFAULT_MODEL == "gpt-6-luna"
    assert review.call_args.kwargs["api_key"] == "enmaas-key"


def test_cli_enmaas_without_a_key_exits_2_before_reviewing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "enmaas")
    monkeypatch.setattr(enmaas, "DEFAULT_KEY_FILE", tmp_path / "missing")
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()


def test_cli_enmaas_bad_base_url_exits_2(monkeypatch: pytest.MonkeyPatch, on_enmaas: None) -> None:
    del on_enmaas
    monkeypatch.setenv("ENMAAS_BASE_URL", "ftp://nope")
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()


@pytest.mark.asyncio
async def test_a_refusal_raises_at_once(on_enmaas: None) -> None:
    """A declined message is a refusal even when it reports a normal stop."""
    del on_enmaas
    refused = {"message": {"content": None, "refusal": "No."}, "finish_reason": "stop"}
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_reply(choices=[refused]))
    with pytest.raises(httpx.HTTPStatusError, match="stop_reason=refusal"):
        await enmaas.call_model(client, "s", "u", "gpt-6-luna", "k")
    assert client.post.call_count == 1


@pytest.mark.asyncio
async def test_a_refusal_without_a_fallback_asks_the_same_model_again(on_enmaas: None) -> None:
    """EnMaaS has no default fallback, so its one more ask goes to the same model."""
    from gatehouse.agents import BUG_HUNTER
    from gatehouse.review import RetryBudget, run_agent

    del on_enmaas
    refused = {"message": {"content": None}, "finish_reason": "content_filter"}
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[_reply(choices=[refused]), _reply()])
    run = await run_agent(
        client,
        BUG_HUNTER,
        user_prompt="diff",
        model="gpt-6-luna",
        api_key="k",
        verbose=False,
        semaphore=asyncio.Semaphore(1),
        retry_budget=RetryBudget(1),
    )
    assert run.findings == []
    assert client.post.call_count == 2
