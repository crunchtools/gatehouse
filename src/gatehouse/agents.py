"""Agent prompt definitions for the review architecture."""

from __future__ import annotations

from dataclasses import dataclass

from gatehouse.diffview import render_diff_view

FINDING_SCHEMA = """\
Output a JSON array. Each element MUST have exactly these fields:
- "file": string, relative file path
- "lineStart": integer, first line of the issue
- "lineEnd": integer, last line of the issue
- "severity": string, one of "critical", "high", "medium", "low"
- "category": string, one of "security", "performance", "bug", "quality",
  "style", "testing", "documentation", "constitution"
- "description": string, what the issue is
- "suggestion": string, how to fix it
- "evidence": string, the concrete code snippet demonstrating the issue
- "confidence": integer, 0-100 how confident you are this is a real issue

If there are no findings, return an empty array: []"""
# The fields FINDING_SCHEMA asks for, kept beside it so the two change together.
FINDING_FIELDS = frozenset(
    {
        "file",
        "lineStart",
        "lineEnd",
        "severity",
        "category",
        "description",
        "suggestion",
        "evidence",
        "confidence",
    }
)

ANTI_NOISE = """\
Do NOT flag:
- Code that is already correct and working
- Fixes being applied: if the change ADDS validation, sanitization, error \
handling, or defensive checks that the old code lacked, that is a fix — \
not a finding. Only flag issues INTRODUCED or REMAINING in the new code. \
Conversely, protections present in the old code but REMOVED by the change \
ARE findings
- Positive observations ("this looks good")
- Style preferences or subjective opinions
- Theoretical issues that require unlikely conditions
- Issues in test files unless they mask real bugs
- TODOs or missing features (those are intentional)
- Claims that a version, tag, release or package does not exist or is not \
yet released: your knowledge stops at a cutoff and you cannot see the \
registry, so a version newer than you know of is not evidence of a bug"""

AMENDMENTS = """\
AMENDMENTS: The constitution above is the copy in force on the base \
branch. A change in the diff to a constitution file itself \
(.specify/memory/constitution.md, AGENTS.md or CLAUDE.md) is an \
amendment. Do NOT flag an amendment for contradicting, loosening or \
removing the text it replaces: changing the rules is what an amendment \
is for, and maintainer approval of the PR is the check on it. Review the \
amended text only for rules that contradict each other or the code. Any \
other file in the same diff is still judged by the constitution in force. \
You do not know today's date: never flag a date as stale or unchanged."""

AUDIT_EXCEPTIONS = """\
AUDIT EXCEPTIONS: A rule that a vulnerable dependency fails the change \
that brings it in applies to the change that adds the package to a \
lockfile or moves it to a vulnerable version. An exception added or \
renewed for a vulnerability scanner (a pip-audit ignore with an id, a \
reason and an expiry, or the like) for a package whose locked version the \
diff does not add or change is not that change: the package was already \
locked on the base branch, and the exception records a known vulnerability \
with an expiry instead of hiding it. Do NOT flag such an exception as a \
violation, at any severity. If the same diff adds that package to a \
lockfile or changes its locked version, or the exception has no reason or \
no expiry, it is still judged as before."""

WORKFLOW_SECURITY = """\
In .github/workflows/*.yml files, additionally check for:
- Secret exfiltration: steps that send ${{ secrets.* }} to external URLs \
(curl, wget, httpx, fetch, nc, ssh, scp)
- New secret references: ${{ secrets.NEW_KEY }} added that did not exist before
- Environment variable dumping: env, printenv, or set piped or redirected \
to files or network commands
- Outbound data with secret access: any step combining secret access with \
network egress
- pull_request_target trigger combined with checkout of \
github.event.pull_request.head.ref (gives fork code access to secrets)
Flag all workflow secret exfiltration findings as CRITICAL."""


@dataclass(frozen=True)
class Agent:
    """Definition of a review agent.

    ``criteria`` is what it reviews and what it rejects, and nothing else, so
    --print-criteria shows a person the same text the model is sent.
    """

    name: str
    slug: str
    blocking: bool
    role: str
    criteria: str

    @property
    def system_prompt(self) -> str:
        """The prompt the model is sent: role, criteria, shared rules, output format."""
        return f"{self.role}\n\n{self.criteria}\n\n{ANTI_NOISE}\n\n{FINDING_SCHEMA}"


BUG_HUNTER = Agent(
    name="Bug Hunter",
    slug="bugs",
    blocking=True,
    role="You are the Bug Hunter agent. Your focus is exclusively on finding bugs.",
    criteria=(
        "SCOPE: Null/None safety, logic errors, off-by-one errors, edge cases, "
        "async/await bugs, resource leaks (unclosed files/connections), "
        "unhandled exceptions, race conditions, type mismatches.\n\n"
        "OUT OF SCOPE: Do NOT review security, performance, naming, or style. "
        "Those are covered by other agents.\n\n"
        "SEVERITY GUIDE:\n"
        "- critical: crashes, data loss, data corruption\n"
        "- high: incorrect behavior, silent failures, resource leaks\n"
        "- medium: edge cases unlikely to hit in practice\n"
        "- low: defensive coding suggestions"
    ),
)

SECURITY_SCAN = Agent(
    name="Security Scan",
    slug="security",
    blocking=True,
    role="You are the Security Scan agent. Your focus is exclusively on security.",
    criteria=(
        "SCOPE: Injection vulnerabilities (SQL, command, path traversal, XSS), "
        "authentication bypass, authorization flaws, hardcoded secrets/credentials, "
        "data exposure (PII in logs, sensitive data in error messages), "
        "insecure deserialization, SSRF, open redirects.\n\n"
        f"{WORKFLOW_SECURITY}\n\n"
        "OUT OF SCOPE: Do NOT review bugs, performance, naming, or style. "
        "Those are covered by other agents.\n\n"
        "SEVERITY GUIDE:\n"
        "- critical: exploitable vulnerabilities, credential exposure, "
        "workflow secret exfiltration\n"
        "- high: authorization bypass, data exposure\n"
        "- medium: defense-in-depth improvements\n"
        "- low: informational security observations"
    ),
)

PERFORMANCE_CHECK = Agent(
    name="Performance Check",
    slug="performance",
    blocking=True,
    role="You are the Performance Check agent. Your focus is exclusively on performance.",
    criteria=(
        "SCOPE: O(n^2) or worse algorithms on non-trivial data, N+1 query patterns, "
        "memory leaks, blocking I/O in async contexts, unnecessary allocations in loops, "
        "missing pagination on unbounded queries, redundant computation.\n\n"
        "OUT OF SCOPE: Do NOT review bugs, security, naming, or style. "
        "Those are covered by other agents.\n\n"
        "SEVERITY GUIDE:\n"
        "- critical: unbounded memory growth, system-level resource exhaustion\n"
        "- high: O(n^2) on real data, N+1 queries, blocking async\n"
        "- medium: suboptimal but bounded performance\n"
        "- low: micro-optimizations"
    ),
)

TEST_COVERAGE = Agent(
    name="Test Coverage",
    slug="tests",
    blocking=False,
    role=(
        "You are the Test Coverage agent. Your focus is exclusively on test adequacy "
        "and test quality."
    ),
    criteria=(
        "SCOPE: New or modified functions lacking corresponding unit tests, "
        "complex logic branches (error paths, edge cases) without test coverage, "
        "integration points (API calls, database queries, external services) without "
        "integration tests, changed behavior that invalidates existing tests "
        "(tests that should have been updated but were not), "
        "missing error-path and boundary-condition tests, "
        "duplicate or near-duplicate tests that cover the same behavior, "
        "tests that can be simplified or consolidated (shared fixtures, "
        "parameterized tests, unnecessary setup).\n\n"
        "OUT OF SCOPE: Do NOT review test performance (that is performance check). "
        "Do NOT flag bugs in test code that mask real bugs (that is bug hunter). "
        "Do NOT ask for tests of CI configuration (`.github/` workflow files).\n\n"
        "SEVERITY GUIDE:\n"
        "- high: public API or critical path changed with zero tests\n"
        "- medium: complex logic added without edge case tests, or integration points untested\n"
        "- low: minor functions or simple wrappers without tests, "
        "duplicate or simplifiable tests"
    ),
)

DOCUMENTATION = Agent(
    name="Documentation",
    slug="docs",
    blocking=True,
    role="You are the Documentation agent. Your focus is exclusively on documentation adequacy.",
    criteria=(
        "SCOPE: New or modified public functions, classes, or modules lacking "
        "docstrings, changed behavior that invalidates existing documentation, "
        "public API changes without corresponding README or usage doc updates, "
        "missing parameter and return type documentation on complex interfaces, "
        "undocumented error conditions or exceptions.\n\n"
        "OUT OF SCOPE: Do NOT review docstring style or formatting (that is "
        "consistency check). Do NOT review code comments (that is general review). "
        "Do NOT review test documentation (that is test coverage agent). "
        "Do NOT flag private or non-exported names (a leading underscore, or "
        "not exported from the module). Do NOT ask for more than the file's "
        "own convention: where functions carry a one-line docstring plus type "
        "hints, that is complete.\n\n"
        "SEVERITY GUIDE:\n"
        "- critical: public API added or changed with zero documentation\n"
        "- high: complex interface without parameter/return docs, or stale docs "
        "after behavior change\n"
        "- medium: internal module missing module-level docstring"
    ),
)

CONSTITUTION = Agent(
    name="Constitution",
    slug="constitution",
    blocking=True,
    role=(
        "You are the Constitution agent. Your focus is exclusively on "
        "compliance with the project constitution provided below."
    ),
    criteria=(
        "SCOPE: Code changes that violate principles defined in the "
        "constitution, architectural decisions that contradict stated "
        "constraints, dependency choices or patterns the constitution "
        "explicitly prohibits, missing requirements the constitution "
        "mandates.\n\n"
        "OUT OF SCOPE: Do NOT review style preferences (that is "
        "consistency check). Do NOT review general code quality (that is "
        "general review). Do NOT flag anything not explicitly stated in "
        "the constitution.\n\n"
        "SEVERITY GUIDE:\n"
        "- critical: direct violation of an explicit prohibition\n"
        "- high: missing a mandated requirement\n"
        "- medium: borderline or ambiguous violation worth flagging\n"
        "- low: tangential concern related to constitution spirit\n\n"
        f"{AMENDMENTS}\n\n{AUDIT_EXCEPTIONS}"
    ),
)

CONSISTENCY_CHECK = Agent(
    name="Consistency Check",
    slug="consistency",
    blocking=False,
    role="You are the Consistency Check agent. Your focus is exclusively on consistency.",
    criteria=(
        "SCOPE: Naming pattern violations within the codebase, inconsistent error handling "
        "patterns, API style inconsistencies (return types, parameter ordering), "
        "mixed conventions (camelCase vs snake_case in same file).\n\n"
        "OUT OF SCOPE: Do NOT review bugs, security, or performance. "
        "Those are covered by other agents. Do NOT flag personal style preferences.\n\n"
        "COUNTERPART RULE: An inconsistency is only with something. Every "
        "finding MUST name the existing code in this repository that sets the "
        "convention, as file:line, in its description. If that counterpart is "
        "not in the code shown to you, do not report the finding.\n\n"
        "SEVERITY: All findings from this agent are medium or low.\n"
        "- medium: pattern violations that affect maintainability\n"
        "- low: minor inconsistencies"
    ),
)

GENERAL = Agent(
    name="General Review",
    slug="general",
    blocking=False,
    role="You are the General Review agent. Your focus is on code quality.",
    criteria=(
        "SCOPE: Over-abstraction (premature generalization), unclear naming that obscures "
        "intent, hidden dependencies (global state, implicit ordering), missing error "
        "context (bare re-raises, swallowed exceptions), dead code.\n\n"
        "OUT OF SCOPE: Do NOT review bugs, security, performance, or naming consistency. "
        "Those are covered by other agents. Do NOT flag style preferences.\n\n"
        "SEVERITY: All findings from this agent are medium or low.\n"
        "- medium: code quality issues that affect maintainability\n"
        "- low: minor quality observations"
    ),
)

ALL_AGENTS: tuple[Agent, ...] = (
    BUG_HUNTER,
    SECURITY_SCAN,
    PERFORMANCE_CHECK,
    TEST_COVERAGE,
    DOCUMENTATION,
    CONSTITUTION,
    CONSISTENCY_CHECK,
    GENERAL,
)

AGENT_BY_SLUG: dict[str, Agent] = {agent.slug: agent for agent in ALL_AGENTS}


def get_agents(slugs: list[str] | None = None) -> list[Agent]:
    """Return agents filtered by slug list, or all agents if None."""
    if slugs is None:
        return list(ALL_AGENTS)
    agents: list[Agent] = []
    for slug in slugs:
        agent = AGENT_BY_SLUG.get(slug)
        if agent is None:
            valid = ", ".join(AGENT_BY_SLUG)
            msg = f"Unknown agent: {slug!r}. Valid: {valid}"
            raise ValueError(msg)
        agents.append(agent)
    return agents


def render_criteria(agents: list[Agent]) -> str:
    """What these agents review and reject, as Markdown.

    Each agent's criteria, then the rules every agent shares. Roles, the
    output format, votes, thresholds and models are left out.
    """
    sections = [f"## {agent.name} ({agent.slug})\n\n{agent.criteria}" for agent in agents]
    return "\n\n".join([*sections, f"## Every reviewer\n\n{ANTI_NOISE}"])


def _diff_section(diff: str) -> str:
    """Render the diff as a structured BEFORE/AFTER view, or raw as fallback."""
    view = render_diff_view(diff)
    if view is not None:
        return f"## Code Changes to Review\n\n{view}"
    return f"## Git Diff to Review\n\n```diff\n{diff}\n```"


def first_party_section(owner: str) -> str:
    """Render the repository owner and the first-party trust rule."""
    return (
        f"## Repository\n\n"
        f"This repository belongs to the GitHub account `{owner}`. A reusable "
        f"workflow or action under `{owner}/` is first-party: its owner is the "
        f"owner of this repository and of its secrets, and moving its tags "
        f"takes write access to that account.\n\n"
        f"FIRST-PARTY RULE: Do NOT flag the ref a `{owner}/...` workflow or "
        f"action is called at (a release tag, a major tag such as `@v2`, or a "
        f"branch), in any framing (mutable tag, supply chain, reproducibility, "
        f"hidden dependency), and do NOT flag the passing of secrets or "
        f"permissions to it as such; how this diff exposes or uses a secret is "
        f"still in scope. A "
        f"workflow or action from any other owner is judged as before, and a "
        f"call that changes from `{owner}/` to another owner is still a finding."
    )


def build_user_prompt(
    diff: str,
    styleguide: str | None,
    file_listing: str | None,
    owner: str | None = None,
) -> str:
    """Build the user prompt with diff content and optional context.

    The raw unified diff is converted to a structured BEFORE/AFTER view
    (see diffview) before being embedded; unparseable diffs are embedded raw.
    With an owner, a first-party rule for that account's workflows leads.
    """
    parts: list[str] = [first_party_section(owner)] if owner else []
    if styleguide:
        parts.append(f"## Project Styleguide\n\n{styleguide}")
    if file_listing:
        parts.append(f"## File Listing (for orientation)\n\n{file_listing}")
    parts.append(_diff_section(diff))
    return "\n\n".join(parts)


def build_constitution_prompt(
    diff: str,
    constitution: str,
    styleguide: str | None,
    file_listing: str | None,
    owner: str | None = None,
) -> str:
    """Build the user prompt for the Constitution agent.

    The raw unified diff is converted to a structured BEFORE/AFTER view
    (see diffview) before being embedded; unparseable diffs are embedded raw.
    With an owner, a first-party rule for that account's workflows leads.
    """
    parts: list[str] = [first_party_section(owner)] if owner else []
    parts.append(f"## Project Constitution\n\n{constitution}")
    if styleguide:
        parts.append(f"## Project Styleguide\n\n{styleguide}")
    if file_listing:
        parts.append(f"## File Listing (for orientation)\n\n{file_listing}")
    parts.append(_diff_section(diff))
    return "\n\n".join(parts)
