"""Model replies that carry more than one JSON value, or prose around it."""

from __future__ import annotations

import json

import pytest

from gatehouse.review import MAX_QUOTE_REPAIRS, _parse_findings

HIT = {"severity": "high", "confidence": 100, "description": "x"}


def test_single_array() -> None:
    assert _parse_findings(json.dumps([HIT])) == [HIT]


def test_wrapped_object() -> None:
    assert _parse_findings(json.dumps({"findings": [HIT]})) == [HIT]


def test_consecutive_arrays_are_merged() -> None:
    assert _parse_findings("[]\n" + json.dumps([HIT])) == [HIT]


def test_trailing_prose_is_ignored() -> None:
    assert _parse_findings(json.dumps([HIT]) + "\n\nThat's all I found.") == [HIT]


def test_empty_reply_is_unfinished() -> None:
    with pytest.raises(json.JSONDecodeError):
        _parse_findings("   ")


def test_prose_only_is_unfinished() -> None:
    with pytest.raises(json.JSONDecodeError):
        _parse_findings("No issues found.")


def test_non_list_value_is_unfinished() -> None:
    with pytest.raises(TypeError):
        _parse_findings("[] 42")


def test_surrounding_whitespace() -> None:
    assert _parse_findings("\n  " + json.dumps([HIT]) + "  \n\n") == [HIT]


def test_malformed_second_value_is_trailing_text() -> None:
    assert _parse_findings(json.dumps([HIT]) + '\n[{"severity": ') == [HIT]


def test_raw_quotes_in_evidence_are_repaired() -> None:
    # Code quoted from the diff with its quotes unescaped, as in issue #129.
    reply = (
        '[{"severity": "high", "confidence": 100, "description": "x", '
        '"evidence": "if name == "": raise ValueError("bad "name"")"}]'
    )
    assert _parse_findings(reply) == [
        {**HIT, "evidence": 'if name == "": raise ValueError("bad "name"")'}
    ]


def test_raw_quote_before_comma_is_repaired() -> None:
    reply = '[{"severity": "high", "confidence": 100, "description": "a = "b", c = "d""}]'
    assert _parse_findings(reply) == [{**HIT, "description": 'a = "b", c = "d"'}]


def test_unrepairable_reply_is_unfinished() -> None:
    with pytest.raises(json.JSONDecodeError):
        _parse_findings('[{"severity": "high", "confidence": 100,')


def test_repair_gives_up_after_max_quote_repairs() -> None:
    quoted = " ".join(f'"w{i}"' for i in range(MAX_QUOTE_REPAIRS + 1))
    with pytest.raises(json.JSONDecodeError):
        _parse_findings(f'[{{"description": "{quoted}", "confidence": 100}}]')


def test_quoted_key_cannot_rewrite_confidence() -> None:
    # Review of #130: quoted code that reads as a second "confidence" key
    # must not lower a finding below the threshold and drop it.
    reply = (
        '[{"severity": "critical", "confidence": 95, "description": "x", '
        """"evidence": "run_agent(reply='[{"file": "a.py", "confidence": 50}]')"}]"""
    )
    with pytest.raises(json.JSONDecodeError):
        _parse_findings(reply)


def test_quoted_dict_cannot_rewrite_fields() -> None:
    reply = (
        '[{"severity": "high", "confidence": 100, "description": "real", '
        '"evidence": "HIT = {"severity": "high", "confidence": 100, "description": "x"}"}]'
    )
    with pytest.raises(json.JSONDecodeError):
        _parse_findings(reply)


def test_repair_refuses_keys_outside_the_schema() -> None:
    reply = '[{"severity": "high", "confidence": 100, "evidence": "a = "b", "rogue": "c""}]'
    with pytest.raises(json.JSONDecodeError):
        _parse_findings(reply)


def test_unrepaired_reply_keeps_extra_keys() -> None:
    # Strictness applies to repaired text only; a valid reply is read as before.
    assert _parse_findings(json.dumps([{**HIT, "title": "t"}])) == [{**HIT, "title": "t"}]


def test_duplicate_key_in_valid_json_is_unfinished() -> None:
    # Needs no repair: the quoted code closes the string itself.
    reply = (
        '[{"severity": "critical", "confidence": 95, "description": "x", '
        '"evidence": "", "confidence": 50, "x": ""}]'
    )
    with pytest.raises(ValueError, match="repeats a key"):
        _parse_findings(reply)


def test_repair_that_closes_the_array_early_is_unfinished() -> None:
    # The quoted "}] would end the array, leaving the second finding as trailing text.
    reply = (
        '[{"severity": "high", "confidence": 100, "description": "x", '
        '"evidence": "f("a") or x"}]  y"}, '
        '{"severity": "critical", "confidence": 100, "description": "second"}]'
    )
    with pytest.raises(json.JSONDecodeError):
        _parse_findings(reply)


LEAD = "Based on my review of the diff, there is one plausible concern:\n\n"
SECOND = {**HIT, "description": "y"}
UNSURE = {**HIT, "confidence": 50}
UNFINISHED = r"^(No findings in|reply (goes on|quotes JSON|has a json block)|Unterminated string)"


def _block(value: object) -> str:
    return f"```json\n{json.dumps(value, indent=2)}\n```"


@pytest.mark.parametrize(
    "reply",
    [
        LEAD + _block([HIT]),
        LEAD + _block([HIT]).removesuffix("\n```"),  # as review_text leaves it
        LEAD + _block([HIT]) + "\n\nNothing else stood out.",
        LEAD + _block({"findings": [HIT]}),
        LEAD + "```python\nitems[0]\n```\n" + _block([HIT]),
        LEAD + json.dumps([HIT]),
        LEAD + json.dumps([HIT], indent=2) + "\n\nNothing else stood out.",
        LEAD + "See items[0] and `x = []`.\n" + json.dumps({"findings": [HIT]}),
    ],
)
def test_findings_after_prose_are_read(reply: str) -> None:
    assert _parse_findings(reply) == [HIT]


def test_every_block_after_prose_counts() -> None:
    reply = f"First:\n{_block([HIT])}\nAnd also:\n{_block([SECOND])}"
    assert _parse_findings(reply) == [HIT, SECOND]


def test_a_fence_quoted_in_evidence_does_not_end_the_block() -> None:
    finding = {**HIT, "evidence": "```json\n[]\n```"}
    assert _parse_findings(LEAD + _block([finding])) == [finding]


def test_raw_quotes_after_prose_are_repaired() -> None:
    reply = (
        LEAD + '```json\n[{"severity": "high", "confidence": 100, "description": "a "b" c"}]\n```'
    )
    assert _parse_findings(reply) == [{**HIT, "description": 'a "b" c'}]


@pytest.mark.parametrize("empty", ["[]", "```json\n[]\n```", "```json\n[]", _block([UNSURE])])
def test_nothing_to_report_closing_the_prose_is_clean(empty: str) -> None:
    assert _parse_findings(f"The guard holds, so there is nothing to report.\n\n{empty}\n") == []


@pytest.mark.parametrize(
    "reply",
    [
        "The default `x = []` is shared between calls.",
        "The default is now:\n[]\nwhich every call shares.",
        "The fixture is now:\n```json\n[]\n```\nso the loop never runs.",
        "The fixture is now:\n```json\n" + '[{"name": "a", "confidence": 5}]\n```',
        "The fixture is now:\n" + '[{"severity": "high"}]',
        f"The fixture is now:\n{_block([UNSURE])}\nso the loop never runs.",
        f"The fixture is now:\n{json.dumps([UNSURE])}\nso the loop never runs.",
        LEAD + '```json\n[{"severity": "high", "confid',
        LEAD + _block([HIT]) + '\nAnd:\n```json\n[{"severity": "high", "confid',
        LEAD + "```json\n" + json.dumps([HIT]) + '\n[{"severity": \n```',
    ],
    ids=[
        "inline array",
        "quoted array",
        "quoted block",
        "other JSON",
        "no confidence",
        "quoted finding in a block",
        "quoted finding",
        "cut off",
        "second block cut off",
        "damaged block",
    ],
)
def test_prose_quoting_or_breaking_off_json_is_unfinished(reply: str) -> None:
    """Reading any of these as the answer would lose findings or pass as clean."""
    with pytest.raises(ValueError, match=UNFINISHED):
        _parse_findings(reply)
