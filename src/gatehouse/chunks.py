"""Split a large diff into parts one agent call can review.

A model handed several hundred thousand tokens of diff stops following the
output format and answers in prose, which is no review. A diff over
PART_BYTES is cut at file boundaries, then at hunks, then inside a hunk, and
each part is a valid diff with real line numbers.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING

from gatehouse.diffview import HUNK_RE
from gatehouse.ignore import diff_paths, diff_sections, not_hunk
from gatehouse.oversize import section_bytes

if TYPE_CHECKING:
    from collections.abc import Iterator

# About 60k-100k tokens once rendered as BEFORE/AFTER blocks.
PART_BYTES = 128 * 1024
# Room kept in each part for the @@ line a cut hunk is given.
HUNK_HEADER_BYTES = 64


def split_diff(diff: str, max_parts: int, limit: int = PART_BYTES) -> list[str]:
    """The diff in at most ``max_parts`` parts of about ``limit`` bytes, in order.

    The limit grows until the parts fit in ``max_parts``: every part is a paid
    call, and the calls are capped. A part can also exceed it when a single
    replaced block does, since a removal shown without its replacement reads
    as a deleted protection.
    """
    size = len(diff.encode())
    if max_parts < 2 or size <= limit:
        return [diff]
    sections = list(diff_sections(diff))
    while limit < size:
        units = [unit for section in sections for unit in _units(section, limit)]
        parts = _packed(units, limit)
        if len(parts) <= max_parts:
            return ["".join(part) for part in parts]
        limit += limit // 4 + 1
    return [diff]


def _packed(blocks: list[list[str]], limit: int) -> list[list[str]]:
    """Consecutive blocks joined while they stay within ``limit`` bytes."""
    packed: list[list[str]] = []
    size = 0
    for block in blocks:
        added = section_bytes(block)
        if packed and size + added <= limit:
            packed[-1].extend(block)
            size += added
        else:
            packed.append(list(block))
            size = added
    return packed


def _units(section: list[str], limit: int) -> list[list[str]]:
    """A file's section whole, or as several sections under the same header."""
    if section_bytes(section) <= limit or not section[0].startswith("diff --git "):
        return [section]
    header = list(itertools.takewhile(not_hunk, section))
    hunks: list[list[str]] = []
    for line in section[len(header) :]:
        if line.startswith("@@"):
            hunks.append([])
        hunks[-1].append(line)
    room = max(1, limit - section_bytes(header) - HUNK_HEADER_BYTES)
    windows = [window for hunk in hunks for window in _windows(hunk, room)]
    return [[*header, *group] for group in _packed(windows, room)] or [section]


def _windows(hunk: list[str], limit: int) -> Iterator[list[str]]:
    """A hunk cut into hunks of about ``limit`` bytes, each with its own @@ header.

    Cuts only at a context line or inside a run of pure additions, never
    between removed lines and what replaced them.
    """
    match = HUNK_RE.match(hunk[0])
    if match is None or section_bytes(hunk) <= limit:
        yield hunk
        return
    old_start, new_start = int(match.group(1)), int(match.group(3))
    body: list[str] = []
    size = old = new = 0
    removing = False  # a removal was seen since the last context line
    for line in hunk[1:]:
        tag = line[0]
        cuttable = tag == " " or (tag == "+" and not removing)
        added = len(line.encode())
        if body and cuttable and size + added > limit:
            yield [f"@@ -{old_start},{old} +{new_start},{new} @@\n", *body]
            old_start, new_start = old_start + old, new_start + new
            body, size, old, new = [], 0, 0, 0
        body.append(line)
        size += added
        old += tag in " -"
        new += tag in " +"
        removing = tag == "-" or (removing and tag != " ")
    yield [f"@@ -{old_start},{old} +{new_start},{new} @@\n", *body]


def part_note(parts: list[str], index: int) -> str:
    """The prompt section telling an agent which part of the change it is reading."""
    elsewhere = set().union(*(diff_paths(p) for i, p in enumerate(parts) if i != index))
    listed = "\n".join(f"- {path}" for path in sorted(elsewhere))
    return (
        f"## Part {index + 1} of {len(parts)}\n\n"
        "This change is too large to read at once, so it is reviewed in parts and "
        "only this part is shown below. A file may start or stop partway through. "
        "Do NOT report code as missing, undefined, unused, removed without a "
        "replacement or cut off because the rest of it is not shown here.\n\n"
        f"Files changed in the other parts:\n{listed}"
    )
