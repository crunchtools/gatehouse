"""CLI argument handling (run_review mocked)."""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gatehouse.agents import AGENT_BY_SLUG, ALL_AGENTS
from gatehouse.cli import main
from gatehouse.review import REQUIRED_LOW_AGENTS


def _required_low(monkeypatch: pytest.MonkeyPatch, *argv: str) -> frozenset[str]:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr("sys.argv", ["gatehouse", *argv])
    review = AsyncMock(return_value=0)
    with patch("gatehouse.cli.run_review", review), pytest.raises(SystemExit):
        main()
    return review.call_args.kwargs["required_low_agents"]


def test_required_low_agents_defaults_to_bugs_and_security(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _required_low(monkeypatch) == REQUIRED_LOW_AGENTS


def test_required_low_agents_parses_names(monkeypatch: pytest.MonkeyPatch) -> None:
    got = _required_low(monkeypatch, "--required-low-agents", " Bug Hunter, Test Coverage ,,")
    assert got == frozenset({"Bug Hunter", "Test Coverage"})
    assert _required_low(monkeypatch, "--required-low-agents", "") == frozenset()


def test_incremental_and_usage_json_are_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr("sys.argv", ["gatehouse", "--incremental", "--usage-json", "usage.json"])
    review = AsyncMock(return_value=0)
    with patch("gatehouse.cli.run_review", review), pytest.raises(SystemExit):
        main()
    assert review.call_args.kwargs["incremental"] is True
    assert review.call_args.kwargs["usage_json"] == "usage.json"


def test_samples_flag_reaches_run_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented --samples option must actually be forwarded."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--samples", "2"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 0
    assert review.call_args.kwargs["samples"] == 2


def test_report_votes_flag_reaches_run_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented --report-votes option must actually be forwarded."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--report-votes", "1"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 0
    assert review.call_args.kwargs["report_votes"] == 1


def test_no_report_votes_flag_leaves_the_threshold_to_the_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit),
    ):
        main()
    assert review.call_args.kwargs["report_votes"] is None


def test_no_samples_flag_leaves_the_count_to_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["gatehouse"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit),
    ):
        main()
    assert review.call_args.kwargs["samples"] is None


def _model_passed(monkeypatch: pytest.MonkeyPatch, *argv: str) -> str:
    """The model run_review is called with, for the environment already set up."""
    monkeypatch.setattr(sys, "argv", ["gatehouse", *argv])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock, return_value=0) as review,
        pytest.raises(SystemExit),
    ):
        main()
    return review.call_args.kwargs["model"]


def _on_vertex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "vertex")
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "p")
    stand_in = "ya29.x"
    credentials = MagicMock(valid=True, token=stand_in)
    monkeypatch.setattr("google.auth.default", MagicMock(return_value=(credentials, "p")))


def test_gatehouse_model_wins_over_the_openrouter_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("GATEHOUSE_MODEL", "openai/gpt-6-sol")
    assert _model_passed(monkeypatch) == "openai/gpt-6-sol"


def test_model_flag_wins_over_gatehouse_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("GATEHOUSE_MODEL", "openai/gpt-6-sol")
    assert _model_passed(monkeypatch, "--model", "openai/gpt-6-luna") == "openai/gpt-6-luna"


def test_gatehouse_model_wins_over_the_enmaas_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEHOUSE_PROVIDER", "enmaas")
    monkeypatch.setenv("ENMAAS_API_KEY", "k")
    monkeypatch.setenv("GATEHOUSE_MODEL", "gpt-6.3-astra")
    assert _model_passed(monkeypatch) == "gpt-6.3-astra"


def test_gatehouse_model_wins_over_the_vertex_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_vertex(monkeypatch)
    monkeypatch.setenv("GATEHOUSE_MODEL", "claude-opus-5-5")
    assert _model_passed(monkeypatch) == "claude-opus-5-5"


@pytest.mark.parametrize("provider", ["", "vertex", "enmaas"])
def test_print_criteria_needs_no_key_or_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], provider: str
) -> None:
    """On every provider it prints and returns before credentials, git or a model."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    monkeypatch.setenv("GATEHOUSE_PROVIDER", provider)
    monkeypatch.setattr("socket.socket", MagicMock(side_effect=AssertionError("network used")))
    monkeypatch.setattr("subprocess.run", MagicMock(side_effect=AssertionError("command run")))
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--print-criteria"])
    with patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review:
        main()
    review.assert_not_called()
    printed = capsys.readouterr().out
    for agent in ALL_AGENTS:
        assert agent.criteria in printed


def test_print_criteria_leaves_out_how_findings_are_counted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--print-criteria"])
    main()
    printed = capsys.readouterr().out.lower()
    for word in ("vote", "sample", "threshold", "confidence", "json", "gpt", "claude-", "gemini"):
        assert word not in printed
    assert "you are the" not in printed


def test_print_criteria_honours_agents(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--print-criteria", "--agents", "docs"])
    main()
    printed = capsys.readouterr().out
    assert "## Documentation (docs)" in printed
    assert "## Bug Hunter" not in printed


def test_print_criteria_refuses_an_unknown_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--print-criteria", "--agents", "nope"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 2
    assert "Unknown agent: 'nope'" in capsys.readouterr().err


def test_help_lists_every_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    printed = " ".join(capsys.readouterr().out.split())
    assert f"(default: all): {', '.join(AGENT_BY_SLUG)} --model" in printed


def test_unknown_agent_is_refused_before_credentials_or_a_review(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(sys, "argv", ["gatehouse", "--agents", "bugs,buggs"])
    with (
        patch("gatehouse.cli.run_review", new_callable=AsyncMock) as review,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    review.assert_not_called()
    assert capsys.readouterr().err == (
        f"Error: Unknown agent: 'buggs'. Valid: {', '.join(AGENT_BY_SLUG)}\n"
    )
