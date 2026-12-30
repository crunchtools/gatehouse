"""Tests for splitting a large diff into parts."""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import patch

import pytest

from gatehouse.agents import ALL_AGENTS, BUG_HUNTER
from gatehouse.chunks import part_note, split_diff
from gatehouse.config import MAX_TOTAL_CALLS, ConsensusConfig
from gatehouse.diffview import render_diff_view, right_side_lines
from gatehouse.ignore import diff_paths
from gatehouse.llm import Completion
from gatehouse.review import RETRY_RESERVE, _split_prompts, run_review


def _new_file(path: str, lines: int) -> str:
    body = "".join(f"+value_{n} = compute({n}, 'some padding for {path}')\n" for n in range(lines))
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n{body}"
    )


def _edited_file(path: str, hunks: int) -> str:
    text = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    for n in range(hunks):
        start = 1 + n * 10
        text += f"@@ -{start},3 +{start},3 @@\n ctx {n}\n-old {n}\n+new {n}\n ctx\n"
    return text


def _added(diff: str) -> list[str]:
    return [x for x in diff.splitlines() if x.startswith("+") and not x.startswith("+++")]


def test_a_small_diff_or_no_spare_calls_is_one_part() -> None:
    diff = _new_file("a.py", 50)
    assert split_diff(diff, 6) == [diff]
    assert split_diff(diff, 1, limit=100) == [diff]


@pytest.mark.parametrize(
    "diff",
    [
        "".join(_new_file(f"src/m{n}.py", 60) for n in range(20)),
        _new_file("big.py", 1200),
        _edited_file("edited.py", 800),
    ],
    ids=["files", "one hunk", "many hunks"],
)
def test_parts_cover_the_diff_and_keep_line_numbers(diff: str) -> None:
    parts = split_diff(diff, 100, limit=8000)
    assert len(parts) > 1
    assert all(len(part.encode()) <= 8000 for part in parts)
    assert [line for part in parts for line in _added(part)] == _added(diff)
    shown: dict[str, set[int]] = {}
    for part in parts:
        assert render_diff_view(part) is not None
        for path, lines in (right_side_lines(part) or {}).items():
            shown.setdefault(path, set()).update(lines)
    assert shown == right_side_lines(diff)


def test_parts_grow_to_stay_within_max_parts() -> None:
    diff = "".join(_new_file(f"m{n}.py", 60) for n in range(20))
    parts = split_diff(diff, 3, limit=1000)
    assert 1 < len(parts) <= 3
    assert "".join(parts) == diff


def test_a_removal_stays_with_its_replacement() -> None:
    """Split from its replacement, a removed check would read as a deleted protection."""
    removed = "".join(f"-old check {n}\n" for n in range(100))
    added = "".join(f"+new check {n}\n" for n in range(100))
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        f"@@ -1,102 +1,102 @@\n before\n{removed}{added} after\n"
        "\\ No newline at end of file\n"
    )
    parts = split_diff(diff, 100, limit=500)
    assert len(parts) == 2
    assert removed + added in parts[0]
    assert parts[1].endswith("@@ -102,1 +102,1 @@\n after\n\\ No newline at end of file\n")


def test_part_note_names_the_files_elsewhere() -> None:
    note = part_note([_new_file("a.py", 1), _new_file("b.py", 1)], 0)
    assert "Part 1 of 2" in note
    assert "- b.py" in note
    assert "a.py" not in note


BUG = "+    return items[len(items)]  # planted"


def _six_thousand_lines() -> str:
    """A diff that adds over 6,000 lines, with one bug planted in its last file."""
    planted = (
        "diff --git a/src/last.py b/src/last.py\nnew file mode 100644\n--- /dev/null\n"
        f"+++ b/src/last.py\n@@ -0,0 +1,2 @@\n+def last(items):\n{BUG}\n"
    )
    files = [_new_file(f"src/m{n}.py", 300) for n in range(12)]
    return "".join([_new_file("src/big.py", 2600), *files, planted])


async def _review(whole_reply: str, broken_part: str = "") -> tuple[int, list[tuple[str, str]]]:
    """Review the 6k-line diff with a model that answers prose when shown too much."""
    calls: list[tuple[str, str]] = []
    finding = {
        "file": "src/last.py",
        "lineStart": 2,
        "lineEnd": 2,
        "severity": "high",
        "category": "bug",
        "description": "index past the end",
        "suggestion": "use -1",
        "evidence": BUG[1:],
        "confidence": 95,
    }

    async def fake(_c: Any, system: str, prompt: str, *_a: Any) -> Completion:
        calls.append((system, prompt))
        if system != BUG_HUNTER.system_prompt:
            return Completion("[]")
        if "## Part " not in prompt:
            return Completion(whole_reply)
        if broken_part and broken_part in prompt:
            return Completion("No issues found.")
        return Completion(json.dumps([finding]) if BUG[1:] in prompt else "[]")

    with (
        patch("gatehouse.review.fetch_answered_threads", return_value=[]),
        patch("gatehouse.review.get_file_listing", return_value="src/last.py"),
        patch("gatehouse.review.load_styleguide", return_value=None),
        patch("gatehouse.review.load_constitution", return_value="Be good."),
        patch("gatehouse.review.call_model", side_effect=fake),
    ):
        return await run_review(stdin_diff=_six_thousand_lines(), api_key="k"), calls


@pytest.mark.asyncio
async def test_a_6k_line_diff_is_reviewed_with_findings(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole diff in one prompt gets prose back; in parts, the planted bug is found."""
    assert len(_added(_six_thousand_lines())) > 6000
    exit_code, calls = await _review("No issues found.")
    out = capsys.readouterr()
    assert exit_code == 1  # the bug blocks: 3 of 3 samples saw it
    assert "index past the end" in out.out
    assert "Review incomplete" not in out.err
    assert len(calls) <= MAX_TOTAL_CALLS

    hunter = [prompt for system, prompt in calls if system == BUG_HUNTER.system_prompt]
    seen = {m.group(0) for p in hunter if (m := re.search(r"## Part \d+ of \d+", p))}
    assert len(seen) > 1
    assert len(hunter) == 3 * len(seen)
    others = [prompt for system, prompt in calls if system != BUG_HUNTER.system_prompt]
    assert others
    assert not any("## Part " in prompt for prompt in others)


@pytest.mark.asyncio
async def test_a_part_that_never_parses_leaves_the_review_incomplete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Findings from the other parts must not pass off an unread part as clean."""
    exit_code, calls = await _review("[]", broken_part="## Part 1 of")
    assert exit_code == 2
    assert "Bug Hunter (unparseable reply)" in capsys.readouterr().err
    assert len(calls) <= MAX_TOTAL_CALLS


def test_diff_paths_survive_the_split() -> None:
    diff = _six_thousand_lines()
    parts = split_diff(diff, 6)
    assert set().union(*map(diff_paths, parts)) == diff_paths(diff)


@pytest.mark.parametrize(
    ("samples", "most_parts"),
    [(1, 28), (3, 4), (4, 1), (5, 1)],
    ids=["plenty", "a few", "less than a sample", "none"],
)
def test_parts_fit_the_calls_the_other_agents_leave(samples: int, most_parts: int) -> None:
    """Every agent at ``samples``: the Bug Hunter splits only into calls that are spare."""
    config = ConsensusConfig(samples=samples, block="all", report="majority", agents={})
    prompts = [(agent, ["whole"]) for agent in ALL_AGENTS]
    diff = "".join(_new_file(f"m{n}.py", 300) for n in range(100))
    split = _split_prompts(prompts, config, diff=diff, styleguide=None, file_listing=None)
    parts = {agent.slug: len(texts) for agent, texts in split}
    assert parts["bugs"] <= most_parts
    assert (parts["bugs"] > 1) == (most_parts > 1)
    assert all(count == 1 for slug, count in parts.items() if slug != "bugs")
    if parts["bugs"] > 1:
        assert samples * sum(parts.values()) <= MAX_TOTAL_CALLS - RETRY_RESERVE
    else:
        assert dict(split)[BUG_HUNTER] == ["whole"]
