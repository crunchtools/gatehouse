"""Claude on Vertex AI: target, token, request shape, retries and CLI selection (mocked)."""

from __future__ import annotations

import asyncio
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import google.auth.exceptions
import httpx
import pytest

from gatehouse import vertex
from gatehouse.cli import main
from gatehouse.llm import MAX_RETRIES

# What the mocked credentials hand out; it must never reach a message.
STAND_IN = "ya29.stand-in"


@pytest.fixture(autouse=True)
def _fresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no credentials loaded."""
    monkeypatch.setattr(vertex, "_token", vertex.Token())


@pytest.fixture
def on_vertex(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Select Vertex, with credentials that hold a valid token."""
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "vertex")
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "my-project")
    credentials = MagicMock(valid=True, token=STAND_IN)
    monkeypatch.setattr("google.auth.default", MagicMock(return_value=(credentials, "my-project")))
    return credentials


def _reply(text: str = "[]", status: int = 200, **extra: Any) -> httpx.Response:
    body = {
        "type": "message",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
        "usage": {"input_tokens": 1000, "output_tokens": 200},
        **extra,
    }
    return httpx.Response(status, json=body, request=httpx.Request("POST", "https://x"))


def _status(code: int) -> httpx.Response:
    return httpx.Response(code, request=httpx.Request("POST", "https://x"))


def test_global_url_has_no_region_in_its_host() -> None:
    url = vertex.Target("p-1", "global").url("claude-sonnet-5-5")
    assert url == (
        "https://aiplatform.googleapis.com/v1/projects/p-1/locations/global"
        "/publishers/anthropic/models/claude-sonnet-5-5:rawPredict"
    )


def test_regional_url_names_the_region_in_its_host() -> None:
    url = vertex.Target("p-1", "us-east5").url("claude-haiku-5-5")
    assert url.startswith("https://us-east5-aiplatform.googleapis.com/")
    assert "/locations/us-east5/" in url


def test_target_reads_the_claude_code_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "my-project")
    assert vertex.target() == vertex.Target("my-project", "global")
    monkeypatch.setenv("CLOUD_ML_REGION", "europe-west1")
    assert vertex.target().region == "europe-west1"


@pytest.mark.parametrize(
    ("project", "region"),
    [
        ("", "global"),
        ("evil.com/x?", "global"),
        ("p", "evil.com/"),
        ("p", "us@x"),
    ],
)
def test_target_refuses_what_could_not_be_a_project_or_region(
    monkeypatch: pytest.MonkeyPatch, project: str, region: str
) -> None:
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", project)
    monkeypatch.setenv("CLOUD_ML_REGION", region)
    with pytest.raises(ValueError, match=r"ANTHROPIC_VERTEX_PROJECT_ID|CLOUD_ML_REGION"):
        vertex.target()


@pytest.mark.parametrize("model", ["openai/gpt-6-luna", "../x", "Claude", ""])
def test_url_refuses_what_could_not_be_a_vertex_model(model: str) -> None:
    with pytest.raises(ValueError, match="model"):
        vertex.Target("p", "global").url(model)


def test_unknown_provider_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "bedrock")
    with pytest.raises(ValueError, match="GATEHOUSE_PROVIDER"):
        vertex.check_provider()


@pytest.mark.asyncio
async def test_request_is_anthropic_messages_with_a_bearer_token(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_reply('```json\n[{"a": 1}]\n```'))

    reply = await vertex.call_model(client, "sys", "diff", "claude-sonnet-5-5")

    args, kwargs = client.post.call_args
    assert args[0].endswith("/models/claude-sonnet-5-5:rawPredict")
    assert kwargs["headers"] == {"Authorization": f"Bearer {STAND_IN}"}
    body = kwargs["json"]
    assert body["anthropic_version"] == "vertex-2023-10-16"
    assert body["system"] == "sys"
    assert body["messages"] == [{"role": "user", "content": "diff"}]
    # Vertex takes the model from the URL; the current models refuse a temperature.
    assert "model" not in body
    assert "temperature" not in body
    # Without it Opus 4.8, the fallback, reasons in the reply itself.
    assert body["thinking"] == {"type": "adaptive"}
    assert reply.text == '[{"a": 1}]'
    assert reply.model == "claude-sonnet-5-5"
    assert not reply.fallback
    assert reply.tokens() == (1000, 200, 0, pytest.approx((1000 * 2 + 200 * 10) / 1e6))


@pytest.mark.asyncio
async def test_overloaded_is_retried(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[_status(529), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"
    assert client.post.call_count == 2


@pytest.mark.asyncio
async def test_a_reply_with_no_text_is_retried(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[_reply("", stop_reason="end_turn"), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"


@pytest.mark.asyncio
async def test_a_client_error_raises_at_once(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_status(400))
    with pytest.raises(httpx.HTTPStatusError):
        await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert client.post.call_count == 1


@pytest.mark.asyncio
async def test_rate_limits_raise_after_max_retries(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_status(429))
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(httpx.HTTPStatusError):
        await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert client.post.call_count == MAX_RETRIES


@pytest.mark.asyncio
async def test_a_stale_token_is_refreshed_once_and_reused(on_vertex: MagicMock) -> None:
    on_vertex.valid = False

    def refresh(request: object) -> None:
        assert isinstance(request, vertex._Request)
        on_vertex.valid = True

    on_vertex.refresh.side_effect = refresh
    assert await vertex.token().get() == STAND_IN
    assert await vertex.token().get() == STAND_IN
    on_vertex.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_a_failed_refresh_is_retryable_and_quotes_nothing(on_vertex: MagicMock) -> None:
    on_vertex.valid = False
    on_vertex.refresh.side_effect = google.auth.exceptions.RefreshError(f"bad {STAND_IN}")
    client = AsyncMock(spec=httpx.AsyncClient)
    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(httpx.TransportError) as caught,
    ):
        await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert STAND_IN not in str(caught.value)
    assert caught.value.__cause__ is None
    client.post.assert_not_called()


def test_token_transport_adapts_httpx() -> None:
    response = httpx.Response(200, content=b"{}", headers={"a": "b"})
    with patch("httpx.request", return_value=response) as request:
        got = vertex._Request()("https://oauth2.example/token", method="POST", body=b"x")
    assert (got.status, got.data, got.headers["a"]) == (200, b"{}", "b")
    assert request.call_args.kwargs["timeout"] == vertex.TOKEN_TIMEOUT


@pytest.mark.asyncio
async def test_an_unreachable_token_endpoint_is_retryable(on_vertex: MagicMock) -> None:
    on_vertex.valid = False
    on_vertex.refresh.side_effect = lambda request: request("https://oauth2.example/token")
    with (
        patch("httpx.request", side_effect=httpx.ConnectError("down")),
        pytest.raises(httpx.TransportError, match="ConnectError"),
    ):
        await vertex.token().get()


def test_cli_on_vertex_needs_no_openrouter_key(
    monkeypatch: pytest.MonkeyPatch, on_vertex: MagicMock
) -> None:
    del on_vertex
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 0
    assert review.call_args.kwargs["model"] == vertex.DEFAULT_MODEL
    assert vertex.DEFAULT_MODEL == "claude-sonnet-5"
    assert vertex.DEFAULT_MODEL in vertex.PRICES
    assert review.call_args.kwargs["api_key"] == ""


def test_cli_model_flag_picks_the_vertex_model(
    monkeypatch: pytest.MonkeyPatch, on_vertex: MagicMock
) -> None:
    del on_vertex
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--model", "claude-haiku-5-5"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit),
    ):
        main()
    assert review.call_args.kwargs["model"] == "claude-haiku-5-5"


def test_cli_without_credentials_exits_2_before_reviewing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "vertex")
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "my-project")
    monkeypatch.setattr(
        "google.auth.default",
        MagicMock(side_effect=google.auth.exceptions.DefaultCredentialsError(STAND_IN)),
    )
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()
    err = capsys.readouterr().err
    assert "DefaultCredentialsError" in err
    assert STAND_IN not in err


@pytest.mark.parametrize(
    ("env", "argv"),
    [
        ({"GATEHOUSE_PROVIDER": "bedrock"}, []),
        ({"GATEHOUSE_PROVIDER": "vertex"}, []),  # no project
        (
            {"GATEHOUSE_PROVIDER": "vertex", "ANTHROPIC_VERTEX_PROJECT_ID": "p"},
            ["--model", "openai/gpt-6-luna"],
        ),
    ],
)
def test_cli_bad_vertex_settings_exit_2(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], argv: list[str]
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["gatehouse", *argv])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()


@pytest.mark.asyncio
async def test_agents_call_vertex_when_it_is_selected(on_vertex: MagicMock) -> None:
    """run_agent sends to Vertex, and never to OpenRouter, once Vertex is selected."""
    from gatehouse.agents import BUG_HUNTER
    from gatehouse.llm import Completion
    from gatehouse.review import run_agent

    del on_vertex
    with (
        patch(
            "gatehouse.vertex.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]", "claude-sonnet-5-5"),
        ) as on_vertex_call,
        patch("gatehouse.review.call_model", new_callable=AsyncMock) as openrouter,
    ):
        run = await run_agent(
            AsyncMock(spec=httpx.AsyncClient),
            BUG_HUNTER,
            user_prompt="diff",
            model="claude-sonnet-5-5",
            api_key="",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
        )
    assert run.findings == []
    on_vertex_call.assert_awaited_once()
    openrouter.assert_not_called()


@pytest.mark.asyncio
async def test_a_dropped_connection_is_retried(on_vertex: MagicMock) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), _reply()])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"
    assert client.post.call_count == 2


def test_usage_counts_cached_input_and_ignores_what_is_not_a_count() -> None:
    usage = vertex._usage(
        "claude-haiku-5-5",
        {
            "input_tokens": 100,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 3,
            "output_tokens": True,
        },
    )
    assert usage["prompt_tokens"] == 123
    assert usage["completion_tokens"] == 0
    assert usage["cost"] == pytest.approx((100 + 20 * 1.25 + 3 * 0.1) * 0.10 / 1e6)
    assert vertex._usage("claude-opus-5-5", {"input_tokens": 5})["cost"] == 0
    assert vertex._usage("claude-sonnet-5-5", None) == {}


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"type": "error", "error": {"type": "overloaded_error"}},
        {"type": "message"},
        {"type": "message", "content": "[]"},
        {"type": "message", "content": [{"type": "thinking", "thinking": "x"}]},
        {"type": "message", "content": [{"type": "text", "text": 5}, "text"]},
    ],
)
def test_a_body_with_no_text_block_is_no_review(body: object) -> None:
    assert vertex._reply_text(body) is None


def test_text_blocks_are_joined_around_thinking() -> None:
    body = {
        "content": [
            {"type": "text", "text": "[{"},
            {"type": "thinking", "thinking": "hidden"},
            {"type": "text", "text": '"a": 1}]'},
        ]
    }
    assert vertex._reply_text(body) == '[{"a": 1}]'


@pytest.mark.asyncio
async def test_a_refusal_raises_at_once_and_says_so(on_vertex: MagicMock) -> None:
    """Even one that also said "[]": a declined review is not a clean one."""
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_reply("[]", stop_reason="refusal"))
    with pytest.raises(httpx.HTTPStatusError, match="stop_reason=refusal"):
        await vertex.call_model(client, "s", "u", "claude-sonnet-5")
    assert client.post.call_count == 1


async def _review(client: AsyncMock) -> Any:
    """One Constitution sample on Vertex's default model, over a mocked HTTP client."""
    from gatehouse.agents import CONSTITUTION
    from gatehouse.review import RetryBudget, run_agent

    with patch("asyncio.sleep", new_callable=AsyncMock):
        return await run_agent(
            client,
            CONSTITUTION,
            user_prompt="diff",
            model=vertex.DEFAULT_MODEL,
            api_key="",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
            retry_budget=RetryBudget(1),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "stop_reason"),
    [
        ("null", "end_turn"),
        ("", "end_turn"),
        ("I found nothing to report.", "end_turn"),
        ("", "refusal"),
    ],
)
async def test_no_review_goes_to_the_fallback_model(
    on_vertex: MagicMock, capsys: pytest.CaptureFixture[str], text: str, stop_reason: str
) -> None:
    """The bad reply's head and stop reason are logged, and Opus finishes the review."""
    del on_vertex

    async def post(url: str, **_kwargs: Any) -> httpx.Response:
        if vertex.FALLBACK_MODEL in url:
            return _reply(model=vertex.FALLBACK_MODEL, stop_reason="end_turn")
        return _reply(text, model=vertex.DEFAULT_MODEL, stop_reason=stop_reason)

    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(side_effect=post)
    run = await _review(client)

    assert run.findings == []
    assert run.reason is None
    err = capsys.readouterr().err
    assert f"asking {vertex.FALLBACK_MODEL}" in err
    assert f"stop_reason={stop_reason} reply={text!r}" in err
    assert f"model={vertex.FALLBACK_MODEL}" in err
    assert "fallback=yes" in err


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "stop_reason"), [("null", "end_turn"), ("[]", "refusal")])
async def test_no_review_from_either_model_is_unfinished(
    on_vertex: MagicMock, text: str, stop_reason: str
) -> None:
    del on_vertex
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_reply(text, stop_reason=stop_reason))
    run = await _review(client)
    assert run.findings is None
    assert run.reason is not None
    assert client.post.call_count == 2


def test_cli_bad_fallback_model_exits_2(
    on_vertex: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    del on_vertex
    monkeypatch.setenv("GATEHOUSE_FALLBACK_MODEL", "openai/gpt-6-luna")
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()
