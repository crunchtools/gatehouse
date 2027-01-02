"""CLI entry point for gatehouse."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

from gatehouse import enmaas, vertex
from gatehouse.agents import AGENT_BY_SLUG, get_agents, render_criteria
from gatehouse.llm import DEFAULT_MODEL, llm_url
from gatehouse.review import REQUIRED_LOW_AGENTS, fallback_model, run_review

ENV_FILE = Path.home() / ".config" / "mcp-env" / "gatehouse.env"
# The model, like the provider, is a runtime setting: --model wins, then
# GATEHOUSE_MODEL (env or env file), then each provider's code default. So a
# model change needs no Gatehouse release.
MODEL_ENV = "GATEHOUSE_MODEL"


def pick_model(flag: str | None, default: str) -> str:
    """The model to use: the --model flag, then GATEHOUSE_MODEL, then the default."""
    return flag or os.environ.get(MODEL_ENV, "").strip() or default


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE pairs from an env file into os.environ.

    Existing environment variables take precedence (are not overwritten).
    Keys must match the POSIX portable character set ([A-Za-z_][A-Za-z0-9_]*);
    invalid keys are silently skipped.
    """
    if not path.is_file():
        return
    for raw_line in path.read_text().splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if key not in os.environ:
            os.environ[key] = value


def load_api_key() -> str:
    """Return the OpenRouter key; OPENROUTER_API_KEY_FILE wins over the variable.

    Warns (does not fail) when the key file is readable by group or others.
    """
    key_file = os.environ.get("OPENROUTER_API_KEY_FILE")
    if key_file:
        path = Path(key_file)
        if path.stat().st_mode & 0o077:
            print(
                f"Warning: {path} is readable by group or others; chmod 600 it",
                file=sys.stderr,
            )
        return path.read_text().strip()
    return os.environ.get("OPENROUTER_API_KEY", "")


def openrouter_key() -> str:
    """The OpenRouter key, after checking GATEHOUSE_LLM_BASE_URL.

    Raises ValueError, saying what to set, when there is no key to use.
    """
    try:
        api_key = load_api_key()
    except OSError as exc:
        # A key file that vanished or is unreadable is a gate that could not
        # run, not a crash: exit 2 like a missing key.
        raise ValueError(
            f"cannot read OPENROUTER_API_KEY_FILE ({exc.strerror}): {exc.filename}"
        ) from None
    if not api_key:
        lines = [
            "OPENROUTER_API_KEY not set",
            f"  Set it (or OPENROUTER_API_KEY_FILE) in the environment or in {ENV_FILE}",
        ]
        if os.environ.get("GEMINI_API_KEY"):
            lines.append(
                "  GEMINI_API_KEY is no longer used: gatehouse calls OpenRouter since 0.9.0"
            )
        raise ValueError("\n".join(lines))
    llm_url()
    return api_key


def main() -> None:
    """Main entry point."""
    load_env_file(ENV_FILE)

    parser = argparse.ArgumentParser(
        prog="gatehouse",
        description="Local AI code review using concurrent LLM agents",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Review staged changes only",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read diff from stdin instead of running git diff",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Base branch to diff against (default: auto-detect)",
    )
    parser.add_argument(
        "--agents",
        type=str,
        default=None,
        help=f"Comma-separated agent slugs (default: all): {', '.join(AGENT_BY_SLUG)}",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"Model slug, overriding GATEHOUSE_MODEL and the provider default: "
        f"OpenRouter {DEFAULT_MODEL}, with GATEHOUSE_PROVIDER=vertex a Vertex Claude "
        f"model ({vertex.DEFAULT_MODEL}), with =enmaas an EnMaaS model ({enmaas.DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--constitution",
        type=str,
        default=None,
        help="Path to constitution file (default: auto-discover)",
    )
    parser.add_argument(
        "--required-low-agents",
        type=str,
        default=",".join(sorted(REQUIRED_LOW_AGENTS)),
        help="Comma-separated agent names whose LOW findings are never capped "
        "(default: %(default)s); match triage's required_low_agents",
    )
    parser.add_argument(
        "--advisory",
        action="store_true",
        help="Advisory mode: never exit non-zero",
    )
    parser.add_argument(
        "--comment",
        action="store_true",
        help="Post findings as GitHub PR review comments (requires gh CLI)",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="With --comment on a PR, review only commits since the last complete "
        "Gatehouse review (needs GATEHOUSE_HEAD_SHA); falls back to the whole PR",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=None,
        metavar="N",
        help="How many times each agent reviews the diff; votes are tallied across "
        "them (default: from gatehouse.toml, else 3 for blocking agents and 1 for "
        "advisory ones). 1 is the pre-0.21.0 single-sample gate. Overrides "
        "GATEHOUSE_SAMPLES and the config file",
    )
    parser.add_argument(
        "--report-votes",
        type=int,
        default=None,
        metavar="N",
        help="How many votes a finding needs to be shown. 1 reports every "
        "finding a single sample saw, with its vote count. Highest precedence "
        "first: this flag, GATEHOUSE_REPORT_VOTES, 1 under --verbose, "
        "gatehouse.toml, then a majority of the agent's samples. Where an "
        "agent runs fewer samples than this, it clamps to that agent's count. "
        "It never changes the verdict: a finding with the votes to block is "
        "shown either way",
    )
    parser.add_argument(
        "--usage-json",
        metavar="PATH",
        default=None,
        help="Write per-agent model and token usage to PATH as JSON",
    )
    parser.add_argument(
        "--consensus-json",
        metavar="PATH",
        default=None,
        help="Write one record per reported finding to PATH as JSON: its identity, "
        "votes, thresholds and whether it blocked",
    )
    parser.add_argument(
        "--print-criteria",
        action="store_true",
        help="Print what each agent reviews and rejects, then exit: no review, API key "
        "or network. --agents limits it; other options are ignored",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show raw API responses on stderr",
    )
    args = parser.parse_args()
    agent_slugs: list[str] | None = args.agents.split(",") if args.agents else None

    # Checked before credentials or the diff are read, so a misspelled name is
    # reported even when there is nothing to review.
    try:
        agents = get_agents(agent_slugs)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.print_criteria:
        print(render_criteria(agents))
        return

    # Vertex is checked as far as a first token before any agent runs: a
    # review that cannot authenticate is a gate that could not run.
    try:
        vertex.check_provider()
        if vertex.enabled():
            api_key, model = "", pick_model(args.model, vertex.DEFAULT_MODEL)
            vertex.target().url(model)
            vertex.target().url(fallback_model(model) or model)
            vertex.token().fresh()
        elif enmaas.enabled():
            api_key, model = enmaas.api_key(), pick_model(args.model, enmaas.DEFAULT_MODEL)
            enmaas.api_url()
        else:
            api_key, model = openrouter_key(), pick_model(args.model, DEFAULT_MODEL)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)

    stdin_diff: str | None = None
    if args.stdin:
        stdin_diff = sys.stdin.read()

    exit_code = asyncio.run(
        run_review(
            base=args.base,
            staged=args.staged,
            stdin_diff=stdin_diff,
            agent_slugs=agent_slugs,
            model=model,
            advisory=args.advisory,
            verbose=args.verbose,
            api_key=api_key,
            constitution_path=args.constitution,
            comment=args.comment,
            incremental=args.incremental,
            usage_json=args.usage_json,
            samples=args.samples,
            report_votes=args.report_votes,
            consensus_json=args.consensus_json,
            required_low_agents=frozenset(
                name.strip() for name in args.required_low_agents.split(",") if name.strip()
            ),
        )
    )
    sys.exit(exit_code)
