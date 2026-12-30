"""Claude on Vertex AI: target, token, request shape, retries and CLI selection (mocked)."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import google.auth.exceptions
import httpx
import pytest

from gatehouse import vertex
from gatehouse.chunks import PART_BYTES
from gatehouse.cli import main
from gatehouse.llm import MAX_RETRIES
from gatehouse.review import run_review

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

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


def _sse(*events: dict[str, Any]) -> bytes:
    """Server-sent events as Vertex writes them."""
    return b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
        for event in events
    )


def _text(text: str) -> dict[str, Any]:
    delta = {"type": "text_delta", "text": text}
    return {"type": "content_block_delta", "index": 1, "delta": delta}


def _start(model: str = "claude-sonnet-5-5") -> dict[str, Any]:
    usage = {"input_tokens": 1000, "output_tokens": 1}
    message = {"type": "message", "model": model, "content": [], "usage": usage}
    return {"type": "message_start", "message": message}


def _stop(stop_reason: str = "end_turn") -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"input_tokens": None, "output_tokens": 200},
        },
        {"type": "message_stop"},
    )


def _reply(
    text: str = "[]", model: str = "claude-sonnet-5-5", stop_reason: str = "end_turn"
) -> httpx.Response:
    """A whole streamed reply, its text split across two deltas."""
    thinking = {"type": "thinking_delta", "thinking": ""}
    events = (
        _start(model),
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
        {"type": "content_block_delta", "index": 0, "delta": thinking},
        {"type": "ping"},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        _text(text[:1]),
        _text(text[1:]),
        *_stop(stop_reason),
    )
    return httpx.Response(200, content=_sse(*events))


class _Vertex:
    """A client whose requests are recorded and answered in turn, the last answer repeating."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = answers
        self.requests: list[httpx.Request] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        answer = self.answers[min(len(self.requests), len(self.answers) - 1)]
        self.requests.append(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, content=answer.content)


def _status(code: int) -> httpx.Response:
    return httpx.Response(code)


def test_global_url_has_no_region_in_its_host() -> None:
    url = vertex.Target("p-1", "global").url("claude-sonnet-5-5")
    assert url == (
        "https://aiplatform.googleapis.com/v1/projects/p-1/locations/global"
        "/publishers/anthropic/models/claude-sonnet-5-5:streamRawPredict"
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
    server = _Vertex(_reply('```json\n[{"a": 1}]\n```'))

    reply = await vertex.call_model(server.client, "sys", "diff", "claude-sonnet-5-5")

    (request,) = server.requests
    assert request.url.path.endswith("/models/claude-sonnet-5-5:streamRawPredict")
    assert request.headers["Authorization"] == f"Bearer {STAND_IN}"
    body = json.loads(request.content)
    assert body["stream"] is True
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
    server = _Vertex(_status(529), _reply())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"
    assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_a_reply_with_no_text_is_retried(on_vertex: MagicMock) -> None:
    del on_vertex
    server = _Vertex(_reply("", stop_reason="end_turn"), _reply())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"


@pytest.mark.asyncio
async def test_a_client_error_raises_at_once(on_vertex: MagicMock) -> None:
    del on_vertex
    server = _Vertex(_status(400))
    with pytest.raises(httpx.HTTPStatusError):
        await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_rate_limits_raise_after_max_retries(on_vertex: MagicMock) -> None:
    del on_vertex
    server = _Vertex(_status(429))
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(httpx.HTTPStatusError):
        await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert len(server.requests) == MAX_RETRIES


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
    server = _Vertex(_reply())
    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(httpx.TransportError) as caught,
    ):
        await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert STAND_IN not in str(caught.value)
    assert caught.value.__cause__ is None
    assert server.requests == []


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
    server = _Vertex(httpx.ReadTimeout("slow"), _reply())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5-5")
    assert reply.text == "[]"
    assert len(server.requests) == 2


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
    server = _Vertex(_reply("[]", stop_reason="refusal"))
    with pytest.raises(httpx.HTTPStatusError, match="stop_reason=refusal"):
        await vertex.call_model(server.client, "s", "u", "claude-sonnet-5")
    assert len(server.requests) == 1


async def _review(client: httpx.AsyncClient) -> Any:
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

    replies = {
        vertex.DEFAULT_MODEL: {"text": text, "stop_reason": stop_reason},
        vertex.FALLBACK_MODEL: {},
    }

    def answer(request: httpx.Request) -> httpx.Response:
        model = request.url.path.rpartition("/")[2].partition(":")[0]
        return _reply(model=model, **replies[model])

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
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
    server = _Vertex(_reply(text, stop_reason=stop_reason))
    run = await _review(server.client)
    assert run.findings is None
    assert run.reason is not None
    assert len(server.requests) == 2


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ((_start(), _text("[]")), "before message_stop"),
        ((_start(), _text("[]"), {"type": "error", "error": {"type": "overloaded_error"}}), "over"),
    ],
)
async def test_a_stream_cut_short_is_retried_never_taken_as_a_review(
    on_vertex: MagicMock, events: tuple[dict[str, Any], ...], reason: str
) -> None:
    """The "[]" that did arrive would otherwise read as a clean review."""
    del on_vertex
    cut = httpx.Response(200, content=_sse(*events))
    with patch("asyncio.sleep", new_callable=AsyncMock):
        server = _Vertex(cut, _reply("[1]"))
        reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5")
        assert reply.text == "[1]"

        server = _Vertex(cut)
        with pytest.raises(httpx.RemoteProtocolError, match=reason):
            await vertex.call_model(server.client, "s", "u", "claude-sonnet-5")
        assert len(server.requests) == MAX_RETRIES


@pytest.mark.asyncio
async def test_a_malformed_event_is_retried(on_vertex: MagicMock) -> None:
    del on_vertex
    server = _Vertex(httpx.Response(200, content=b"data: {oops\n\n"), _reply())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5")
    assert reply.text == "[]"
    assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_a_unicode_line_separator_does_not_split_an_event(on_vertex: MagicMock) -> None:
    del on_vertex
    text = '["a\u2028b\x85c"]'
    server = _Vertex(_reply(text))
    reply = await vertex.call_model(server.client, "s", "u", "claude-sonnet-5")
    assert reply.text == text


@pytest.mark.asyncio
async def test_events_split_anywhere_are_put_back_together(on_vertex: MagicMock) -> None:
    """One byte a chunk cuts inside `data:`, the JSON and a multi-byte character."""
    del on_vertex
    text = '["naïve ✓"]'

    async def bytewise() -> AsyncIterator[bytes]:
        for byte in _reply(text).content:
            yield bytes([byte])

    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=bytewise()))
    async with httpx.AsyncClient(transport=transport) as client:
        reply = await vertex.call_model(client, "s", "u", "claude-sonnet-5")
    assert reply.text == text
    assert reply.tokens()[:2] == (1000, 200)


# The slow server's numbers, in seconds: every gap is well inside the read
# timeout, and the whole reply well outside it.
READ_TIMEOUT = 1.0
EVENT_GAP = 0.15
SLOW_EVENTS = 12


async def _call_slow_server(monkeypatch: pytest.MonkeyPatch, *, stall: bool) -> tuple[Any, int]:
    """Call a real HTTP server that takes longer than the read timeout to finish its reply.

    It sends an event every EVENT_GAP. With stall it sends nothing after the
    first, and to a request that did not ask for a stream it sends nothing at
    all: Vertex holds such a reply back until the whole of it is written.
    Returns the reply, or the error it ended in, and how many requests came.
    """
    requests = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal requests
        requests += 1
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":")[1])
            for line in head.splitlines()
            if line.lower().startswith(b"content-length:")
        )
        streaming = json.loads(await reader.readexactly(length)).get("stream", False)
        if streaming:
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + _sse(_start()))
            await writer.drain()
        if stall or not streaming:
            await reader.read()  # returns once the client gives up
        else:
            for number in range(SLOW_EVENTS):
                await asyncio.sleep(EVENT_GAP)
                writer.write(_sse(_text(f"{number} ")))
                await writer.drain()
            writer.write(_sse(*_stop()))
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(vertex.Target, "url", lambda *_: f"http://127.0.0.1:{port}/")
    monkeypatch.setattr(vertex, "REQUEST_TIMEOUT", READ_TIMEOUT)
    monkeypatch.setattr(vertex, "MAX_RETRIES", 2)
    monkeypatch.setattr(vertex, "MAX_TOTAL_BACKOFF", 0.0)
    async with server, httpx.AsyncClient(trust_env=False) as client:
        try:
            outcome: Any = await vertex.call_model(client, "s", "u", "claude-sonnet-5")
        except httpx.HTTPError as exc:
            outcome = exc
    return outcome, requests


@pytest.mark.asyncio
async def test_a_reply_slower_than_the_read_timeout_finishes(
    on_vertex: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    del on_vertex
    assert EVENT_GAP * SLOW_EVENTS > READ_TIMEOUT
    reply, requests = await _call_slow_server(monkeypatch, stall=False)
    assert reply.text.split() == [str(number) for number in range(SLOW_EVENTS)]
    assert reply.tokens()[:2] == (1000, 200)
    assert requests == 1


@pytest.mark.asyncio
async def test_a_stalled_reply_still_times_out(
    on_vertex: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    del on_vertex
    outcome, requests = await _call_slow_server(monkeypatch, stall=True)
    assert isinstance(outcome, httpx.ReadTimeout)
    assert requests == 2


# What the Bug Hunter spent on a prompt this size before its findings were out.
LONG_REPLY_TOKENS = 20_000


@pytest.mark.asyncio
async def test_a_65k_token_diff_is_reviewed(
    on_vertex: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """The largest diff sent whole, answered at length and with prose first, finishes."""
    del on_vertex
    planted = "    return items[len(items)]  # planted"
    lines = [f"    value_{n} = compute({n}, retries=3)" for n in range(2800)]
    body = "".join(f"+{line}\n" for line in ["def last(items):", *lines, planted])
    diff = (
        "diff --git a/src/last.py b/src/last.py\nnew file mode 100644\n--- /dev/null\n"
        f"+++ b/src/last.py\n@@ -0,0 +1,{len(lines) + 2} @@\n{body}"
    )
    assert 0.9 * PART_BYTES < len(diff.encode()) <= PART_BYTES
    finding = {
        "file": "src/last.py",
        "lineStart": len(lines) + 2,
        "lineEnd": len(lines) + 2,
        "severity": "high",
        "category": "bug",
        "description": "index past the end",
        "suggestion": "use -1",
        "evidence": planted,
        "confidence": 95,
    }
    review = f"Based on my review, one plausible concern:\n\n```json\n{json.dumps([finding])}\n```"

    def answer(request: httpx.Request) -> httpx.Response:
        room = json.loads(request.content)["max_tokens"] >= LONG_REPLY_TOKENS
        text, stop_reason = (review, "end_turn") if room else (review[:80], "max_tokens")
        return _reply(text, vertex.DEFAULT_MODEL, stop_reason)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    with (
        patch("gatehouse.review.fetch_answered_threads", return_value=[]),
        patch("gatehouse.review.get_file_listing", return_value="src/last.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.load_constitution", return_value=None),
        patch("gatehouse.review.httpx.AsyncClient", return_value=client),
    ):
        exit_code = await run_review(
            stdin_diff=diff, agent_slugs=["bugs"], model=vertex.DEFAULT_MODEL
        )

    out = capsys.readouterr()
    assert "Review incomplete" not in out.err
    assert "index past the end" in out.out
    assert exit_code == 1  # it finished, and the bug it found blocks
    assert "fallback=yes" not in out.err
