"""Core review orchestration."""

from __future__ import annotations

import asyncio
import http
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx

from gatehouse import enmaas, vertex
from gatehouse.agents import (
    BUG_HUNTER,
    CONSTITUTION,
    FINDING_FIELDS,
    Agent,
    build_constitution_prompt,
    build_user_prompt,
    get_agents,
)
from gatehouse.chunks import part_note, split_diff
from gatehouse.config import (
    CONFIG_FILE,
    MAX_TOTAL_CALLS,
    ConfigError,
    ConsensusConfig,
    int_from_env,
    load_config,
)
from gatehouse.consensus import (
    BLOCKING_VOTES_KEY,
    BLOCKS_KEY,
    MEMBER_LINES_KEY,
    SAMPLES_KEY,
    VOTES_KEY,
    blocks,
    blocks_the_run,
    cluster_samples,
    keep_reported,
)
from gatehouse.diffview import right_side_lines
from gatehouse.github import (
    detect_pr_context,
    fetch_answered_threads,
    fetch_compare,
    fetch_last_reviewed_commit,
    fetch_repo_file,
    post_empty_review,
    post_failed_review,
    post_pr_review,
    review_failed,
)
from gatehouse.ignore import (
    IGNORE_FILE,
    diff_paths,
    filter_diff,
    filter_listing,
    parse_ignore,
    restrict_diff,
)
from gatehouse.ledger import (
    LEDGER_FILE,
    MIN_REASON_CHARS,
    Entry,
    FileView,
    entries_added,
    entry_line,
    judgement,
    parse_ledger,
    render_entry,
    stale,
    suppression_finding,
)
from gatehouse.ledger import (
    key as entry_key,
)
from gatehouse.llm import DEFAULT_MODEL, FALLBACK_MODELS, Completion, call_model, reply_head
from gatehouse.output import format_results, print_summary, strip_ansi
from gatehouse.oversize import (
    MAX_DIFF_BYTES,
    MAX_DIFF_BYTES_ENV,
    elide_deletions,
    oversize_message,
)
from gatehouse.refs import cited_refs, ref_exists

if TYPE_CHECKING:
    from collections.abc import Callable

    import pathspec

    from gatehouse.refs import Resolver

CONFIDENCE_THRESHOLD = 80
# A reply that is no review is asked for again once, of the fallback model when
# there is one, before the sample fails, while the review is still under
# MAX_TOTAL_CALLS (see RetryBudget).
PARSE_ATTEMPTS = 2
# Added to the prompt when the first reply was not the JSON asked for.
JSON_REMINDER = (
    "## Reply format\n\nAn earlier reply to this request was not valid JSON and was "
    "discarded. Reply with ONLY the JSON array described in your instructions, with no "
    "prose before or after it. If there are no findings, reply with exactly: []"
)
# Agents that read a large diff in parts. The rest need the whole change in
# view, and splitting it for all of them would not fit under MAX_TOTAL_CALLS.
CHUNKED_AGENTS = frozenset({BUG_HUNTER.slug})
# Calls that splitting leaves free for asking again.
RETRY_RESERVE = 5
FALLBACK_MODEL_ENV = "GATEHOUSE_FALLBACK_MODEL"
# The failure class of a 200 that carried no review: empty, or a refusal.
NO_REVIEW = "no review in the reply"
# Where a reply that opens with prose keeps its findings: in ```json blocks, or
# else in the first array of objects, empty array or {"findings": ...} that
# starts a line. A block ends at a fence on its own line, which JSON cannot hold
# inside a string, or with the reply: review_text strips a final fence.
_JSON_BLOCK = re.compile(
    r"```json\b(.*?)(?:^[ \t]*```|\Z)", re.DOTALL | re.IGNORECASE | re.MULTILINE
)
_BARE_FINDINGS = re.compile(r"^[ \t]*(?=\[\s*[{\]]|\{\s*\"findings\")", re.MULTILINE)
# Without these a finding cannot be judged, and would be dropped as unconfident.
_JUDGED_FIELDS = frozenset({"severity", "confidence"})
# Stray quotes escaped per reply before giving up on repairing it.
MAX_QUOTE_REPAIRS = 50
# What the decoder says when a string ended at a quote that should have been
# escaped: the rest of the quote follows where a delimiter, or after a comma
# the next key, was due.
_STRAY_QUOTE_ERRORS = (
    "Expecting ',' delimiter",
    "Expecting ':' delimiter",
    "Expecting property name enclosed in double quotes",
)

SAMPLES_ENV = "GATEHOUSE_SAMPLES"
REPORT_VOTES_ENV = "GATEHOUSE_REPORT_VOTES"
HEAD_REPO_ENV = "GATEHOUSE_HEAD_REPO"


# LOWs from these agents (by name, as printed in each finding) are required
# answers, matching sdlc's `gate` triage (sdlc_jobs/_findings.py); every other
# agent's LOWs are advisory, and only the most confident few are posted.
REQUIRED_LOW_AGENTS = frozenset({"Bug Hunter", "Security Scan"})
MAX_ADVISORY_LOWS = 5

# A new finding this close to an answered thread by the same agent is a
# re-raise. HIGH/CRITICAL are always posted: next to a "fixed in" thread
# they may be a regression.
RERAISE_WINDOW = 5
RERAISE_SEVERITIES = frozenset({"medium", "low"})

_EVIDENCE_LINE_NO_RE = re.compile(r"^\s*(?:line\s+)?\d+\s*(?:\[[+-]\])?\s*[:|]\s?", re.I)
_EVIDENCE_MIN_CHARS = 4

Results = list[tuple[Agent, list[dict[str, Any]]]]


class AgentRun(NamedTuple):
    """One sample from one agent.

    findings are None, and reason a failure class, only when the sample failed.
    """

    agent: Agent
    findings: list[dict[str, Any]] | None
    replies: list[Completion]
    reason: str | None


class RetryBudget:
    """Model calls a review may still spend re-asking for unparseable replies.

    The constitution caps one review at MAX_TOTAL_CALLS, so parse retries get
    only what the planned samples leave under it. The cap counts logical
    calls, one per sample or parse retry. call_model may send each of them
    up to MAX_RETRIES times over HTTP (429s, 5xx, timeouts), so the worst
    case is MAX_TOTAL_CALLS * MAX_RETRIES requests. Shared by every sample of
    the review; asyncio runs them on one thread, so no lock.
    """

    def __init__(self, planned: int) -> None:
        self.left = max(0, MAX_TOTAL_CALLS - planned)

    def take(self) -> bool:
        """Spend one retry; False when none are left."""
        if self.left <= 0:
            return False
        self.left -= 1
        return True


class AgentOutcome(NamedTuple):
    """Every sample one agent produced, and whether enough of them finished.

    ``samples`` holds the findings of each sample that finished, so a tally can
    count how many of them saw the same thing. ``reason`` is set only when the
    agent is unfinished: fewer than a majority of its samples came back, which
    is an outage rather than a review. A sample that times out is not a vote
    against a finding, so a minority of failures is reported in stderr and the
    surviving samples still decide.
    """

    agent: Agent
    samples: list[list[dict[str, Any]]]
    replies: list[Completion]
    reason: str | None

    @property
    def finished(self) -> int:
        """How many samples came back with parseable findings."""
        return len(self.samples)


MAX_CONCURRENT_CALLS = 24
MAX_CONCURRENCY_ENV = "GATEHOUSE_MAX_CONCURRENCY"


def max_concurrency() -> int:
    """How many model calls may be in flight at once: the setting, else the default.

    GATEHOUSE_MAX_CONCURRENCY (environment or env file) over MAX_CONCURRENT_CALLS,
    read at call time so a change needs no release. A gateway that 503s above a
    few concurrent calls is tuned down with it. Raises ConfigError, naming the
    variable, when the value is not a positive integer.
    """
    value = int_from_env(os.environ.get(MAX_CONCURRENCY_ENV), MAX_CONCURRENCY_ENV)
    if value is None:
        return MAX_CONCURRENT_CALLS
    if value <= 0:
        raise ConfigError(f"{MAX_CONCURRENCY_ENV} must be positive, got {value}")
    return value


# What a provider status means to whoever has to fix it.
_STATUS_LABELS: dict[int, str] = {
    http.HTTPStatus.UNAUTHORIZED: "key rejected",
    http.HTTPStatus.PAYMENT_REQUIRED: "payment required",
    http.HTTPStatus.FORBIDDEN: "forbidden",
    http.HTTPStatus.TOO_MANY_REQUESTS: "rate limited",
}


def detect_default_branch() -> str:
    """Auto-detect the default branch (works in worktrees too)."""
    origin_head = subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if origin_head.returncode == 0:
        ref = origin_head.stdout.strip()
        return ref.removeprefix("refs/remotes/origin/")

    for candidate in ("main", "master"):
        check = subprocess.run(
            ["git", "rev-parse", "--verify", candidate],
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode == 0:
            return candidate

    return "main"


def get_git_diff(base: str | None, staged: bool) -> str:
    """Get the git diff for review."""
    if staged:
        cmd = ["git", "diff", "--staged"]
    else:
        resolved_base = base if base is not None else detect_default_branch()
        cmd = ["git", "diff", f"{resolved_base}...HEAD"]
    diff_proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if diff_proc.returncode != 0:
        print(
            f"Error running git diff: {diff_proc.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(2)
    return diff_proc.stdout


def get_file_listing() -> str | None:
    """Get git-tracked file listing for context."""
    ls_proc = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=False)
    if ls_proc.returncode != 0:
        return None
    return ls_proc.stdout


_OWNER_RE = re.compile(r"[A-Za-z0-9-]+")
_REMOTE_OWNER_RE = re.compile(r"github\.com[:/]([^/]+)/")


def _repo_owner() -> str | None:
    """Return the GitHub account that owns the repository under review.

    From GATEHOUSE_CONTEXT_REPO, else GITHUB_REPOSITORY, else the origin
    remote (ssh or https). Only a valid account name is returned: it is
    embedded in the prompt.
    """
    repo = os.environ.get("GATEHOUSE_CONTEXT_REPO") or os.environ.get("GITHUB_REPOSITORY")
    if repo:
        owner = repo.split("/", 1)[0]
    else:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"], capture_output=True, text=True, check=False
        )
        match = _REMOTE_OWNER_RE.search(proc.stdout) if proc.returncode == 0 else None
        if match is None:
            return None
        owner = match.group(1)
    return owner if _OWNER_RE.fullmatch(owner) else None


STYLEGUIDE_PATH = ".gemini/styleguide.md"

CONSTITUTION_SEARCH_PATHS: tuple[str, ...] = (
    ".specify/memory/constitution.md",
    "AGENTS.md",
    "CLAUDE.md",
)


def _context_source() -> tuple[str, str] | None:
    """Return (repo, ref) for loading trusted context files via the GitHub API.

    Set GATEHOUSE_CONTEXT_REPO and GATEHOUSE_CONTEXT_REF (the base repo and
    base-branch SHA of a pull request) to load the styleguide/constitution from
    the trusted base over the API — no checkout required. Used by the fork-safe
    reusable workflow. The ref must be the base, never the PR head.
    """
    repo = os.environ.get("GATEHOUSE_CONTEXT_REPO")
    ref = os.environ.get("GATEHOUSE_CONTEXT_REF")
    if repo and ref:
        return repo, ref
    return None


def _load_context_file(relpath: str) -> str | None:
    """Load a context file from the trusted base via API, else local disk.

    Under GATEHOUSE_CONTEXT_REPO/REF only the base copy counts, even when the
    base has none: a PR cannot supply the rules it is reviewed by (for the
    ignore file, that would hide its own changes).
    """
    source = _context_source()
    if source is not None:
        token = os.environ.get("GITHUB_TOKEN", "")
        return fetch_repo_file(source[0], source[1], relpath, token)

    path = Path(relpath)
    if path.exists():
        return path.read_text()
    return None


def load_styleguide() -> str | None:
    """Load the styleguide: trusted base only when one is set, else local disk."""
    return _load_context_file(STYLEGUIDE_PATH)


def load_constitution(override_path: str | None = None) -> str | None:
    """Load a project constitution file.

    Search order: explicit override, then — when GATEHOUSE_CONTEXT_REPO/REF are
    set — the trusted base repo via the API and nothing else, otherwise local
    disk (.specify/, AGENTS.md, CLAUDE.md).
    """
    if override_path is not None:
        path = Path(override_path)
        if not path.exists():
            print(
                f"Error: constitution file not found: {override_path}",
                file=sys.stderr,
            )
            sys.exit(2)
        return path.read_text()

    source = _context_source()
    if source is not None:
        token = os.environ.get("GITHUB_TOKEN", "")
        for candidate in CONSTITUTION_SEARCH_PATHS:
            content = fetch_repo_file(source[0], source[1], candidate, token)
            if content is not None:
                return content
        return None

    for candidate in CONSTITUTION_SEARCH_PATHS:
        path = Path(candidate)
        if path.exists():
            return path.read_text()
    return None


def _has_blocking_findings(
    results: list[tuple[Agent, list[dict[str, Any]]]],
) -> bool:
    """True when any finding carries the verdict that it fails the run.

    One rule, no fallback: the verdict is made during the tally, which is the
    only producer of reported findings, and every finding it returns carries
    it. Judging severity again here is how a finding came to block a run it
    was never shown in.
    """
    return any(blocks_the_run(finding) for _, findings in results for finding in findings)


def _parse_findings(response_text: str) -> list[dict[str, Any]]:
    """Return the confident findings in a model reply, which may open with prose.

    Raises ValueError (JSONDecodeError included) or TypeError when the reply
    is not a list of finding objects: that is an unfinished review, not a
    clean one.
    """
    try:
        values, _ = _json_values(response_text)
        findings = _as_findings(values)
    except json.JSONDecodeError:
        # A reply that starts as JSON and breaks off is damaged, not prose.
        if response_text.lstrip().startswith(("[", "{")):
            raise
        findings = _findings_after_prose(response_text)
    return _confident(findings)


def _confident(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The findings sure enough to report."""
    return [f for f in findings if f.get("confidence", 0) >= CONFIDENCE_THRESHOLD]


def _as_findings(values: list[Any]) -> list[dict[str, Any]]:
    """The finding objects in a reply's JSON values, or TypeError if they are anything else."""
    findings: list[dict[str, Any]] = []
    for value in values:
        # Some models wrap the array: {"findings": [...]}.
        found = value.get("findings") if isinstance(value, dict) else value
        if not isinstance(found, list) or not all(isinstance(f, dict) for f in found):
            raise TypeError(f"reply is {type(found).__name__}, not a list of findings")
        findings.extend(found)
    return findings


def _findings_after_prose(text: str) -> list[dict[str, Any]]:
    """The findings in a reply that opens with prose, from every ```json block in it.

    With no such block, from the first array that starts a line. Prose can also
    quote JSON out of the diff, and reading that as the answer would pass an
    unfinished review as clean. So every block must be whole, every object must
    look like a finding, and an answer with nothing to report, which a quoted
    finding of low confidence also gives, must be the last thing said.
    Raises ValueError or TypeError otherwise, and the model is asked again.
    """
    findings: list[dict[str, Any]] = []
    blocks = list(_JSON_BLOCK.finditer(text))
    for block in blocks:
        values, rest = _json_values(block.group(1))
        if rest:
            raise ValueError("reply has a json block that is not all JSON")
        findings.extend(_as_findings(values))
    if blocks:
        after = text[blocks[-1].end() :].strip()
    else:
        bare = _BARE_FINDINGS.search(text)
        if bare is None:
            raise json.JSONDecodeError("No findings in the prose", text, 0)
        values, after = _json_values(text[bare.end() :])
        findings = _as_findings(values)
    for finding in findings:
        if not _JUDGED_FIELDS <= finding.keys() <= FINDING_FIELDS:
            raise ValueError(f"reply quotes JSON that is not a finding: {sorted(finding)}")
    if after and not _confident(findings):
        raise ValueError("reply goes on after JSON with nothing to report")
    return findings


def _json_values(text: str) -> tuple[list[Any], str]:
    """Every JSON value at the start of ``text``, back to back, and the text after them.

    Some models (GLM-5.3) emit a second array, or prose, after the first
    array. Consecutive JSON values are all kept so no findings are dropped;
    trailing non-JSON text is left to the caller. Raises JSONDecodeError when the text
    does not start with JSON at all, and ValueError when an object repeats a
    key: quoted code can close a string and add a second "confidence", and
    the last one would win.
    """
    values: list[Any] = []
    pos = len(text) - len(text.lstrip())
    while pos < len(text):
        try:
            value, end = _REPLY_DECODER.raw_decode(text, pos)
        except json.JSONDecodeError:
            repaired = _escape_stray_quotes(text, pos)
            if repaired is None:
                if not values:
                    raise
                break
            text = repaired
            value, end = _STRICT_DECODER.raw_decode(text, pos)
        pos = end
        values.append(value)
        pos += len(text[pos:]) - len(text[pos:].lstrip())
    if not values:
        raise json.JSONDecodeError("Expecting value", text, pos)
    return values, text[pos:]


def _escape_stray_quotes(text: str, pos: int) -> str | None:
    """``text`` with the stray quotes in the JSON value at ``pos`` escaped, or None.

    Models copy code into "evidence" without escaping its double quotes, so
    the string ends early and the decoder expects a delimiter where the rest
    of the quote goes on. The quote just before that spot is the stray one:
    escape it and decode again, once per stray quote. None when the value
    fails for any other reason, or still fails after MAX_QUOTE_REPAIRS.

    A repair can also succeed wrongly: quoted code like ``", "confidence": 50``
    becomes a second key, and the last duplicate wins, so a finding could be
    rewritten or filtered out by the diff it reviews. The repaired value is
    therefore decoded strictly (_finding_pairs) and refused unless every key
    is a finding field, none repeats, and nothing follows it; a refused repair
    is asked for again.
    """
    decoder = json.JSONDecoder()
    for _ in range(MAX_QUOTE_REPAIRS):
        try:
            decoder.raw_decode(text, pos)
        except json.JSONDecodeError as exc:
            if not exc.msg.startswith(_STRAY_QUOTE_ERRORS):
                return None
            quote = text.rfind('"', pos, exc.pos)
            if quote < 0:
                return None
            text = text[:quote] + "\\" + text[quote:]
            continue
        try:
            _, end = _STRICT_DECODER.raw_decode(text, pos)
        except ValueError:
            return None
        # Text left over means quoted code closed the value early, and the
        # findings after it would be dropped as trailing prose.
        return None if text[end:].strip() else text
    return None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of a reply, refused when a key repeats."""
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"reply repeats a key: {keys}")
    return dict(pairs)


def _finding_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of a repaired reply: no repeated key, and every key a finding field."""
    unknown = {key for key, _ in pairs} - FINDING_FIELDS - {"findings"}
    if unknown:
        raise ValueError(f"repaired reply has keys outside the finding schema: {sorted(unknown)}")
    return _unique_pairs(pairs)


_REPLY_DECODER = json.JSONDecoder(object_pairs_hook=_unique_pairs)
_STRICT_DECODER = json.JSONDecoder(object_pairs_hook=_finding_pairs)


def _squash(text: str) -> str:
    return "".join(strip_ansi(text).split())


def _file_views(diff: str) -> dict[str, FileView]:
    """Each path the diff shows, as its content before the change and after.

    Lets a ledger entry be judged against its own file, and only on what this
    change did to it: an entry is stale when its quote was there before and is
    not there after. A deleted file's new side is /dev/null, so its "after" is
    empty, which is exactly right — the code it quoted really is gone.
    """
    # Accumulated as lists and joined once: appending to a str per diff line
    # copies the whole accumulation each time, which is quadratic on a large
    # file's diff.
    before: dict[str, list[str]] = {}
    after: dict[str, list[str]] = {}
    path = ""
    removed = ""
    # A removed source line that itself starts with "-- " reaches the diff as
    # "--- ...", which is indistinguishable from a file header by prefix
    # alone. Headers only appear before a file's first hunk, so position is
    # what tells them apart.
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk and line.startswith("--- "):
            removed = _diff_path(line)
            continue
        if not in_hunk and line.startswith("+++ "):
            path = _diff_path(line) or removed
            if path:
                before.setdefault(path, [])
                after.setdefault(path, [])
            continue
        if not path or not in_hunk:
            continue
        marker = line[:1]
        body = _squash(line[1:] if marker in ("+", "-", " ") else line)
        if marker != "+":
            before[path].append(body)
        if marker != "-":
            after[path].append(body)
    return {path: FileView("".join(before[path]), "".join(after[path])) for path in before}


def _diff_path(line: str) -> str:
    """The path a diff's ``---``/``+++`` line names, or "" for /dev/null."""
    target = line[4:].strip()
    if target == "/dev/null":
        return ""
    return target[2:] if target.startswith(("a/", "b/")) else target


def _evidence_haystack(diff: str, *context: str | None) -> str:
    """Everything an agent was shown, whitespace removed, diff markers dropped.

    Lines are joined without a separator so a quote reflowed across lines
    still matches.
    """
    parts = [_squash(line[1:]) for line in diff.splitlines()]
    parts.extend(_squash(c) for c in context if c)
    return "".join(parts)


def _evidence_is_real(evidence: str, haystack: str) -> bool:
    """True unless a quoted piece of the evidence appears nowhere agents looked.

    Line-number prefixes (``Line 10:``, the diff view's ``  10 [+]|``) and
    +/- markers are stripped, ``...`` elisions split a line into pieces, and
    whitespace is ignored, so reflowed or trimmed quotes still match. Evidence
    with nothing checkable in it is given the benefit of the doubt.
    """
    for raw in strip_ansi(evidence).splitlines():
        if raw.lstrip().startswith("```"):
            continue
        code = _EVIDENCE_LINE_NO_RE.sub("", raw).lstrip()
        if code[:1] in ("+", "-"):
            code = code[1:]
        for piece in re.split(r"\.\.\.|…", code):
            squashed = _squash(piece)
            if len(squashed) >= _EVIDENCE_MIN_CHARS and squashed not in haystack:
                return False
    return True


def _keep_where(
    results: Results, keep: Callable[[Agent, dict[str, Any]], bool]
) -> tuple[Results, int]:
    """Keep the findings keep() accepts; return them and how many were dropped."""
    kept: Results = [
        (agent, [f for f in findings if keep(agent, f)]) for agent, findings in results
    ]
    dropped = sum(len(f) for _, f in results) - sum(len(f) for _, f in kept)
    return kept, dropped


def _drop_unverified(results: Results, haystack: str) -> tuple[Results, int]:
    return _keep_where(
        results, lambda _, f: _evidence_is_real(str(f.get("evidence", "")), haystack)
    )


def _drop_disproved(results: Results, resolve: Resolver = ref_exists) -> tuple[Results, int]:
    """Drop findings calling a ref missing when GitHub resolves every ref they cite."""
    cache: dict[tuple[str, str, str], bool | None] = {}

    def disproved(_: Agent, finding: dict[str, Any]) -> bool:
        refs = cited_refs(finding)
        for key in refs - cache.keys():
            cache[key] = resolve(*key)
        return bool(refs) and all(cache[key] is True for key in refs)

    return _keep_where(results, lambda agent, f: not disproved(agent, f))


def _drop_reraised(results: Results, threads: list[tuple[str, str, int]]) -> tuple[Results, int]:
    answered_lines: dict[tuple[str, str], set[int]] = {}
    for name, path, t_line in threads:
        answered_lines.setdefault((name, path), set()).add(t_line)

    def reraises(agent: Agent, finding: dict[str, Any]) -> bool:
        if finding.get("severity", "low") not in RERAISE_SEVERITIES:
            return False
        lines = answered_lines.get((agent.name, finding.get("file", "")))
        if not lines:
            return False
        line = finding.get("lineStart", 0)
        return any(n in lines for n in range(line - RERAISE_WINDOW, line + RERAISE_WINDOW + 1))

    return _keep_where(results, lambda agent, f: not reraises(agent, f))


def _cap_advisory_lows(
    results: Results, required_low: frozenset[str] = REQUIRED_LOW_AGENTS
) -> tuple[Results, int]:
    """Keep the MAX_ADVISORY_LOWS most confident LOWs from agents not in required_low."""
    advisory = [
        f
        for agent, findings in results
        if agent.name not in required_low
        for f in findings
        if f.get("severity", "low") == "low"
    ]
    advisory.sort(key=lambda f: f.get("confidence", 0), reverse=True)
    cut = {id(f) for f in advisory[MAX_ADVISORY_LOWS:]}
    kept: Results = [
        (agent, [f for f in findings if id(f) not in cut]) for agent, findings in results
    ]
    return kept, len(cut)


def _drop_offdiff(results: Results, anchors: dict[str, set[int]] | None) -> tuple[Results, Results]:
    """Set aside findings whose file line is not shown in the PR diff.

    GitHub rejects a whole review if one comment points outside the diff, so
    these are never posted inline: they are returned second, for the review
    body to list. Findings with no file or line are kept: they are never
    posted inline. With no anchors (not commenting), nothing is set aside.
    """
    if anchors is None:
        return results, []

    def anchored(_: Agent, finding: dict[str, Any]) -> bool:
        path, line = finding.get("file", ""), finding.get("lineStart", 0)
        if not path or not isinstance(line, int) or line <= 0:
            return True
        shown = anchors.get(path, ())
        if line in shown:
            return True
        # The representative member's line may be outside the diff while
        # another sample quoted the same code at a line inside it. Re-anchor
        # rather than drop a finding the agents agreed on.
        for start, end in finding.get(MEMBER_LINES_KEY, ()):
            if start in shown:
                finding["lineStart"], finding["lineEnd"] = start, end
                return True
        return False

    kept: Results = []
    aside: Results = []
    for agent, findings in results:
        placed: list[dict[str, Any]] = []
        unplaced: list[dict[str, Any]] = []
        for finding in findings:
            (placed if anchored(agent, finding) else unplaced).append(finding)
        kept.append((agent, placed))
        if unplaced:
            aside.append((agent, unplaced))
    return kept, aside


def _filter_findings(
    results: Results,
    haystack: str,
    answered: list[tuple[str, str, int]],
    required_low: frozenset[str] = REQUIRED_LOW_AGENTS,
    anchors: dict[str, set[int]] | None = None,
    *,
    resolve: Resolver = ref_exists,
) -> tuple[Results, dict[str, int]]:
    """Drop unverifiable evidence, disproved missing refs, off-diff lines, re-raises, excess LOWs.

    Returns the kept results and the count dropped by each filter, keyed as
    post_pr_review takes them.

    Kept for a single set of findings (one sample, or a caller that does its
    own tallying). The consensus pipeline calls the two halves either side of
    the tally instead: _filter_samples then _filter_clusters.
    """
    results, counts = _filter_samples(results, haystack, resolve=resolve)
    results, cluster_counts, _ = _filter_clusters(results, answered, required_low, anchors)
    return results, {**counts, **cluster_counts}


def _filter_samples(
    results: Results,
    haystack: str,
    *,
    resolve: Resolver = ref_exists,
) -> tuple[Results, dict[str, int]]:
    """Drop what no sample should get a vote for: unquotable evidence, disproved refs.

    These run before the tally. A sample that invented its quote, or called a
    ref missing that resolves, is not a dissenting opinion to be counted — it
    is a sample that did not find anything there.
    """
    results, unverified = _drop_unverified(results, haystack)
    results, disproved = _drop_disproved(results, resolve)
    if unverified:
        print(f"Dropped {unverified} finding(s): evidence not in the diff.", file=sys.stderr)
    if disproved:
        print(f"Dropped {disproved} finding(s): the ref they call missing exists.", file=sys.stderr)
    return results, {"unverified": unverified, "disproved": disproved}


def _filter_clusters(
    results: Results,
    answered: list[tuple[str, str, int]],
    required_low: frozenset[str] = REQUIRED_LOW_AGENTS,
    anchors: dict[str, set[int]] | None = None,
) -> tuple[Results, dict[str, int], Results]:
    """Drop what a tallied finding should not be reported for.

    Off-diff lines, re-raises of answered threads, and advisory LOWs over the cap.
    Off-diff findings are returned third rather than lost: the review body
    lists them, since GitHub cannot place them inline.

    These run after the tally, on clusters, so a cap or a window applies to one
    finding rather than to each sample's copy of it.
    """
    results, unplaced = _drop_offdiff(results, anchors)
    offdiff = sum(len(findings) for _, findings in unplaced)
    results, reraised = _drop_reraised(results, answered)
    results, capped = _cap_advisory_lows(results, required_low)
    if offdiff:
        print(
            f"Listed {offdiff} finding(s) in the review body: line outside the PR diff.",
            file=sys.stderr,
        )
    if reraised:
        print(f"Skipped {reraised} finding(s) already answered on this PR.", file=sys.stderr)
    if capped:
        print(
            f"Held back {capped} low finding(s) from advisory agents "
            f"(at most {MAX_ADVISORY_LOWS} are shown).",
            file=sys.stderr,
        )
    return results, {"offdiff": offdiff, "reraised": reraised, "capped": capped}, unplaced


LEDGER_AGENT = Agent(
    name="Ledger",
    slug="ledger",
    blocking=False,
    role="",
    criteria="",
)


def _ledger_texts() -> tuple[str | None, str | None]:
    """The ledger as this branch has it, and as the base branch has it.

    The base copy is None outside a pull request, where there is nothing to
    compare against: a local run is not the place to ask for approval of an
    entry the developer is in the middle of writing.
    """
    source = _ledger_source()
    if source is None:
        path = Path(LEDGER_FILE)
        return (path.read_text() if path.exists() else None), None
    token = os.environ.get("GITHUB_TOKEN", "")
    head = fetch_repo_file(source[0], source[1], LEDGER_FILE, token)
    context = _context_source()
    base = None
    if context is not None and context != source:
        base = fetch_repo_file(context[0], context[1], LEDGER_FILE, token)
    elif context is not None:
        base = head  # a fork's ledger already came from the base
    return head, base


def _suppressions(head_text: str | None, base_text: str | None) -> Results:
    """The entries this branch adds, as findings to answer on the pull request.

    A base branch with no ledger at all is an empty one, not a reason to skip
    the ask: the first entry a repository ever commits is exactly the one a
    maintainer should see.
    """
    if head_text is None:
        return []
    head, _ = parse_ledger(head_text, _squash)
    base, _ = parse_ledger(base_text or "", _squash)
    lines = {entry_key(entry): entry_line(head_text, entry) for entry in entries_added(head, base)}
    findings = [
        suppression_finding(entry, lines[entry_key(entry)])
        for entry in entries_added(head, base)
        if lines[entry_key(entry)]
    ]
    return [(LEDGER_AGENT, findings)] if findings else []


def _ledger_source() -> tuple[str, str] | None:
    """The (repo, ref) to read the ledger from, or None to read the working tree.

    The ledger is the mirror image of the rules: a gatehouse.toml or styleguide
    must come from the trusted BASE, because a pull request may not choose the
    rules it is judged by, while the ledger describes the pull request's OWN
    code and so comes from its head.

    Except from a fork. There the head copy is written by someone who does not
    own this repository, and an entry suppresses a finding, so a fork would be
    able to silence its own review. A fork's judgements are read from the base
    instead: they take effect once a maintainer has merged them, and until then
    a fork contributor answers on the thread, which triage requires anyway.
    """
    context = _context_source()
    if context is None:
        return None
    base_repo, base_ref = context
    head_repo = os.environ.get(HEAD_REPO_ENV, "")
    head_sha = os.environ.get("GATEHOUSE_HEAD_SHA", "")
    if head_repo and head_sha and head_repo == base_repo:
        return head_repo, head_sha
    return base_repo, base_ref


def _ledger_entries(text: str | None) -> list[Entry]:
    """The judged findings for this review, from the ledger text.

    A problem with an entry is named on stderr and the entry ignored: a ledger
    can only ever make a review say less, so a typo in one must not stop the
    review that would have caught it.
    """
    entries, problems = parse_ledger(text, _squash)
    for problem in problems:
        print(f"Ignoring {problem}", file=sys.stderr)
    return entries


def _report_votes(report_votes: int | None, verbose: bool) -> int | None:
    """The report threshold override: the flag, then the environment, then --verbose."""
    if report_votes is not None:
        return report_votes
    from_env = int_from_env(os.environ.get(REPORT_VOTES_ENV), REPORT_VOTES_ENV)
    if from_env is not None:
        return from_env
    return 1 if verbose else None


def _consensus_config(
    agents: list[Agent],
    samples: int | None,
    report_votes: int | None = None,
    verbose: bool = False,
) -> ConsensusConfig | None:
    """The sample counts and thresholds for this review, or None when the config is bad.

    The reviewed repository's gatehouse.toml comes through _load_context_file,
    so under the fork-safe workflow it is the base branch's copy: a pull
    request cannot weaken the gate that reviews it. A bad config is reported
    and the review does not start, so no tokens are spent on it.

    ``verbose`` reports every finding one sample saw, which is what the
    constitution promises of it: a cluster below the report threshold is shown
    under --verbose rather than dropped. An explicit --report-votes wins, so
    the two can disagree without --verbose quietly overriding the number the
    caller asked for.
    """
    try:
        config = load_config(
            _load_context_file(CONFIG_FILE),
            samples
            if samples is not None
            else int_from_env(os.environ.get(SAMPLES_ENV), SAMPLES_ENV),
            _report_votes(report_votes, verbose),
        )
        config.check_budget([agent.slug for agent in agents])
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None
    return config


def _run_settings(
    agents: list[Agent],
    samples: int | None,
    report_votes: int | None,
    verbose: bool,
) -> tuple[ConsensusConfig, int] | None:
    """The consensus config and the concurrency for this review, or None if either is bad.

    Both are read before any model is called, so a bad value is reported and the
    review does not start -- no tokens are spent on it. None is the one "cannot
    run" signal run_review turns into exit 2.
    """
    config = _consensus_config(agents, samples, report_votes, verbose)
    if config is None:
        return None
    try:
        return config, max_concurrency()
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return None


def _filter_outcomes(
    outcomes: list[AgentOutcome],
    haystack: str,
    *,
    resolve: Resolver = ref_exists,
) -> tuple[list[AgentOutcome], dict[str, int]]:
    """Run the per-sample filters over every sample of every agent.

    The counts are of sample findings dropped, not of clusters: the same
    invented quote in two samples is two drops, which is what was paid for.
    """
    filtered: list[AgentOutcome] = []
    counts = {"unverified": 0, "disproved": 0}
    for outcome in outcomes:
        as_results: Results = [(outcome.agent, sample) for sample in outcome.samples]
        kept, dropped = _filter_samples(as_results, haystack, resolve=resolve)
        for key in counts:
            counts[key] += dropped[key]
        filtered.append(outcome._replace(samples=[sample for _, sample in kept]))
    return filtered, counts


def _drop_judged(results: Results, entries: list[Entry]) -> tuple[Results, int]:
    """Drop the findings the ledger has already judged.

    A judged finding is not re-raised while the code it quotes is still there,
    which is what lets a developer run the gate again after answering it. A
    finding that blocks is dropped too: the judgement is the answer to it, and
    an entry has to be committed and reviewable to exist at all.
    """
    if not entries:
        return results, 0

    def judged(agent: Agent, finding: dict[str, Any]) -> bool:
        evidence = _squash(str(finding.get("evidence", "")))
        return judgement(entries, agent.slug, finding, evidence) is not None

    return _keep_where(results, lambda agent, f: not judged(agent, f))


def _decide(
    outcomes: list[AgentOutcome],
    config: ConsensusConfig,
    ledger: list[Entry],
    haystack: str,
    *,
    answered: list[tuple[str, str, int]],
    required_low: frozenset[str],
    anchors: dict[str, set[int]] | None,
    suppressions: Results,
) -> tuple[Results, dict[str, int], Results]:
    """Turn every agent's samples into the findings this review reports.

    The whole verdict in one place, in order: per-sample filters, the tally
    that makes votes out of samples, the ledger's judgements, then the filters
    that apply to a tallied finding. Returns the findings, how many each
    step dropped, keyed as post_pr_review takes them, and the findings on
    lines outside the diff, which the review body lists instead.
    """
    outcomes, dropped = _filter_outcomes(outcomes, haystack)
    results = _tally(outcomes, config)
    results, judged_count = _drop_judged(results, ledger)
    results += suppressions
    results, cluster_dropped, unplaced = _filter_clusters(results, answered, required_low, anchors)
    dropped.update(cluster_dropped)
    dropped["judged"] = judged_count
    return results, dropped, unplaced


def _report_ledger(
    results: Results,
    entries: list[Entry],
    judged_count: int = 0,
    reviewed: dict[str, FileView] | None = None,
) -> None:
    """Report the ledger: what it suppressed, what has gone stale, what to paste.

    An entry is judged stale only when this change removed the code it quotes
    from the file it names: a review sees hunks, not whole files, so absence
    alone says nothing.
    """
    reviewed = reviewed if reviewed is not None else {}
    if judged_count:
        print(
            f"Skipped {judged_count} finding(s) already judged in {LEDGER_FILE}.",
            file=sys.stderr,
        )
    for entry in stale(entries, reviewed):
        print(
            f"Stale {LEDGER_FILE} entry: the code it quotes is gone from "
            f"{entry.file} ({entry.quote.splitlines()[0][:60]}). Delete it.",
            file=sys.stderr,
        )
    pasteable = [
        render_entry(agent.slug, finding) for agent, findings in results for finding in findings
    ]
    if pasteable:
        print(
            f"\nTo judge a finding, add it to {LEDGER_FILE} with a reason "
            f"of at least {MIN_REASON_CHARS} characters:\n"
        )
        print("\n\n".join(pasteable))


def _tally(outcomes: list[AgentOutcome], config: ConsensusConfig) -> Results:
    """Cluster each agent's samples and keep the clusters with enough votes.

    An agent whose samples all failed contributes nothing. Every finding that
    survives carries its vote count, so the terminal output and the posted
    review can say 2/3 rather than asking the reader to trust one roll.

    Thresholds resolve against the samples that finished, so a lost sample
    does not raise the bar for the ones that came back. A cluster that has the
    votes to block is kept even when it is short of the report threshold: a
    run must never fail on a finding it did not show. With the shipped
    defaults that cannot happen, but block and report are configurable
    independently.
    """
    results: Results = []
    for outcome in outcomes:
        if not outcome.samples:
            continue
        consensus = config.for_agent(outcome.agent.slug, finished=outcome.finished)
        clusters = cluster_samples(
            outcome.samples, squash=_squash, min_evidence=_EVIDENCE_MIN_CHARS
        )
        for cluster in clusters:
            cluster[BLOCKS_KEY] = blocks(outcome.agent, cluster, consensus)
        kept = keep_reported(clusters, consensus)
        shown = {id(cluster) for cluster in kept}
        held = [c for c in clusters if c[BLOCKS_KEY] and id(c) not in shown]
        results.append((outcome.agent, kept + held))
    return results


def _failure_class(exc: Exception) -> str:
    """Name the kind of failure for the posted review: a class, never the provider's own text."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == http.HTTPStatus.OK:  # call_model: a 200 that carried no review
            return NO_REVIEW
        label = _STATUS_LABELS.get(status)
        return f"HTTP {status} ({label})" if label else f"HTTP {status}"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return "connection error"
    return "unparseable reply"


def fallback_model(model: str) -> str:
    """The model to ask when ``model`` answers with no review, or "" if there is none.

    GATEHOUSE_FALLBACK_MODEL (environment or env file), then the provider's
    default; EnMaaS has none. Read at call time, like the provider. "" too
    when it is ``model`` itself.
    """
    if vertex.enabled():
        default = vertex.FALLBACK_MODEL
    elif enmaas.enabled():
        default = ""
    else:
        default = FALLBACK_MODELS[0]
    chosen = os.environ.get(FALLBACK_MODEL_ENV, "").strip() or default
    return "" if chosen == model else chosen


async def _call_provider(
    client: httpx.AsyncClient, system_prompt: str, user_prompt: str, model: str, api_key: str
) -> Completion:
    """Send one prompt to the provider GATEHOUSE_PROVIDER selects."""
    if vertex.enabled():
        return await vertex.call_model(client, system_prompt, user_prompt, model)
    if enmaas.enabled():
        return await enmaas.call_model(client, system_prompt, user_prompt, model, api_key)
    return await call_model(client, system_prompt, user_prompt, model, api_key)


async def run_agent(
    client: httpx.AsyncClient,
    agent: Agent,
    *,
    user_prompt: str,
    model: str,
    api_key: str,
    verbose: bool,
    semaphore: asyncio.Semaphore,
    retry_budget: RetryBudget | None = None,
) -> AgentRun:
    """Run a single agent; return its findings, the model's replies, and why it failed.

    Findings are None, and the reason a failure class (see _failure_class),
    only when the agent did not finish. A reply that is no review (null,
    empty, only prose, a refusal) is never taken as clean: its head and stop reason
    are logged, and the fallback model is asked once, or the same model where
    there is none, if retry_budget has a call to spare. When the reply was not
    JSON, the second request says so (JSON_REMINDER). Logs the serving model
    and token usage of every reply, even one whose findings do not parse: the
    tokens were spent either way.
    """
    replies: list[Completion] = []
    findings: list[dict[str, Any]] | None = None
    reason: str | None = None
    fallback = fallback_model(model)
    async with semaphore:
        for attempt in range(PARSE_ATTEMPTS):
            asked = fallback if attempt and fallback else model
            detail = ""
            try:
                reply = await _call_provider(
                    client, agent.system_prompt, user_prompt, asked, api_key
                )
                if asked != model:
                    reply = replace(
                        reply, requested=model, model=reply.model or asked, fell_back=True
                    )
                replies.append(reply)
                print(_usage_line(agent.slug, reply), file=sys.stderr)
                if verbose:
                    print(f"\n--- {agent.name} raw response ---", file=sys.stderr)
                    print(reply.text, file=sys.stderr)
                detail = (
                    f" stop_reason={reply.stop_reason or 'unknown'} reply={reply_head(reply.text)}"
                )
                findings, reason = _parse_findings(reply.text), None
                break
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                reason = _failure_class(exc)
                # call_model has already retried an outage, so asking again would
                # not help. A 200 that carried no review is the model's doing.
                worth_asking = not isinstance(exc, httpx.HTTPError) or reason == NO_REVIEW
                retrying = (
                    worth_asking
                    and attempt + 1 < PARSE_ATTEMPTS
                    and retry_budget is not None
                    and retry_budget.take()
                )
                outcome = f"asking {fallback or 'again'}" if retrying else "did not finish"
                print(f"Error: {agent.name} {outcome}: {exc!r}{detail}", file=sys.stderr)
                if not retrying:
                    break
                if not isinstance(exc, httpx.HTTPError):
                    user_prompt = f"{user_prompt}\n\n{JSON_REMINDER}"
    return AgentRun(agent, findings, replies, reason)


def _merge_parts(runs: list[AgentRun]) -> AgentRun:
    """One sample from the runs over each part of the diff.

    The sample finished only if every part did: a part nobody read is not clean.
    """
    findings: list[dict[str, Any]] = []
    for run in runs:
        findings.extend(run.findings or [])
    unfinished = [run for run in runs if run.findings is None]
    return AgentRun(
        runs[0].agent,
        None if unfinished else findings,
        [reply for run in runs for reply in run.replies],
        unfinished[0].reason if unfinished else None,
    )


def _usage_record(slug: str, reply: Completion) -> dict[str, Any]:
    """One agent's serving model, token counts, cost and fallback flag."""
    prompt, completion, reasoning, cost = reply.tokens()
    return {
        "agent": slug,
        "model": reply.model or reply.requested,
        "prompt": prompt,
        "completion": completion,
        "reasoning": reasoning,
        "cost": cost,
        "fallback": reply.fallback,
    }


def _usage_line(slug: str, reply: Completion) -> str:
    """The stderr log line for one agent's call."""
    r = _usage_record(slug, reply)
    return (
        f"agent={r['agent']} model={r['model']} prompt={r['prompt']} "
        f"completion={r['completion']} reasoning={r['reasoning']} cost=${r['cost']:.4f} "
        f"fallback={'yes' if r['fallback'] else 'no'}"
    )


def _usage_total(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Calls, summed tokens and cost, and fallback count across usage records."""
    return {
        "calls": len(records),
        "prompt": sum(r["prompt"] for r in records),
        "completion": sum(r["completion"] for r in records),
        "reasoning": sum(r["reasoning"] for r in records),
        "cost": sum(r["cost"] for r in records),
        "fallback": sum(1 for r in records if r["fallback"]),
    }


def _write_step_summary(path: str, records: list[dict[str, Any]], total: dict[str, Any]) -> None:
    """Append a per-agent usage table, with a total row, to the GHA step summary."""
    rows = [
        "| Agent | Model | Prompt | Completion | Reasoning | Cost | Fallback |",
        "|---|---|---:|---:|---:|---:|---|",
        *(
            f"| {r['agent']} | {r['model']} | {r['prompt']} | {r['completion']} | "
            f"{r['reasoning']} | ${r['cost']:.4f} | {'yes' if r['fallback'] else 'no'} |"
            for r in records
        ),
        (
            f"| **total** | | {total['prompt']} | {total['completion']} | {total['reasoning']} | "
            f"${total['cost']:.4f} | {total['fallback']}/{total['calls']} |"
        ),
    ]
    try:
        with open(path, "a") as f:
            f.write("### Gatehouse usage\n\n" + "\n".join(rows) + "\n")
    except OSError as e:
        print(f"Warning: could not write step summary {path}: {e}", file=sys.stderr)


def _report_usage(records: list[dict[str, Any]]) -> dict[str, int]:
    """Print the review's usage total; return the count of agents per fallback model."""
    total = _usage_total(records)
    print(
        f"usage: calls={total['calls']} prompt={total['prompt']} "
        f"completion={total['completion']} reasoning={total['reasoning']} "
        f"cost=${total['cost']:.4f} fallback={total['fallback']}/{total['calls']}",
        file=sys.stderr,
    )
    fallbacks: dict[str, int] = {}
    for r in records:
        if r["fallback"]:
            fallbacks[r["model"]] = fallbacks.get(r["model"], 0) + 1
    return fallbacks


def _save_usage(records: list[dict[str, Any]], usage_json: str | None) -> None:
    """Write usage to the GHA step summary (when set) and to usage_json.

    Runs after the review is posted, so a bad usage_json path costs the exit
    status, never the findings. The step summary is cosmetic: a failed write
    only warns.
    """
    total = _usage_total(records)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and records:
        _write_step_summary(summary, records, total)
    if usage_json:
        Path(usage_json).write_text(json.dumps({"agents": records, "total": total}, indent=2))


def _consensus_records(results: Results, config: ConsensusConfig) -> list[dict[str, Any]]:
    """One record per reported finding: who found it, how many samples agreed, what it cost it.

    ``id`` is what makes two runs' findings the same finding — agent, category,
    file and the squashed quote — so two runs over one diff can be compared
    without matching prose or line numbers.
    """
    records: list[dict[str, Any]] = []
    for agent, findings in results:
        consensus = config.for_agent(agent.slug)
        for finding in findings:
            quote = _squash(str(finding.get("evidence", "")))
            records.append(
                {
                    "id": f"{agent.slug}:{finding.get('category', '')}:"
                    f"{finding.get('file', '')}:{quote}",
                    "agent": agent.slug,
                    "category": finding.get("category", ""),
                    "file": finding.get("file", ""),
                    "severity": finding.get("severity", "low"),
                    "confidence": finding.get("confidence", 0),
                    "votes": finding.get(VOTES_KEY, 1),
                    "blockingVotes": finding.get(BLOCKING_VOTES_KEY, 0),
                    "samples": finding.get(SAMPLES_KEY, 1),
                    "report": consensus.report,
                    "block": consensus.block,
                    "blocks": blocks_the_run(finding),
                }
            )
    return records


def _save_consensus(
    results: Results, config: ConsensusConfig, dropped: dict[str, int], path: str | None
) -> None:
    """Write the per-finding vote record to ``path``, with the drop counts beside it."""
    if not path:
        return
    records = _consensus_records(results, config)
    Path(path).write_text(json.dumps({"findings": records, "dropped": dropped}, indent=2) + "\n")


def _incremental_diff(pr_diff: str) -> tuple[str, str] | None:
    """Return (diff, scope line) covering only commits since the last complete review.

    None — review the whole PR — when not in a PR with a known head, when
    there is no earlier complete review, or when head does not descend from
    it. The compare diff is cut to files the PR touches, so merging the base
    branch in does not put the base's own changes up for review.
    """
    head = os.environ.get("GATEHOUSE_HEAD_SHA", "")
    if not head or detect_pr_context() is None:
        print("Full review: no PR head to compare against.", file=sys.stderr)
        return None
    base = fetch_last_reviewed_commit()
    if base is None:
        print("Full review: no earlier complete Gatehouse review.", file=sys.stderr)
        return None
    compared = fetch_compare(base, head)
    if compared is None:
        print(
            f"Full review: {head[:7]} does not build on reviewed {base[:7]}.",
            file=sys.stderr,
        )
        return None
    diff, commits = compared
    diff = restrict_diff(diff, diff_paths(pr_diff))
    noun = "commit" if commits == 1 else "commits"
    scope = f"Reviewed {commits} {noun} since {base[:7]} (incremental)."
    print(scope, file=sys.stderr)
    return diff, scope


async def _review_scope(pr_diff: str, spec: Any, *, incremental: bool) -> tuple[str, str]:
    """Return the diff to review and the scope line for the posted review body.

    The whole PR unless incremental review applies and finds a range; the
    range is filtered by the same ignore spec as the PR diff. The GitHub
    lookups block, so they run in a thread.
    """
    if incremental:
        since = await asyncio.to_thread(_incremental_diff, pr_diff)
        if since is not None:
            return filter_diff(since[0], spec)[0], since[1]
    return pr_diff, "Full review."


async def _run_agents(
    prompts: list[tuple[Agent, list[str]]],
    *,
    model: str,
    api_key: str,
    verbose: bool,
    config: ConsensusConfig,
    concurrency: int,
) -> list[AgentRun]:
    """Run every agent's samples concurrently, at most ``concurrency`` at once.

    One agent with n samples is n independent calls on the same prompt: the
    model's own variation between them is what the tally measures. An agent
    with several prompts reads the diff in parts, and a sample is one call for
    each of them.
    """
    planned = sum(config.samples_for(agent.slug) * len(parts) for agent, parts in prompts)
    retry_budget = RetryBudget(planned)
    async with httpx.AsyncClient() as client:
        semaphore = asyncio.Semaphore(concurrency)

        async def sample(agent: Agent, parts: list[str]) -> AgentRun:
            runs = await asyncio.gather(
                *(
                    run_agent(
                        client,
                        agent,
                        user_prompt=prompt,
                        model=model,
                        api_key=api_key,
                        verbose=verbose,
                        semaphore=semaphore,
                        retry_budget=retry_budget,
                    )
                    for prompt in parts
                )
            )
            return _merge_parts(runs)

        return await asyncio.gather(
            *(
                sample(agent, parts)
                for agent, parts in prompts
                for _ in range(config.samples_for(agent.slug))
            )
        )


def _collect(runs: list[AgentRun]) -> list[AgentOutcome]:
    """Group sample runs by agent and decide which agents finished.

    An agent is unfinished only when fewer than a majority of its samples came
    back, since a timeout is not a dissenting vote. Its reason is the failure
    class of its first failed sample, which is what the review reports.
    """
    order: list[Agent] = []
    samples: dict[str, list[list[dict[str, Any]]]] = {}
    replies: dict[str, list[Completion]] = {}
    reasons: dict[str, list[str]] = {}
    attempts: dict[str, int] = {}
    for run in runs:
        slug = run.agent.slug
        if slug not in samples:
            order.append(run.agent)
            samples[slug], replies[slug], reasons[slug], attempts[slug] = [], [], [], 0
        attempts[slug] += 1
        if run.findings is not None:
            samples[slug].append(run.findings)
        elif run.reason is not None:
            reasons[slug].append(run.reason)
        replies[slug].extend(run.replies)

    outcomes: list[AgentOutcome] = []
    for agent in order:
        slug = agent.slug
        attempted = attempts[slug]
        needed = attempted // 2 + 1
        finished = len(samples[slug])
        reason = reasons[slug][0] if reasons[slug] and finished < needed else None
        if reasons[slug] and reason is None:
            print(
                f"Note: {agent.name} lost {attempted - finished} of {attempted} sample(s) "
                f"({reasons[slug][0]}); {finished} still voted.",
                file=sys.stderr,
            )
        outcomes.append(
            AgentOutcome(
                agent=agent,
                samples=samples[slug] if reason is None else [],
                replies=replies[slug],
                reason=reason,
            )
        )
    return outcomes


def _filtered_diff(
    stdin_diff: str | None, base: str | None, staged: bool
) -> tuple[str, pathspec.GitIgnoreSpec | None, list[str]]:
    """The diff to review, without the files .gatehouse-ignore names; the spec; what it dropped."""
    diff = stdin_diff if stdin_diff is not None else get_git_diff(base, staged)
    spec = parse_ignore(_load_context_file(IGNORE_FILE)) if diff.strip() else None
    diff, ignored = filter_diff(diff, spec)
    if ignored:
        print(f"Ignored {len(ignored)} file(s) per {IGNORE_FILE}.", file=sys.stderr)
    return diff, spec, ignored


async def _empty_diff(*, comment: bool, ignored: bool) -> int:
    """Handle a diff with nothing left to send, before any incremental scoping.

    Every file ignored is nothing to review. With comment and nothing
    ignored, no diff arrived at all: sdlc's `ai` job always sends a non-empty
    diff for a PR that changes anything, so an empty one was lost on the
    way. That is posted as a review marked failed and exits 2, so triage
    holds instead of passing on nothing.
    """
    if ignored or not comment:
        return await _nothing_to_review("No changes to review.", comment=comment)
    print("Error: the PR diff is empty; nothing was reviewed.", file=sys.stderr)
    await post_failed_review("its diff is empty.", os.environ.get("GATEHOUSE_HEAD_SHA", ""))
    return 2


async def _nothing_to_review(note: str, *, comment: bool) -> int:
    """Say there is nothing to review; with comment, post that as a clean review of the head.

    Only for a diff that arrived and left nothing to send: every file
    ignored, or no change since the last complete review. Triage reads the
    review of the head, so such a push must still leave one, or the PR
    holds forever (#161). A post that fails exits 2.
    """
    print(note)
    if comment and not await post_empty_review(note, os.environ.get("GATEHOUSE_HEAD_SHA", "")):
        return _unposted()
    return 0


def _unposted() -> int:
    """Say the review could not be posted, and return 2.

    With --comment, posting is the job: a review job that posted nothing
    must not show green, --advisory or not (#170).
    """
    print("Error: the review could not be posted to the PR.", file=sys.stderr)
    return 2


async def _sendable(diff: str, *, comment: bool) -> str | None:
    """The diff with large deletions elided, or None, after saying why, when it is too large.

    With comment, the refusal is posted as a review marked failed, so triage
    holds the PR instead of passing on an older review, or on none.
    """
    diff, refusal = _measured(diff)
    if not refusal:
        return diff
    print(f"Error: {refusal}", file=sys.stderr)
    if comment:
        await post_failed_review(refusal, os.environ.get("GATEHOUSE_HEAD_SHA", ""))
    return None


def _measured(diff: str) -> tuple[str, str]:
    """The diff with large deletions elided, and why it cannot be sent, or "" when it can.

    Runs before any model is called: an oversize diff is refused here instead
    of being sent to every agent sample and failing upstream.
    """
    try:
        limit = int_from_env(os.environ.get(MAX_DIFF_BYTES_ENV), MAX_DIFF_BYTES_ENV)
    except ConfigError as exc:
        return diff, str(exc)
    if limit is not None and limit <= 0:
        return diff, f"{MAX_DIFF_BYTES_ENV} must be positive, got {limit}"
    diff, elided = elide_deletions(diff)
    if elided:
        print(
            f"Elided {len(elided)} large deleted file(s): {', '.join(elided)}.",
            file=sys.stderr,
        )
    return diff, oversize_message(diff, MAX_DIFF_BYTES if limit is None else limit) or ""


def _agent_prompts(
    agents: list[Agent],
    user_prompt: str,
    *,
    constitution: str | None,
    diff: str,
    styleguide: str | None,
    file_listing: str | None,
    owner: str | None = None,
) -> list[tuple[Agent, list[str]]]:
    """Pair each agent with its prompt; Constitution is skipped without a constitution."""
    prompts: list[tuple[Agent, list[str]]] = []
    for agent in agents:
        if agent.slug != CONSTITUTION.slug:
            prompts.append((agent, [user_prompt]))
        elif constitution:
            prompts.append(
                (
                    agent,
                    [
                        build_constitution_prompt(
                            diff, constitution, styleguide, file_listing, owner
                        )
                    ],
                )
            )
        else:
            print("Skipping Constitution agent: no constitution file found.")
    return prompts


def _split_prompts(
    prompts: list[tuple[Agent, list[str]]],
    config: ConsensusConfig,
    *,
    diff: str,
    styleguide: str | None,
    file_listing: str | None,
    owner: str | None = None,
) -> list[tuple[Agent, list[str]]]:
    """Give each of CHUNKED_AGENTS one prompt per part of a large diff.

    As many parts as the calls the review has left allow, keeping
    RETRY_RESERVE back; with none left, the agent reads the diff whole.
    """
    spare = MAX_TOTAL_CALLS - RETRY_RESERVE
    spare -= config.total_calls([agent.slug for agent, _ in prompts])
    split: list[tuple[Agent, list[str]]] = []
    for agent, whole in prompts:
        samples = config.samples_for(agent.slug)
        parts = [diff]
        if agent.slug in CHUNKED_AGENTS:
            parts = split_diff(diff, 1 + max(0, spare) // samples)
        if len(parts) == 1:
            split.append((agent, whole))
            continue
        spare -= samples * (len(parts) - 1)
        print(f"{agent.name} reads this large diff in {len(parts)} parts.", file=sys.stderr)
        split.append(
            (
                agent,
                [
                    f"{part_note(parts, index)}\n\n"
                    f"{build_user_prompt(part, styleguide, file_listing, owner)}"
                    for index, part in enumerate(parts)
                ],
            )
        )
    return split


async def run_review(
    *,
    base: str | None = None,
    staged: bool = False,
    stdin_diff: str | None = None,
    agent_slugs: list[str] | None = None,
    model: str = DEFAULT_MODEL,
    advisory: bool = False,
    verbose: bool = False,
    api_key: str = "",
    constitution_path: str | None = None,
    comment: bool = False,
    required_low_agents: frozenset[str] = REQUIRED_LOW_AGENTS,
    incremental: bool = False,
    usage_json: str | None = None,
    samples: int | None = None,
    report_votes: int | None = None,
    consensus_json: str | None = None,
) -> int:
    """Run the full review pipeline.

    When comment=True, posts findings as a GitHub PR review after printing.
    Returns exit code (0 clean, 1 blocking, 2 usage error, a diff too large
    to send, or an agent that could not finish). An unfinished agent outranks
    findings, except under --advisory: there it is reported, not raised,
    unless fewer than half of the agents finished. That is no review at all, and exits 2 regardless.
    With comment, a review that could not be posted also exits 2, --advisory or not.
    LOWs from agents named in required_low_agents are exempt from the
    advisory LOW cap, so triage sees every LOW it requires an answer to.

    With incremental=True (and comment=True) on a PR, only the commits since
    the last complete Gatehouse review are reviewed; the given diff is the
    whole PR's, used as the fallback and to anchor comments.

    usage_json, when set, receives each agent's usage record and the total
    as JSON, written after the review is posted.

    consensus_json, when set, receives one record per reported finding: its
    identity, votes, thresholds and whether it blocked, for measuring how
    stable the reviewer is across runs.

    samples overrides the configured sample count for every agent, as
    --samples and GATEHOUSE_SAMPLES do; a bad config exits 2 before any model
    is called. Each agent's samples are clustered and tallied, and every
    reported finding carries how many of them agreed.

    report_votes overrides how many votes a finding needs to be shown, as
    --report-votes and GATEHOUSE_REPORT_VOTES do. It cannot change the
    verdict: a finding with the votes to block is printed either way, so 1
    only adds the low-confidence tail and a higher number only removes
    advisory noise. verbose implies 1 unless report_votes says otherwise.
    """
    diff, spec, ignored = _filtered_diff(stdin_diff, base, staged)
    if not diff.strip():
        return await _empty_diff(comment=comment, ignored=bool(ignored))

    anchors, scope = None, ""
    if comment:
        anchors = right_side_lines(diff)
        diff, scope = await _review_scope(diff, spec, incremental=incremental)
    if not diff.strip():
        return await _nothing_to_review(
            "No changes to review since the last review.", comment=comment
        )
    sendable = await _sendable(diff, comment=comment)
    if sendable is None:
        return 2
    diff = sendable

    ledger_texts = _ledger_texts()
    ledger = _ledger_entries(ledger_texts[0])
    agents = get_agents(agent_slugs)
    settings = _run_settings(agents, samples, report_votes, verbose)
    if settings is None:
        return 2
    config, concurrency = settings
    styleguide = load_styleguide()
    file_listing = filter_listing(get_file_listing(), spec)
    owner = _repo_owner()
    user_prompt = build_user_prompt(diff, styleguide, file_listing, owner)

    constitution = load_constitution(constitution_path)
    prompts = _agent_prompts(
        agents,
        user_prompt,
        constitution=constitution,
        diff=diff,
        styleguide=styleguide,
        file_listing=file_listing,
        owner=owner,
    )
    prompts = _split_prompts(
        prompts,
        config,
        diff=diff,
        styleguide=styleguide,
        file_listing=file_listing,
        owner=owner,
    )

    threads = asyncio.create_task(asyncio.to_thread(fetch_answered_threads)) if comment else None
    raw = await _run_agents(
        prompts,
        model=model,
        api_key=api_key,
        verbose=verbose,
        config=config,
        concurrency=concurrency,
    )
    outcomes = _collect(raw)

    failed = tuple(
        (outcome.agent.name, outcome.reason or "unknown")
        for outcome in outcomes
        if outcome.reason is not None
    )
    usage = [
        _usage_record(outcome.agent.slug, reply)
        for outcome in outcomes
        for reply in outcome.replies
    ]
    fallbacks = _report_usage(usage)

    haystack = _evidence_haystack(diff, styleguide, constitution)
    answered = await threads if threads else []
    all_results, dropped, unplaced = _decide(
        outcomes,
        config,
        ledger,
        haystack,
        answered=answered,
        required_low=required_low_agents,
        anchors=anchors,
        suppressions=_suppressions(*ledger_texts) if comment else [],
    )

    if all_results or not failed:  # with no agent finished, there are no results to call clean
        format_results(all_results)
    _report_ledger(all_results, ledger, dropped["judged"], _file_views(diff))

    has_blocking = _has_blocking_findings(all_results)
    request_changes = has_blocking and not advisory
    exit_code = 1 if request_changes else 0
    if failed:
        names = ", ".join(f"{name} ({reason})" for name, reason in failed)
        print(f"Review incomplete: {names} could not finish.", file=sys.stderr)
        if not advisory or review_failed(len(failed), len(outcomes)):
            exit_code = 2
    print_summary(all_results, exit_code)

    if comment and not await post_pr_review(
        all_results,
        request_changes,
        failed,
        len(ignored),
        **dropped,
        unplaced=unplaced,
        scope=scope,
        fallbacks=fallbacks,
        agent_count=len(outcomes),
        commit_id=os.environ.get("GATEHOUSE_HEAD_SHA", ""),
    ):
        exit_code = _unposted()
    _save_usage(usage, usage_json)
    _save_consensus(all_results, config, dropped, consensus_json)

    return exit_code
