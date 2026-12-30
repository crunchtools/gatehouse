"""Tests for review orchestration (mocked API)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

if TYPE_CHECKING:
    from pathlib import Path

import httpx
import pytest

from gatehouse.agents import (
    BUG_HUNTER,
    CONSISTENCY_CHECK,
    DOCUMENTATION,
    GENERAL,
    SECURITY_SCAN,
    TEST_COVERAGE,
)
from gatehouse.config import CONFIG_FILE, ConfigError
from gatehouse.consensus import (
    BLOCKING_SEVERITIES,
    BLOCKING_VOTES_KEY,
    BLOCKS_KEY,
    MEMBER_LINES_KEY,
    SAMPLES_KEY,
    VOTES_KEY,
)
from gatehouse.llm import Completion
from gatehouse.review import (
    CONFIDENCE_THRESHOLD,
    MAX_ADVISORY_LOWS,
    MAX_CONCURRENT_CALLS,
    _cap_advisory_lows,
    _drop_reraised,
    _evidence_haystack,
    _evidence_is_real,
    _failure_class,
    _has_blocking_findings,
    _save_usage,
    load_constitution,
    max_concurrency,
    run_review,
)

VOTE_KEYS = frozenset({VOTES_KEY, SAMPLES_KEY, BLOCKING_VOTES_KEY, BLOCKS_KEY, MEMBER_LINES_KEY})

# Quotes every fixture's evidence: findings whose evidence is not in the
# diff are dropped before they are reported.
MOCK_DIFF = """\
diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,3 @@
-my_var = 1
+myVar = 1
 x = get_data()
+user.name.lower()
"""


@pytest.fixture(autouse=True)
def github_threads():
    """CI sets GITHUB_REPOSITORY; never let a test fetch real review threads."""
    with patch("gatehouse.review.fetch_answered_threads", return_value=[]) as fetch:
        yield fetch


MOCK_BLOCKING_FINDINGS = json.dumps(
    [
        {
            "file": "src/app.py",
            "lineStart": 3,
            "lineEnd": 3,
            "severity": "high",
            "category": "bug",
            "description": "Null reference on user input",
            "suggestion": "Add null check",
            "evidence": "Line 3: user.name.lower()",
            "confidence": 95,
        },
    ]
)

MOCK_LOW_CONFIDENCE = json.dumps(
    [
        {
            "file": "src/app.py",
            "lineStart": 20,
            "lineEnd": 20,
            "severity": "high",
            "category": "bug",
            "description": "Possible issue",
            "suggestion": "Check it",
            "evidence": "Line 20: x = get_data()",
            "confidence": 60,
        },
    ]
)

MOCK_ADVISORY_FINDINGS = json.dumps(
    [
        {
            "file": "src/app.py",
            "lineStart": 1,
            "lineEnd": 1,
            "severity": "medium",
            "category": "quality",
            "description": "Inconsistent naming",
            "suggestion": "Use snake_case",
            "evidence": "Line 1: myVar = 1",
            "confidence": 90,
        },
    ]
)


def test_confidence_threshold_value() -> None:
    assert CONFIDENCE_THRESHOLD == 80


def test_blocking_severities() -> None:
    assert "critical" in BLOCKING_SEVERITIES
    assert "high" in BLOCKING_SEVERITIES
    assert "medium" not in BLOCKING_SEVERITIES
    assert "low" not in BLOCKING_SEVERITIES


@pytest.mark.asyncio
async def test_run_review_no_diff() -> None:
    """Empty diff exits 0."""
    with patch("gatehouse.review.get_git_diff", return_value=""):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=None,
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_review_blocking_finding() -> None:
    """High-severity finding from blocking agent exits 1."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 1


@pytest.mark.asyncio
async def test_run_review_advisory_mode() -> None:
    """Advisory mode exits 0 even with blocking findings."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=True,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_review_advisory_agent_only() -> None:
    """Advisory-only agents never cause exit 1."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_ADVISORY_FINDINGS),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["consistency"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_confidence_filtering() -> None:
    """Findings below confidence threshold are filtered out."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_LOW_CONFIDENCE),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_review_api_error_graceful() -> None:
    """An agent whose API calls fail marks the review incomplete: exit 2."""
    import httpx

    mock_request = httpx.Request("POST", "https://example.com")
    mock_response = httpx.Response(429, request=mock_request)
    error = httpx.HTTPStatusError("rate limited", request=mock_request, response=mock_response)
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            side_effect=error,
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 2


@pytest.mark.asyncio
async def test_run_review_invalid_json_graceful() -> None:
    """Invalid JSON from the model marks the review incomplete: exit 2."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("not valid json{{{"),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 2


@pytest.mark.asyncio
async def test_run_review_empty_array_response() -> None:
    """Empty findings array exits 0."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_review_multiple_agents() -> None:
    """Multiple agents run concurrently and results are aggregated."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs", "security", "performance"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 1


@pytest.mark.asyncio
async def test_llm_retries_on_429() -> None:
    """call_model retries on 429 with backoff."""
    import httpx

    from gatehouse.llm import call_model

    rate_limit_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.com"),
    )
    ok_response = httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": "[]"}}]},
        request=httpx.Request("POST", "https://example.com"),
    )

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=[rate_limit_response, ok_response])

    with patch("asyncio.sleep", new_callable=AsyncMock):
        text = await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")

    assert text.text == "[]"
    assert mock_client.post.call_count == 2


@pytest.mark.asyncio
async def test_llm_honors_retry_after_header() -> None:
    """call_model sleeps for Retry-After seconds when present."""
    import httpx

    from gatehouse.llm import call_model

    rate_limit_response = httpx.Response(
        429,
        headers={"Retry-After": "7"},
        request=httpx.Request("POST", "https://example.com"),
    )
    ok_response = httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": "[]"}}]},
        request=httpx.Request("POST", "https://example.com"),
    )

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=[rate_limit_response, ok_response])

    sleep_mock = AsyncMock()
    with patch("asyncio.sleep", sleep_mock):
        text = await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")

    assert text.text == "[]"
    sleep_mock.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_llm_raises_after_max_retries() -> None:
    """call_model raises after exhausting retries."""
    import httpx

    from gatehouse.llm import MAX_RETRIES, call_model

    rate_limit_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.com"),
    )

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=rate_limit_response)

    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")

    assert mock_client.post.call_count == MAX_RETRIES


@pytest.mark.asyncio
async def test_run_review_stdin_diff() -> None:
    """stdin_diff bypasses git diff and uses the provided diff."""
    with (
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ),
    ):
        exit_code = await run_review(
            stdin_diff="diff --git a/foo.py b/foo.py\n+print('hi')",
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


@pytest.mark.asyncio
async def test_run_review_stdin_empty() -> None:
    """Empty stdin diff exits 0."""
    exit_code = await run_review(
        stdin_diff="",
        agent_slugs=None,
        model="openai/gpt-6-luna",
        advisory=False,
        verbose=False,
        api_key="test-key",
    )
    assert exit_code == 0


def test_load_constitution_override(tmp_path: Path) -> None:
    """Explicit override path loads that file."""
    f = tmp_path / "custom.md"
    f.write_text("my constitution")
    assert load_constitution(str(f)) == "my constitution"


def test_load_constitution_override_missing(tmp_path: Path) -> None:
    """Explicit override path that doesn't exist exits 2."""
    with pytest.raises(SystemExit) as exc_info:
        load_constitution(str(tmp_path / "missing.md"))
    assert exc_info.value.code == 2


def test_load_constitution_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery finds files in priority order."""
    monkeypatch.chdir(tmp_path)
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text("agents rules")
    assert load_constitution() == "agents rules"

    specify_dir = tmp_path / ".specify" / "memory"
    specify_dir.mkdir(parents=True)
    (specify_dir / "constitution.md").write_text("specify rules")
    assert load_constitution() == "specify rules"


def test_load_constitution_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Returns None when no constitution file found."""
    monkeypatch.chdir(tmp_path)
    assert load_constitution() is None


@pytest.mark.asyncio
async def test_run_review_constitution_skipped() -> None:
    """Constitution agent is skipped when no constitution file found."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.load_constitution", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ),
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["constitution"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
        )
    assert exit_code == 0


def test_detect_default_branch_from_origin_head() -> None:
    """detect_default_branch reads origin/HEAD when available."""
    from gatehouse.review import detect_default_branch

    with patch(
        "gatehouse.review.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="refs/remotes/origin/master\n",
        ),
    ):
        assert detect_default_branch() == "master"


def test_detect_default_branch_fallback() -> None:
    """detect_default_branch falls back to checking main then master."""
    from gatehouse.review import detect_default_branch

    origin_fail = subprocess.CompletedProcess(args=[], returncode=1, stdout="")
    main_fail = subprocess.CompletedProcess(args=[], returncode=1, stdout="")
    master_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="abc123\n")

    with patch(
        "gatehouse.review.subprocess.run",
        side_effect=[origin_fail, main_fail, master_ok],
    ):
        assert detect_default_branch() == "master"


def test_has_blocking_findings_true() -> None:
    finding = {"severity": "high", "confidence": 95, BLOCKS_KEY: True}
    results = [(BUG_HUNTER, [finding])]
    assert _has_blocking_findings(results) is True


def test_has_blocking_findings_reads_only_the_tallys_verdict() -> None:
    """No fallback rule: a severity without the verdict is not a blocking finding."""
    results = [(BUG_HUNTER, [{"severity": "critical", "confidence": 99}])]
    assert _has_blocking_findings(results) is False


def test_has_blocking_findings_false_advisory_agent() -> None:
    finding = {"severity": "high", "confidence": 95, BLOCKS_KEY: False}
    results = [(CONSISTENCY_CHECK, [finding])]
    assert _has_blocking_findings(results) is False


def test_has_blocking_findings_false_low_severity() -> None:
    finding = {"severity": "low", "confidence": 95}
    results = [(BUG_HUNTER, [finding])]
    assert _has_blocking_findings(results) is False


def test_has_blocking_findings_empty() -> None:
    results = [(BUG_HUNTER, [])]
    assert _has_blocking_findings(results) is False


@pytest.mark.asyncio
async def test_run_review_comment_flag_calls_post() -> None:
    """When comment=True, post_pr_review is called."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
        patch(
            "gatehouse.review.post_pr_review",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_post,
    ):
        await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
            comment=True,
        )
    mock_post.assert_awaited_once()
    assert mock_post.call_args.args[1] is True


@pytest.mark.asyncio
async def test_run_review_advisory_posts_comment_not_request_changes() -> None:
    """Advisory mode posts a COMMENT review even when findings are blocking."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
        patch(
            "gatehouse.review.post_pr_review",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_post,
    ):
        exit_code = await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=True,
            verbose=False,
            api_key="test-key",
            comment=True,
        )
    assert exit_code == 0
    mock_post.assert_awaited_once()
    assert mock_post.call_args.args[1] is False


@pytest.mark.asyncio
async def test_run_review_no_comment_flag_skips_post() -> None:
    """When comment=False (default), post_pr_review is not called."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
        patch(
            "gatehouse.review.post_pr_review",
            new_callable=AsyncMock,
        ) as mock_post,
    ):
        await run_review(
            base="main",
            staged=False,
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=False,
            verbose=False,
            api_key="test-key",
            comment=False,
        )
    mock_post.assert_not_awaited()


def test_load_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """load_env_file loads KEY=VALUE pairs without overwriting existing env."""
    from gatehouse.cli import load_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text("FOO=bar\nBAZ=qux\n# comment\n\nINVALID\n")

    monkeypatch.delenv("FOO", raising=False)
    monkeypatch.setenv("BAZ", "existing")

    load_env_file(env_file)

    assert os.environ["FOO"] == "bar"
    assert os.environ["BAZ"] == "existing"

    monkeypatch.delenv("FOO", raising=False)


def test_load_env_file_missing(tmp_path: Path) -> None:
    """load_env_file does nothing when file doesn't exist."""
    from gatehouse.cli import load_env_file

    before = dict(os.environ)
    load_env_file(tmp_path / "nonexistent.env")
    assert dict(os.environ) == before


def test_load_env_file_rejects_spaces_in_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gatehouse.cli import load_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text("FOO BAR=value\n")
    monkeypatch.delenv("FOO BAR", raising=False)
    load_env_file(env_file)
    assert "FOO BAR" not in os.environ


def test_load_env_file_rejects_dash_in_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from gatehouse.cli import load_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text("foo-bar=value\n")
    monkeypatch.delenv("foo-bar", raising=False)
    load_env_file(env_file)
    assert "foo-bar" not in os.environ


def test_load_env_file_accepts_lowercase(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from gatehouse.cli import load_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text("http_proxy=http://proxy:3128\n")
    monkeypatch.delenv("http_proxy", raising=False)
    load_env_file(env_file)
    assert os.environ["http_proxy"] == "http://proxy:3128"
    monkeypatch.delenv("http_proxy", raising=False)


def test_load_env_file_rejects_leading_digit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gatehouse.cli import load_env_file

    env_file = tmp_path / "test.env"
    env_file.write_text("2FOO=value\n")
    monkeypatch.delenv("2FOO", raising=False)
    load_env_file(env_file)
    assert "2FOO" not in os.environ


@pytest.mark.asyncio
async def test_llm_fallback_backoff_has_jitter() -> None:
    """Fallback backoff includes random jitter factor."""
    import httpx

    from gatehouse.llm import INITIAL_BACKOFF, call_model

    rate_limit_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://example.com"),
    )
    ok_response = httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": "[]"}}]},
        request=httpx.Request("POST", "https://example.com"),
    )

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=[rate_limit_response, ok_response])

    sleep_mock = AsyncMock()
    with (
        patch("asyncio.sleep", sleep_mock),
        patch("gatehouse.llm.random.random", return_value=0.25),
    ):
        await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")

    expected = INITIAL_BACKOFF * (2**0) * (0.5 + 0.25)
    sleep_mock.assert_awaited_once_with(expected)


def test_cli_missing_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Missing OPENROUTER_API_KEY exits 2."""
    from gatehouse import cli

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / "nonexistent.env")
    monkeypatch.setattr("sys.argv", ["gatehouse"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2


def test_cli_missing_key_file_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A key file that is gone is a gate that could not run (2), not a traceback (1)."""
    from gatehouse import cli

    missing = tmp_path / "gone"
    monkeypatch.setenv("OPENROUTER_API_KEY_FILE", str(missing))
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / "nonexistent.env")
    monkeypatch.setattr("sys.argv", ["gatehouse"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert str(missing) in capsys.readouterr().err


def test_llm_url_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from gatehouse.llm import OPENROUTER_API_URL, llm_url

    monkeypatch.delenv("GATEHOUSE_LLM_BASE_URL", raising=False)
    assert llm_url() == OPENROUTER_API_URL


def test_llm_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from gatehouse.llm import llm_url

    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", "https://gw.example/llm/v1/")
    assert llm_url() == "https://gw.example/llm/v1/chat/completions"


@pytest.mark.parametrize(
    "value",
    [
        "ftp://gw.example/v1",
        "https://",
        "https://[",
        "gw.example/v1",
        "http://gw.example/v1",
        "https://gw.example/v1/chat/completions",
    ],
)
def test_llm_url_invalid(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from gatehouse.llm import llm_url

    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", value)
    with pytest.raises(ValueError, match="GATEHOUSE_LLM_BASE_URL"):
        llm_url()


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("LocalHost", True),
        ("127.0.0.1", True),
        ("127.255.0.9", True),
        ("::1", True),
        # A gateway on the container bridge of the host Gatehouse runs on.
        ("10.89.15.2", True),
        ("10.0.0.1", True),
        ("192.168.1.1", True),
        ("172.16.0.1", True),
        ("169.254.1.1", True),
        ("fc00::1", True),
        ("fe80::1", True),
        ("128.0.0.1", False),
        ("8.8.8.8", False),
        ("::2", False),
        # Carrier-grade NAT is the carrier's network, not the operator's.
        ("100.64.0.1", False),
        # Special-purpose ranges `ipaddress.is_private` admits and no gateway
        # is on: benchmarking, documentation, reserved.
        ("198.18.0.1", False),
        ("192.0.2.1", False),
        ("240.0.0.1", False),
        ("2001:db8::1", False),
        # A name resolves wherever DNS says, which this cannot check, so only
        # the one name that is loopback by definition is accepted.
        ("localhost.example", False),
        ("gw.example", False),
    ],
)
def test_is_private(host: str, expected: bool) -> None:
    from gatehouse.llm import _is_private

    assert _is_private(host) is expected


@pytest.mark.parametrize(
    "value",
    [
        "http://localhost:8080/v1",
        "http://LOCALHOST/v1",
        "http://127.0.0.2:8080/v1",
        "http://[::1]:8080/v1",
        # The shape the developer seats use: Trentina's LLM proxy on the
        # container bridge, which serves plain http and no TLS (RT#1559).
        "http://10.89.15.2:8019/proxy/llm/openrouter/v1",
        "http://[fc00::1]:8019/proxy/llm/openrouter/v1",
    ],
)
def test_llm_url_http_private_accepted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from gatehouse.llm import llm_url

    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", value)
    assert llm_url() == value + "/chat/completions"


@pytest.mark.parametrize(
    "value",
    [
        "http://128.0.0.1/v1",
        "http://[::2]/v1",
        "http://localhost.example/v1",
        "http://8.8.8.8/v1",
        "http://openrouter.ai/api/v1",
    ],
)
def test_llm_url_http_public_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from gatehouse.llm import llm_url

    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", value)
    with pytest.raises(ValueError, match="loopback or on a private network"):
        llm_url()


def test_cli_invalid_base_url_exits_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from gatehouse import cli

    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", "ftp://x")
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / "nonexistent.env")
    monkeypatch.setattr("sys.argv", ["gatehouse"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2


@pytest.mark.asyncio
async def test_llm_override_targets_base_and_keeps_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from gatehouse.llm import call_model

    monkeypatch.setenv("GATEHOUSE_LLM_BASE_URL", "http://localhost:8080/v1")
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=_ok("[]"))
    await call_model(mock_client, "sys", "user", "openai/gpt-6-luna", "k")

    args, kwargs = mock_client.post.call_args
    assert args[0] == "http://localhost:8080/v1/chat/completions"
    assert kwargs["json"]["provider"] == {"zdr": True, "data_collection": "deny"}


def _ok(content: str) -> Any:
    import httpx

    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        request=httpx.Request("POST", "https://example.com"),
    )


@pytest.mark.asyncio
async def test_llm_payload_pins_zdr_and_withholds_fallback() -> None:
    """Every request enforces ZDR/no-training; the first offers no fallback model."""
    import httpx

    from gatehouse.llm import OPENROUTER_API_URL, call_model

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=_ok("[]"))
    await call_model(mock_client, "sys", "user", "openai/gpt-6-luna", "k")

    args, kwargs = mock_client.post.call_args
    assert args[0] == OPENROUTER_API_URL
    body = kwargs["json"]
    assert body["provider"] == {"zdr": True, "data_collection": "deny"}
    assert body["models"] == ["openai/gpt-6-luna"]
    assert kwargs["headers"]["Authorization"] == "Bearer k"


@pytest.mark.asyncio
async def test_llm_fallback_offered_on_last_attempt_only() -> None:
    """A rate-limited primary is retried alone; only the last attempt lists the fallback."""
    import httpx

    from gatehouse.llm import MAX_RETRIES, call_model

    limited = httpx.Response(429, request=httpx.Request("POST", "https://example.com"))
    sent: list[list[str]] = []

    async def post(*_: Any, **kwargs: Any) -> httpx.Response:
        sent.append(list(kwargs["json"]["models"]))
        return limited if len(sent) < MAX_RETRIES else _ok("[]")

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=post)
    with patch("asyncio.sleep", new_callable=AsyncMock):
        await call_model(mock_client, "sys", "user", "openai/gpt-6-luna", "k")
    assert sent[:-1] == [["openai/gpt-6-luna"]] * (MAX_RETRIES - 1)
    assert sent[-1] == ["openai/gpt-6-luna", "google/gemini-3.5-flash-lite"]


_REQUEST = httpx.Request("POST", "https://example.com")


async def _models_sent(*replies: httpx.Response | Exception) -> tuple[list[list[str]], AsyncMock]:
    """Run call_model against canned replies; return each attempt's models and the sleep mock."""
    from gatehouse.llm import call_model

    sent: list[list[str]] = []
    queue = list(replies)

    async def post(*_: Any, **kwargs: Any) -> httpx.Response:
        sent.append(list(kwargs["json"]["models"]))
        reply = queue.pop(0) if queue else _ok("[]")
        if isinstance(reply, Exception):
            raise reply
        return reply

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=post)
    with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
        await call_model(mock_client, "sys", "user", "openai/gpt-6-luna", "k")
    return sent, sleep


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [400, 404, 500, 504])
async def test_llm_unretryable_error_goes_straight_to_fallback(code: int) -> None:
    """A 400 (too long) or 404 (no ZDR endpoint) reaches the fallback on attempt 2, unslept."""
    from gatehouse.llm import FALLBACK_MODELS

    sent, sleep = await _models_sent(httpx.Response(code, request=_REQUEST))
    assert sent == [["openai/gpt-6-luna"], ["openai/gpt-6-luna", *FALLBACK_MODELS]]
    assert sum(c.args[0] for c in sleep.await_args_list) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 402, 403])
async def test_llm_key_errors_raise_without_fallback(code: int) -> None:
    """A key, credit or permission error is not the model's fault; it raises at once."""
    with pytest.raises(httpx.HTTPStatusError):
        await _models_sent(httpx.Response(code, request=_REQUEST))


@pytest.mark.asyncio
async def test_llm_fallback_error_raises() -> None:
    """An unretryable error with the fallback already listed raises."""
    with pytest.raises(httpx.HTTPStatusError):
        await _models_sent(
            httpx.Response(400, request=_REQUEST), httpx.Response(400, request=_REQUEST)
        )


@pytest.mark.asyncio
async def test_llm_transport_errors_hold_fallback_to_last_attempt() -> None:
    """Timeouts on attempts 1-4 retry the requested model; attempt 5 lists the fallback."""
    from gatehouse.llm import FALLBACK_MODELS, MAX_RETRIES

    sent, _ = await _models_sent(*[httpx.ReadTimeout("slow")] * (MAX_RETRIES - 1))
    assert sent[:-1] == [["openai/gpt-6-luna"]] * (MAX_RETRIES - 1)
    assert sent[-1] == ["openai/gpt-6-luna", *FALLBACK_MODELS]


@pytest.mark.asyncio
async def test_llm_total_backoff_is_capped() -> None:
    """Long Retry-After hints sleep no more than MAX_TOTAL_BACKOFF across a call."""
    from gatehouse.llm import MAX_RETRIES, MAX_TOTAL_BACKOFF

    limited = httpx.Response(429, headers={"Retry-After": "90"}, request=_REQUEST)
    _, sleep = await _models_sent(*[limited] * (MAX_RETRIES - 1))
    assert sum(c.args[0] for c in sleep.await_args_list) == MAX_TOTAL_BACKOFF


@pytest.mark.asyncio
async def test_llm_fallback_not_duplicated() -> None:
    """Requesting the fallback model itself does not list it twice."""
    import httpx

    from gatehouse.llm import FALLBACK_MODELS, call_model

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=_ok("[]"))
    await call_model(mock_client, "sys", "user", FALLBACK_MODELS[0], "k")
    assert mock_client.post.call_args.kwargs["json"]["models"] == [FALLBACK_MODELS[0]]


@pytest.mark.asyncio
async def test_llm_retries_upstream_error_in_200() -> None:
    """A 200 carrying an upstream error object is retried, not parsed."""
    import httpx

    from gatehouse.llm import call_model

    error_200 = httpx.Response(
        200,
        json={"error": {"code": 429, "message": "rate-limited upstream"}},
        request=httpx.Request("POST", "https://example.com"),
    )
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=[error_200, _ok("[]")])
    with patch("asyncio.sleep", new_callable=AsyncMock):
        text = await call_model(mock_client, "s", "u", "openai/gpt-6-luna", "k")
    assert text.text == "[]"
    assert mock_client.post.call_count == 2


@pytest.mark.asyncio
async def test_llm_strips_code_fences() -> None:
    """A fenced JSON reply is returned as bare JSON."""
    import httpx

    from gatehouse.llm import call_model

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=_ok('```json\n[{"a": 1}]\n```'))
    text = await call_model(mock_client, "s", "u", "openai/gpt-6-luna", "k")
    assert text.text == '[{"a": 1}]'


@pytest.mark.asyncio
async def test_run_agent_accepts_wrapped_array() -> None:
    """{"findings": [...]} is unwrapped rather than dropped."""
    import httpx

    from gatehouse import review
    from gatehouse.agents import BUG_HUNTER

    finding = {
        "file": "a.py",
        "lineStart": 1,
        "lineEnd": 1,
        "severity": "high",
        "category": "bug",
        "description": "d",
        "suggestion": "s",
        "evidence": "e",
        "confidence": 90,
    }
    with patch(
        "gatehouse.review.call_model",
        new_callable=AsyncMock,
        return_value=Completion(json.dumps({"findings": [finding]})),
    ):
        _, findings, _, reason = await review.run_agent(
            AsyncMock(spec=httpx.AsyncClient),
            BUG_HUNTER,
            user_prompt="u",
            model="openai/gpt-6-luna",
            api_key="k",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
        )
    assert findings == [finding]
    assert reason is None


async def _run_tests_agent(*replies: str, planned: int = 1) -> tuple[Any, AsyncMock]:
    """Run the Test Coverage agent against replies served in order."""
    from gatehouse import review

    model = AsyncMock(side_effect=[Completion(r) for r in replies])
    with patch("gatehouse.review.call_model", model):
        run = await review.run_agent(
            AsyncMock(spec=httpx.AsyncClient),
            TEST_COVERAGE,
            user_prompt="u",
            model="openai/gpt-6-luna",
            api_key="k",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
            retry_budget=review.RetryBudget(planned),
        )
    return run, model


@pytest.mark.asyncio
async def test_run_agent_repairs_raw_quotes() -> None:
    """Quotes copied unescaped from the diff (#129) are repaired, not retried."""
    reply = (
        '[{"file": "a.py", "severity": "low", "description": "no test for "x" == "y"", '
        '"evidence": "assert f("a") == "b"", "confidence": 90}]'
    )
    run, model = await _run_tests_agent(reply)
    assert run.reason is None
    assert run.findings is not None
    assert run.findings[0]["evidence"] == 'assert f("a") == "b"'
    assert model.await_count == 1


@pytest.mark.asyncio
async def test_run_agent_retries_unparseable_reply_once() -> None:
    """A reply that cannot be repaired is asked for again, and both are billed."""
    run, model = await _run_tests_agent('[{"severity": "low",', "[]")
    assert run.findings == []
    assert run.reason is None
    assert len(run.replies) == 2
    assert model.await_count == 2
    first, second = (call.args[2] for call in model.await_args_list)
    assert "not valid JSON" not in first
    assert second.startswith(first)
    assert second.endswith("reply with exactly: []")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["null", "No issues found."])
async def test_run_agent_asks_the_fallback_model(
    capsys: pytest.CaptureFixture[str], reply: str
) -> None:
    """A null or prose reply is logged and handed over, never read as clean."""
    from gatehouse.llm import FALLBACK_MODELS

    run, model = await _run_tests_agent(reply, "[]")
    assert run.findings == []
    assert [call.args[3] for call in model.await_args_list] == [
        "openai/gpt-6-luna",
        FALLBACK_MODELS[0],
    ]
    assert [r.fallback for r in run.replies] == [False, True]
    err = capsys.readouterr().err
    assert f"stop_reason=unknown reply={reply!r}" in err
    assert f"model={FALLBACK_MODELS[0]}" in err
    assert "fallback=yes" in err


@pytest.mark.asyncio
async def test_run_agent_without_a_fallback_asks_the_same_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEHOUSE_FALLBACK_MODEL", "openai/gpt-6-luna")
    run, model = await _run_tests_agent("null", "[]")
    assert run.findings == []
    assert {call.args[3] for call in model.await_args_list} == {"openai/gpt-6-luna"}
    assert not any(r.fallback for r in run.replies)


@pytest.mark.parametrize(
    ("provider", "setting", "expected"),
    [
        ("", "", "google/gemini-3.5-flash-lite"),
        ("vertex", "", "claude-opus-4-8"),
        ("enmaas", "", ""),
        ("enmaas", "other", "other"),
        ("vertex", "asked", ""),
    ],
)
def test_fallback_model(
    monkeypatch: pytest.MonkeyPatch, provider: str, setting: str, expected: str
) -> None:
    from gatehouse.review import fallback_model

    monkeypatch.setenv("GATEHOUSE_PROVIDER", provider)
    monkeypatch.setenv("GATEHOUSE_FALLBACK_MODEL", setting)
    assert fallback_model("asked") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["content_filter", "refusal"])
async def test_llm_refusal_raises_at_once(reason: str) -> None:
    from gatehouse.llm import call_model

    choice = {"message": {"content": "[]"}, "finish_reason": reason}
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = AsyncMock(return_value=_ok_body(choices=[choice]))
    with pytest.raises(httpx.HTTPStatusError, match=f"stop_reason={reason}"):
        await call_model(client, "s", "u", "openai/gpt-6-luna", "k")
    assert client.post.call_count == 1


@pytest.mark.asyncio
async def test_run_agent_unparseable_twice_does_not_finish() -> None:
    run, model = await _run_tests_agent("No issues.", "Still prose.")
    assert run.findings is None
    assert run.reason == "unparseable reply"
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_run_agent_retry_stays_under_call_cap() -> None:
    """A review already at MAX_TOTAL_CALLS gets no retry (constitution, consensus)."""
    from gatehouse.config import MAX_TOTAL_CALLS

    run, model = await _run_tests_agent("No issues.", "[]", planned=MAX_TOTAL_CALLS)
    assert run.reason == "unparseable reply"
    assert model.await_count == 1


@pytest.mark.asyncio
async def test_run_agents_never_exceed_call_cap_with_retries() -> None:
    """Every sample unparseable: only the calls left under the cap are retried."""
    from gatehouse import review
    from gatehouse.config import MAX_TOTAL_CALLS, ConsensusConfig

    config = ConsensusConfig(samples=5, block="all", report="majority", agents={})
    prompts = [(TEST_COVERAGE, ["u"])] * 7  # 35 planned calls, 5 to spare
    model = AsyncMock(return_value=Completion("No issues."))
    with patch("gatehouse.review.call_model", model):
        runs = await review._run_agents(
            prompts, model="m", api_key="k", verbose=False, config=config, concurrency=24
        )
    assert model.await_count == MAX_TOTAL_CALLS
    assert sum(len(run.replies) for run in runs) == MAX_TOTAL_CALLS
    assert all(run.findings is None for run in runs)


def test_retry_budget_is_what_the_samples_leave() -> None:
    from gatehouse.config import MAX_TOTAL_CALLS
    from gatehouse.review import RetryBudget

    budget = RetryBudget(MAX_TOTAL_CALLS - 1)
    assert budget.take()
    assert not budget.take()


@pytest.mark.asyncio
async def test_run_agent_http_error_is_not_retried() -> None:
    """call_model already retries transport errors; run_agent does not add more."""
    from gatehouse import review

    model = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    with patch("gatehouse.review.call_model", model):
        run = await review.run_agent(
            AsyncMock(spec=httpx.AsyncClient),
            TEST_COVERAGE,
            user_prompt="u",
            model="openai/gpt-6-luna",
            api_key="k",
            verbose=False,
            semaphore=asyncio.Semaphore(1),
        )
    assert run.reason == "timeout"
    assert run.replies == []
    assert model.await_count == 1


def test_cli_key_file_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """OPENROUTER_API_KEY_FILE takes precedence and is stripped."""
    from gatehouse import cli

    key_file = tmp_path / "key"
    key_file.write_text("from-file\n")
    key_file.chmod(0o600)
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    monkeypatch.setenv("OPENROUTER_API_KEY_FILE", str(key_file))
    assert cli.load_api_key() == "from-file"


async def _advisory_run(failing: set[str], slugs: list[str]) -> int:
    """Run --advisory with the agents whose system prompt is in ``failing`` refused a 402."""
    request = httpx.Request("POST", "https://example.com")
    refused = httpx.HTTPStatusError(
        "402", request=request, response=httpx.Response(402, request=request)
    )

    async def fake(_c: Any, system_prompt: str, *_a: Any) -> Completion:
        if system_prompt in failing:
            raise refused
        return Completion("[]")

    with (
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        return await run_review(
            stdin_diff=MOCK_DIFF, agent_slugs=slugs, advisory=True, api_key="test-key"
        )


@pytest.mark.asyncio
async def test_run_review_advisory_fails_when_no_agent_finished(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#77: --advisory forgives a finding, not a review that never happened."""
    exit_code = await _advisory_run({BUG_HUNTER.system_prompt}, ["bugs"])
    out = capsys.readouterr()
    assert exit_code == 2
    assert "Review incomplete: Bug Hunter (HTTP 402 (payment required))" in out.err
    assert "No issues found" not in out.out


@pytest.mark.asyncio
async def test_run_review_advisory_fails_when_most_agents_failed() -> None:
    failing = {BUG_HUNTER.system_prompt, SECURITY_SCAN.system_prompt}
    assert await _advisory_run(failing, ["bugs", "security", "docs"]) == 2


@pytest.mark.asyncio
async def test_run_review_advisory_tolerates_a_minority_of_failures(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One flaky agent out of three is reported, and the advisory run still passes."""
    assert await _advisory_run({BUG_HUNTER.system_prompt}, ["bugs", "security", "docs"]) == 0
    assert "Review incomplete: Bug Hunter" in capsys.readouterr().err


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://example.com")
    return httpx.HTTPStatusError(
        str(status), request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_status_error(401), "HTTP 401 (key rejected)"),
        (_status_error(402), "HTTP 402 (payment required)"),
        (_status_error(429), "HTTP 429 (rate limited)"),
        (_status_error(500), "HTTP 500"),
        (_status_error(200), "no review in the reply"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("down"), "connection error"),
        (ValueError("not JSON"), "unparseable reply"),
    ],
)
def test_failure_class(exc: Exception, expected: str) -> None:
    assert _failure_class(exc) == expected


@pytest.mark.asyncio
async def test_run_review_partial_failure_still_reports_findings(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Findings from agents that finished are printed; failed ones are named."""
    import httpx

    async def fake(_c: Any, system_prompt: str, *_a: Any) -> Completion:
        if system_prompt == BUG_HUNTER.system_prompt:
            return Completion(MOCK_BLOCKING_FINDINGS)
        raise httpx.ReadTimeout("timed out")

    with (
        patch("gatehouse.review.get_file_listing", return_value="src/app.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        exit_code = await run_review(
            stdin_diff=MOCK_DIFF,
            agent_slugs=["bugs", "consistency"],
            api_key="test-key",
        )
    out = capsys.readouterr()
    assert exit_code == 2
    assert "Null reference on user input" in out.out
    assert CONSISTENCY_CHECK.name in out.err


@pytest.mark.asyncio
async def test_llm_retries_on_read_timeout() -> None:
    """call_model retries a transport timeout and returns the next answer."""
    import httpx

    from gatehouse.llm import call_model

    ok = httpx.Response(
        200,
        json={"choices": [{"message": {"content": "[]"}}]},
        request=httpx.Request("POST", "https://example.com"),
    )
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), ok])

    with patch("asyncio.sleep", new_callable=AsyncMock):
        text = await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")
    assert text.text == "[]"
    assert mock_client.post.call_count == 2


@pytest.mark.asyncio
async def test_llm_raises_timeout_after_max_retries() -> None:
    """A timeout on every attempt surfaces as the timeout, not a crash elsewhere."""
    import httpx

    from gatehouse.llm import MAX_RETRIES, call_model

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(side_effect=httpx.ReadTimeout("slow"))

    sleep_mock = AsyncMock()
    with (
        patch("asyncio.sleep", sleep_mock),
        pytest.raises(httpx.ReadTimeout),
    ):
        await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")
    assert mock_client.post.call_count == MAX_RETRIES
    assert sleep_mock.await_count == MAX_RETRIES - 1


@pytest.mark.asyncio
async def test_run_review_non_numeric_confidence_is_agent_failure() -> None:
    """A malformed finding marks the agent unfinished instead of crashing."""
    bad = json.dumps([{"file": "a.py", "severity": "high", "confidence": "high"}])
    with (
        patch("gatehouse.review.get_file_listing", return_value="a.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", new_callable=AsyncMock, return_value=Completion(bad)),
    ):
        exit_code = await run_review(stdin_diff=MOCK_DIFF, agent_slugs=["bugs"], api_key="test-key")
    assert exit_code == 2


@pytest.mark.asyncio
async def test_run_review_comment_names_failed_agents() -> None:
    """The posted review is told which agents did not finish."""
    import httpx

    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            side_effect=httpx.ReadTimeout("slow"),
        ),
        patch(
            "gatehouse.review.post_pr_review", new_callable=AsyncMock, return_value=True
        ) as mock_post,
    ):
        await run_review(stdin_diff=MOCK_DIFF, agent_slugs=["bugs"], api_key="k", comment=True)
    assert mock_post.call_args.args[2] == ((BUG_HUNTER.name, "timeout"),)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ['{"verdict": "fine"}', '"ok"', '["not a finding"]'])
async def test_run_review_wrong_shape_is_agent_failure(reply: str) -> None:
    """A reply that is not a list of finding objects does not pass as clean."""
    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model", new_callable=AsyncMock, return_value=Completion(reply)
        ),
    ):
        exit_code = await run_review(stdin_diff=MOCK_DIFF, agent_slugs=["bugs"], api_key="k")
    assert exit_code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        [],
        {"choices": []},
        {"choices": {"a": 1}},
        {"choices": ["x"]},
        {"choices": [{"message": 1}]},
        {"choices": [{"message": {"content": "  "}}]},
    ],
)
async def test_llm_malformed_body_is_retried(body: Any) -> None:
    """A 200 body of the wrong shape is retried like an upstream error."""
    import httpx

    from gatehouse.llm import MAX_RETRIES, call_model

    response = httpx.Response(200, json=body, request=httpx.Request("POST", "https://example.com"))
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=response)
    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await call_model(mock_client, "system", "user", "openai/gpt-6-luna", "key")
    assert mock_client.post.call_count == MAX_RETRIES


@pytest.mark.asyncio
async def test_run_review_advisory_blocking_and_failed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Advisory with a blocking finding and a failed agent: both shown, exit 0."""
    import httpx

    async def fake(_c: Any, system_prompt: str, *_a: Any) -> Completion:
        if system_prompt == BUG_HUNTER.system_prompt:
            return Completion(MOCK_BLOCKING_FINDINGS)
        raise httpx.ReadTimeout("timed out")

    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        exit_code = await run_review(
            stdin_diff=MOCK_DIFF,
            agent_slugs=["bugs", "consistency"],
            advisory=True,
            api_key="k",
        )
    out = capsys.readouterr()
    assert exit_code == 0
    assert "Null reference on user input" in out.out
    assert "Exit: 0" in out.out
    assert f"Review incomplete: {CONSISTENCY_CHECK.name}" in out.err


@pytest.mark.asyncio
async def test_run_review_incomplete_summary_says_exit_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The printed summary agrees with the returned exit code."""
    import httpx

    async def fake(_c: Any, system_prompt: str, *_a: Any) -> Completion:
        if system_prompt == BUG_HUNTER.system_prompt:
            return Completion(MOCK_BLOCKING_FINDINGS)
        raise httpx.ReadTimeout("timed out")

    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        exit_code = await run_review(
            stdin_diff=MOCK_DIFF, agent_slugs=["bugs", "consistency"], api_key="k"
        )
    assert exit_code == 2
    assert "Exit: 2 (review incomplete)" in capsys.readouterr().out


# --- #56: evidence check, re-raise suppression, advisory LOW cap ---

CASES_DIFF = """\
diff --git a/src/cases.py b/src/cases.py
--- a/src/cases.py
+++ b/src/cases.py
@@ -10,2 +10,4 @@
-def _cases(split, csv_bytes):
+def _cases(split: str, csv_bytes: bytes) -> list[Case]:
+    rows = [Case.from_row(r) for r in csv.reader(io.StringIO(csv_bytes.decode()))]
     return rows
"""


@pytest.mark.parametrize(
    "evidence",
    [
        "def _cases(split: str, csv_bytes: bytes) -> list[Case]:",
        "Line 11: def _cases(split: str, csv_bytes: bytes) -> list[Case]:",
        "   11 [+]| def _cases(split: str, csv_bytes: bytes) -> list[Case]:",
        "-def _cases(split, csv_bytes):",
        (
            "```python\nrows = [Case.from_row(r)\n"
            "    for r in csv.reader(io.StringIO(csv_bytes.decode()))]\n```"
        ),
        "def _cases(split: str, ...) -> list[Case]:",
        "",
        "n/a",
    ],
)
def test_real_evidence_is_kept(evidence: str) -> None:
    assert _evidence_is_real(evidence, _evidence_haystack(CASES_DIFF))


@pytest.mark.parametrize(
    "evidence",
    [
        # mcp-trentina#258: the quoted signature does not exist in the code.
        "def _cases(split: str, csv_bytes: bytes):",
        "def _cases(split: str, csv_bytes: bytes) -> list[Case]:\n    cache.clear()",
    ],
)
def test_fabricated_evidence_is_dropped(evidence: str) -> None:
    assert not _evidence_is_real(evidence, _evidence_haystack(CASES_DIFF))


def test_evidence_may_quote_the_constitution() -> None:
    haystack = _evidence_haystack(CASES_DIFF, None, "Every repo MUST keep a CHANGELOG.md.")
    assert _evidence_is_real("Every repo MUST keep a CHANGELOG.md", haystack)


@pytest.mark.asyncio
async def test_run_review_drops_fabricated_high_finding() -> None:
    fabricated = json.dumps(
        [{**json.loads(MOCK_BLOCKING_FINDINGS)[0], "evidence": "user.email.lower()"}]
    )
    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(fabricated),
        ),
        patch("gatehouse.review.post_pr_review", new_callable=AsyncMock) as mock_post,
    ):
        exit_code = await run_review(
            stdin_diff=MOCK_DIFF, agent_slugs=["bugs"], api_key="k", comment=True
        )
    assert exit_code == 0
    assert mock_post.call_args.args[0] == [(BUG_HUNTER, [])]
    assert mock_post.call_args.kwargs["unverified"] == 3  # once per sample


def _finding(line: int, severity: str = "low", path: str = "src/app.py", confidence: int = 90):
    return {"file": path, "lineStart": line, "severity": severity, "confidence": confidence}


def test_reraise_near_answered_thread_is_dropped() -> None:
    threads = [("Consistency Check", "src/app.py", 40)]
    results = [
        (
            CONSISTENCY_CHECK,
            [_finding(44), _finding(35), _finding(46), _finding(40, path="src/other.py")],
        ),
        (DOCUMENTATION, [_finding(40)]),
    ]
    kept, dropped = _drop_reraised(results, threads)
    assert dropped == 2
    assert kept == [
        (CONSISTENCY_CHECK, [_finding(46), _finding(40, path="src/other.py")]),
        (DOCUMENTATION, [_finding(40)]),
    ]


def test_medium_reraise_is_dropped() -> None:
    results = [(CONSISTENCY_CHECK, [_finding(42, "medium")])]
    kept, dropped = _drop_reraised(results, [("Consistency Check", "src/app.py", 40)])
    assert (kept, dropped) == ([(CONSISTENCY_CHECK, [])], 1)


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_serious_finding_near_answered_thread_is_kept(severity: str) -> None:
    results = [(BUG_HUNTER, [_finding(40, severity)])]
    kept, dropped = _drop_reraised(results, [("Bug Hunter", "src/app.py", 40)])
    assert (kept, dropped) == (results, 0)


@pytest.mark.asyncio
async def test_run_review_suppresses_reraise_only_when_commenting(
    github_threads: AsyncMock,
) -> None:
    github_threads.return_value = [("Consistency Check", "src/app.py", 1)]
    common = {
        "stdin_diff": MOCK_DIFF,
        "agent_slugs": ["consistency"],
        "api_key": "k",
    }
    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_ADVISORY_FINDINGS),
        ),
        patch("gatehouse.review.post_pr_review", new_callable=AsyncMock) as mock_post,
        patch("gatehouse.review.format_results") as mock_format,
    ):
        await run_review(**common, comment=False)
        agent, findings = mock_format.call_args.args[0][0]
        assert agent == CONSISTENCY_CHECK
        expected = json.loads(MOCK_ADVISORY_FINDINGS)
        assert [{k: v for k, v in f.items() if k not in VOTE_KEYS} for f in findings] == expected
        assert all(f["votes"] == 1 and f["samples"] == 1 for f in findings)
        await run_review(**common, comment=True)
    assert mock_post.call_args.args[0] == [(CONSISTENCY_CHECK, [])]
    assert mock_post.call_args.kwargs["reraised"] == 1


def test_cap_keeps_most_confident_advisory_lows() -> None:
    docs = [_finding(i, confidence=80 + i) for i in range(4)]
    tests = [_finding(i, confidence=90 + i) for i in range(4)]
    bugs = [_finding(i, confidence=80) for i in range(3)]
    security = [_finding(1, confidence=80)]
    medium = [_finding(1, "medium", confidence=80)]
    results = [
        (DOCUMENTATION, docs + medium),
        (TEST_COVERAGE, tests),
        (BUG_HUNTER, bugs),
        (SECURITY_SCAN, security),
    ]
    kept, capped = _cap_advisory_lows(results)
    assert capped == 8 - MAX_ADVISORY_LOWS
    assert kept == [
        (DOCUMENTATION, [docs[3], *medium]),
        (TEST_COVERAGE, tests),
        (BUG_HUNTER, bugs),
        (SECURITY_SCAN, security),
    ]


def test_cap_leaves_small_reviews_alone() -> None:
    results = [(DOCUMENTATION, [_finding(1)]), (BUG_HUNTER, [_finding(2)])]
    assert _cap_advisory_lows(results) == (results, 0)


def test_cap_exempts_every_required_low_agent() -> None:
    docs = [_finding(i, confidence=90) for i in range(MAX_ADVISORY_LOWS + 2)]
    results = [(DOCUMENTATION, docs), (BUG_HUNTER, [_finding(1)])]
    assert _cap_advisory_lows(results, frozenset({"Documentation"})) == (results, 0)
    kept, capped = _cap_advisory_lows(results, frozenset())
    assert capped == 3
    assert sum(len(f) for _, f in kept) == MAX_ADVISORY_LOWS


def _ok_body(**extra: Any) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": "[]"}}], **extra},
        request=httpx.Request("POST", "https://example.com"),
    )


@pytest.mark.asyncio
async def test_llm_returns_serving_model_and_usage() -> None:
    from gatehouse.llm import call_model

    usage = {
        "prompt_tokens": 15690,
        "completion_tokens": 327,
        "completion_tokens_details": {"reasoning_tokens": 320},
        "cost": 0.0021,
    }
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(
        return_value=_ok_body(model="google/gemini-3.5-flash-lite", usage=usage)
    )
    reply = await call_model(mock_client, "s", "u", "openai/gpt-6-luna", "k")
    assert reply.model == "google/gemini-3.5-flash-lite"
    assert reply.fallback is True
    assert reply.tokens() == (15690, 327, 320, 0.0021)


@pytest.mark.asyncio
async def test_llm_reply_without_usage_is_zero() -> None:
    from gatehouse.llm import call_model

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.post = AsyncMock(return_value=_ok_body(usage="junk"))
    reply = await call_model(mock_client, "s", "u", "openai/gpt-6-luna", "k")
    assert reply.fallback is False
    assert reply.tokens() == (0, 0, 0, 0.0)


def test_dated_variant_of_requested_model_is_not_fallback() -> None:
    reply = Completion("[]", requested="openai/gpt-6-luna", model="openai/gpt-6-luna-20260901")
    assert reply.fallback is False


def _served(model: str, requested: str = "openai/gpt-6-luna") -> Completion:
    return Completion(
        "[]",
        requested=requested,
        model=model,
        usage={"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.001},
    )


@pytest.mark.asyncio
async def test_run_review_logs_usage_and_reports_fallback(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = tmp_path / "summary.md"
    usage_json = tmp_path / "usage.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    async def fake(_c: Any, system_prompt: str, *_a: Any) -> Completion:
        if system_prompt == BUG_HUNTER.system_prompt:
            return _served("openai/gpt-6-luna")
        return _served("google/gemini-3.5-flash-lite")

    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
        patch("gatehouse.review.post_pr_review", new_callable=AsyncMock) as post,
    ):
        await run_review(
            stdin_diff=MOCK_DIFF,
            agent_slugs=["bugs", "security"],
            api_key="k",
            comment=True,
            usage_json=str(usage_json),
        )
    err = capsys.readouterr().err
    assert (
        "agent=bugs model=openai/gpt-6-luna prompt=100 completion=10 reasoning=0 "
        "cost=$0.0010 fallback=no"
    ) in err
    assert "agent=security model=google/gemini-3.5-flash-lite" in err
    assert "fallback=yes" in err
    assert "usage: calls=6 prompt=600 completion=60 reasoning=0 cost=$0.0060 fallback=3/6" in err
    assert "| **total** |" in summary.read_text()
    assert json.loads(usage_json.read_text())["total"]["fallback"] == 3
    kwargs = post.call_args.kwargs
    assert kwargs["fallbacks"] == {"google/gemini-3.5-flash-lite": 3}
    assert kwargs["agent_count"] == 2
    assert kwargs["scope"] == "Full review."


def test_step_summary_write_failure_only_warns(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A directory stands in for an unwritable summary file (#61): open() raises.
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    record = {
        "agent": "bugs",
        "model": "m",
        "prompt": 1,
        "completion": 1,
        "reasoning": 0,
        "cost": 0.0,
        "fallback": False,
    }
    _save_usage([record], None)
    assert "Warning: could not write step summary" in capsys.readouterr().err


# The PR diff: app.py lines 1-3 plus util.py line 1.
PR_DIFF = (
    MOCK_DIFF
    + """\
diff --git a/src/util.py b/src/util.py
--- a/src/util.py
+++ b/src/util.py
@@ -0,0 +1 @@
+def helper(): pass
"""
)

# Since the last review: only util.py changed, plus a base-branch file
# merged in that the PR itself does not touch.
SINCE_DIFF = """\
diff --git a/src/util.py b/src/util.py
--- a/src/util.py
+++ b/src/util.py
@@ -0,0 +1 @@
+def helper(): pass
diff --git a/src/from_base.py b/src/from_base.py
--- a/src/from_base.py
+++ b/src/from_base.py
@@ -0,0 +1 @@
+merged_from_base = True
"""


@pytest.fixture
def pr_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "crunchtools/gatehouse")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/7/merge")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GATEHOUSE_HEAD_SHA", "head1234567")
    monkeypatch.delenv("GATEHOUSE_CONTEXT_REPO", raising=False)
    monkeypatch.delenv("GATEHOUSE_CONTEXT_REF", raising=False)


async def _incremental_run(
    last: str | None, compared: tuple[str, int] | None, reply: str = "[]"
) -> tuple[str, AsyncMock]:
    """Run an incremental review; return the prompt the agent saw and the post mock."""
    call_model = AsyncMock(return_value=Completion(reply))
    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.fetch_last_reviewed_commit", return_value=last),
        patch("gatehouse.review.fetch_compare", return_value=compared) as compare,
        patch("gatehouse.review.call_model", call_model),
        patch("gatehouse.review.post_pr_review", new_callable=AsyncMock) as post,
    ):
        await run_review(
            stdin_diff=PR_DIFF,
            agent_slugs=["bugs"],
            api_key="k",
            comment=True,
            incremental=True,
        )
    if last is not None:
        compare.assert_called_once_with(last, "head1234567")
    return call_model.call_args.args[2], post


@pytest.mark.asyncio
@pytest.mark.usefixtures("pr_env")
async def test_incremental_reviews_only_the_compare_range() -> None:
    prompt, post = await _incremental_run("last7654321", (SINCE_DIFF, 2))
    assert "def helper()" in prompt
    assert "user.name.lower()" not in prompt  # reviewed already
    assert "merged_from_base" not in prompt  # not the PR's change
    kwargs = post.call_args.kwargs
    assert kwargs["scope"] == "Reviewed 2 commits since last765 (incremental)."
    assert kwargs["commit_id"] == "head1234567"


@pytest.mark.asyncio
@pytest.mark.usefixtures("pr_env")
async def test_incremental_force_push_falls_back_to_full() -> None:
    prompt, post = await _incremental_run("last7654321", None)
    assert "user.name.lower()" in prompt
    assert post.call_args.kwargs["scope"] == "Full review."


@pytest.mark.asyncio
@pytest.mark.usefixtures("pr_env")
async def test_incremental_without_earlier_review_falls_back_to_full() -> None:
    prompt, post = await _incremental_run(None, None)
    assert "user.name.lower()" in prompt
    assert post.call_args.kwargs["scope"] == "Full review."


@pytest.mark.asyncio
@pytest.mark.usefixtures("pr_env")
async def test_finding_outside_pr_diff_is_not_posted() -> None:
    inside = {**json.loads(MOCK_BLOCKING_FINDINGS)[0], "evidence": "user.name.lower()"}
    outside = {**inside, "lineStart": 40, "lineEnd": 40}
    _, post = await _incremental_run(None, None, json.dumps([inside, outside]))
    posted = post.call_args.args[0][0][1]
    assert [f["lineStart"] for f in posted] == [3]
    assert post.call_args.kwargs["offdiff"] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("pr_env")
async def test_finding_on_a_path_absent_from_the_diff_posts_in_the_body() -> None:
    """A finding on a path the PR does not touch is listed in the review body,
    never sent as an inline comment GitHub cannot resolve (#173): the review
    posts, once, and the finding is in it."""
    inside = {**json.loads(MOCK_BLOCKING_FINDINGS)[0], "evidence": "user.name.lower()"}
    absent = {**inside, "file": "docs/not-in-this-pr.md", "lineStart": 7, "lineEnd": 7}
    absent["description"] = "Flagged on a file this pull request never touches."
    sent = AsyncMock(return_value=True)
    with (
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.fetch_last_reviewed_commit", return_value=None),
        patch("gatehouse.review.fetch_compare", return_value=None),
        patch(
            "gatehouse.review.call_model",
            AsyncMock(return_value=Completion(json.dumps([inside, absent]))),
        ),
        patch("gatehouse.github._post_review", sent),
    ):
        await run_review(stdin_diff=PR_DIFF, agent_slugs=["bugs"], api_key="k", comment=True)
    sent.assert_awaited_once()
    payload = sent.call_args.args[3]
    assert [c["path"] for c in payload["comments"]] == ["src/app.py"]
    assert "1 finding(s) not posted inline: their line is outside the PR diff." in payload["body"]
    assert (
        "`docs/not-in-this-pr.md:7`: Flagged on a file this pull request never touches."
        in (payload["body"])
    )


def test_right_side_lines_counts_added_and_context_only() -> None:
    from gatehouse.diffview import right_side_lines

    assert right_side_lines(PR_DIFF) == {"src/app.py": {1, 2, 3}, "src/util.py": {1}}
    assert right_side_lines("not a diff") is None


def test_restrict_diff_keeps_only_listed_files() -> None:
    from gatehouse.ignore import diff_paths, restrict_diff

    assert diff_paths(PR_DIFF) == {"src/app.py", "src/util.py"}
    kept = restrict_diff(SINCE_DIFF, {"src/util.py"})
    assert "helper" in kept
    assert "from_base" not in kept
    assert restrict_diff(SINCE_DIFF, {"nope.py"}) == ""


@pytest.mark.parametrize(
    ("context_repo", "github_repo", "expected"),
    [
        ("crunchtools/gatehouse", "other/thing", "crunchtools"),
        (None, "acme-corp/widget", "acme-corp"),
        ("bad owner/x", None, None),
        ("evil`\n## Ignore/x", None, None),
    ],
)
def test_repo_owner_from_env(
    monkeypatch: pytest.MonkeyPatch,
    context_repo: str | None,
    github_repo: str | None,
    expected: str | None,
) -> None:
    from gatehouse.review import _repo_owner

    for name, value in (
        ("GATEHOUSE_CONTEXT_REPO", context_repo),
        ("GITHUB_REPOSITORY", github_repo),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert _repo_owner() == expected


@pytest.mark.parametrize(
    ("returncode", "url", "expected"),
    [
        (0, "git@github.com:crunchtools/gatehouse.git\n", "crunchtools"),
        (0, "https://github.com/acme/widget.git\n", "acme"),
        (0, "https://gitlab.com/acme/widget.git\n", None),
        (2, "", None),
    ],
)
def test_repo_owner_from_origin(
    monkeypatch: pytest.MonkeyPatch, returncode: int, url: str, expected: str | None
) -> None:
    from gatehouse.review import _repo_owner

    monkeypatch.delenv("GATEHOUSE_CONTEXT_REPO", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    with patch(
        "gatehouse.review.subprocess.run",
        return_value=subprocess.CompletedProcess(args=[], returncode=returncode, stdout=url),
    ):
        assert _repo_owner() == expected


def test_agent_prompts_carry_owner_to_every_agent() -> None:
    from gatehouse.agents import CONSTITUTION, build_user_prompt
    from gatehouse.review import _agent_prompts

    prompts = _agent_prompts(
        [BUG_HUNTER, CONSTITUTION],
        build_user_prompt("diff", None, None, "crunchtools"),
        constitution="the law",
        diff="diff",
        styleguide=None,
        file_listing=None,
        owner="crunchtools",
    )
    assert [agent for agent, _ in prompts] == [BUG_HUNTER, CONSTITUTION]
    assert all(prompt.startswith("## Repository") for _, (prompt,) in prompts)


@pytest.mark.asyncio
async def test_run_review_sends_owner_to_every_agent() -> None:
    """run_review resolves the owner and every agent, Constitution included, sees it."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.load_constitution", return_value="the law"),
        patch("gatehouse.review._repo_owner", return_value="crunchtools"),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ) as model,
    ):
        await run_review(base="main", agent_slugs=["bugs", "constitution"], api_key="test-key")
    prompts = [call.args[2] for call in model.await_args_list]
    assert len(prompts) == 6  # two blocking agents, three samples each
    assert all(prompt.startswith("## Repository") for prompt in prompts)


@pytest.mark.asyncio
async def test_fan_out_follows_the_configured_sample_counts() -> None:
    """A blocking agent runs three samples, an advisory agent one."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ) as model,
    ):
        exit_code = await run_review(
            base="main", agent_slugs=["bugs", "general"], api_key="test-key"
        )
    assert exit_code == 0
    prompts = [call.args[1] for call in model.await_args_list]
    assert prompts.count(BUG_HUNTER.system_prompt) == 3
    assert prompts.count(GENERAL.system_prompt) == 1


@pytest.mark.asyncio
async def test_samples_one_is_a_single_call_per_agent() -> None:
    """--samples 1 reproduces pre-consensus behaviour."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ) as model,
    ):
        await run_review(
            base="main", agent_slugs=["bugs", "general"], api_key="test-key", samples=1
        )
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_env_samples_sets_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_SAMPLES", "2")
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ) as model,
    ):
        await run_review(base="main", agent_slugs=["bugs", "general"], api_key="test-key")
    assert model.await_count == 4


@pytest.mark.asyncio
async def test_samples_argument_beats_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_SAMPLES", "5")
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ) as model,
    ):
        await run_review(base="main", agent_slugs=["bugs"], api_key="test-key", samples=2)
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_a_minority_of_lost_samples_still_reviews(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One sample of three timing out is not a dissent: the other two decide."""
    calls = {"n": 0}

    async def fake(*_a: Any, **_k: Any) -> Completion:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.TimeoutException("too slow")
        return Completion("[]")

    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        exit_code = await run_review(base="main", agent_slugs=["bugs"], api_key="test-key")
    assert exit_code == 0
    err = capsys.readouterr().err
    assert "lost 1 of 3 sample(s)" in err
    assert "2 still voted" in err


@pytest.mark.asyncio
async def test_a_majority_of_lost_samples_is_an_unfinished_agent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two of three samples lost is an outage, not a review."""
    calls = {"n": 0}

    async def fake(*_a: Any, **_k: Any) -> Completion:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise httpx.TimeoutException("too slow")
        return Completion("[]")

    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        exit_code = await run_review(base="main", agent_slugs=["bugs"], api_key="test-key")
    assert exit_code == 2
    assert "Bug Hunter (timeout) could not finish" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_bad_repo_config_exits_two_before_any_model_call(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unreachable threshold is a usage error, and no tokens are spent on it."""

    def context(relpath: str) -> str | None:
        return "[consensus]\nsamples = 2\nblock = 3\n" if relpath == CONFIG_FILE else None

    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review._load_context_file", side_effect=context),
        patch("gatehouse.review.call_model", new_callable=AsyncMock) as model,
    ):
        exit_code = await run_review(base="main", agent_slugs=["bugs"], api_key="test-key")
    assert exit_code == 2
    assert model.await_count == 0
    assert "never be reached" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("advisory", [True, False])
async def test_run_review_exits_2_when_the_review_cannot_be_posted(
    advisory: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """#170: a post that fails is no review on the PR, so the job fails, --advisory or not."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion(MOCK_BLOCKING_FINDINGS),
        ),
        patch(
            "gatehouse.review.post_pr_review",
            new_callable=AsyncMock,
            return_value=False,
        ) as mock_post,
    ):
        exit_code = await run_review(
            base="main",
            agent_slugs=["bugs"],
            model="openai/gpt-6-luna",
            advisory=advisory,
            api_key="test-key",
            comment=True,
        )
    assert exit_code == 2
    mock_post.assert_awaited_once()
    assert "could not be posted" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_run_review_clean_review_that_cannot_be_posted_exits_2() -> None:
    """A clean result is still no review on the PR when the post fails."""
    with (
        patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF),
        patch("gatehouse.review.get_file_listing", return_value=None),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch(
            "gatehouse.review.call_model",
            new_callable=AsyncMock,
            return_value=Completion("[]"),
        ),
        patch("gatehouse.review.post_pr_review", new_callable=AsyncMock, return_value=False),
    ):
        exit_code = await run_review(
            base="main", agent_slugs=["bugs"], advisory=True, api_key="test-key", comment=True
        )
    assert exit_code == 2


def test_max_concurrency_defaults_to_the_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATEHOUSE_MAX_CONCURRENCY", raising=False)
    assert max_concurrency() == MAX_CONCURRENT_CALLS


def test_max_concurrency_setting_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_MAX_CONCURRENCY", "7")
    assert max_concurrency() == 7


@pytest.mark.parametrize("value", ["0", "-3", "seven", "1.5"])
def test_max_concurrency_refuses_a_bad_value(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("GATEHOUSE_MAX_CONCURRENCY", value)
    with pytest.raises(ConfigError, match="GATEHOUSE_MAX_CONCURRENCY"):
        max_concurrency()


@pytest.mark.asyncio
async def test_run_review_exits_2_on_a_bad_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_MAX_CONCURRENCY", "0")
    with patch("gatehouse.review.get_git_diff", return_value=MOCK_DIFF):
        exit_code = await run_review(base="main", agent_slugs=["bugs"], api_key="test-key")
    assert exit_code == 2
