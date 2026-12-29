"""Shared fixtures."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _no_user_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the CLI from loading the developer's own gatehouse.env.

    A seat whose env file sets GATEHOUSE_LLM_BASE_URL would otherwise leak it
    into every test that runs after the first CLI test.
    """
    monkeypatch.setattr("gatehouse.cli.ENV_FILE", tmp_path / "gatehouse.env")


@pytest.fixture(autouse=True)
def _no_repo_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run each test outside the checkout, so this repo's own ledger stays out.

    A local review reads gatehouse-findings.toml from the working directory;
    from the repository root, every entry judged here was a finding the
    review tests did not expect.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _openrouter_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a seat's own environment from switching the tests off OpenRouter."""
    monkeypatch.delenv("GATEHOUSE_PROVIDER", raising=False)
    monkeypatch.delenv("GATEHOUSE_MODEL", raising=False)
    monkeypatch.delenv("GATEHOUSE_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("GATEHOUSE_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("ANTHROPIC_VERTEX_PROJECT_ID", raising=False)
    monkeypatch.delenv("CLOUD_ML_REGION", raising=False)
    monkeypatch.delenv("ENMAAS_API_KEY", raising=False)
    monkeypatch.delenv("ENMAAS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("ENMAAS_BASE_URL", raising=False)


@pytest.fixture(autouse=True)
def _no_real_enmaas_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never read a seat's real ~/.config/enmaas/api-key during the tests.

    The default key file exists on an EnMaaS seat, so without this a test that
    selects EnMaaS would read (and could print) the live key. A test that means
    to exercise the default file points this at its own fixture.
    """
    monkeypatch.setattr("gatehouse.enmaas.DEFAULT_KEY_FILE", tmp_path / "no-enmaas-key")
