"""Tests for agent prompt definitions."""

from __future__ import annotations

import pytest

from gatehouse.agents import (
    AGENT_BY_SLUG,
    ALL_AGENTS,
    ANTI_NOISE,
    CONSISTENCY_CHECK,
    DOCUMENTATION,
    FINDING_SCHEMA,
    TEST_COVERAGE,
    build_constitution_prompt,
    build_user_prompt,
    first_party_section,
    get_agents,
    render_criteria,
)


def test_eight_agents_defined() -> None:
    assert len(ALL_AGENTS) == 8


def test_agent_slugs_unique() -> None:
    slugs = [a.slug for a in ALL_AGENTS]
    assert len(slugs) == len(set(slugs))


def test_all_agents_have_required_fields() -> None:
    for agent in ALL_AGENTS:
        assert agent.name
        assert agent.slug
        assert agent.system_prompt
        assert isinstance(agent.blocking, bool)


def test_blocking_agents() -> None:
    blocking = [a for a in ALL_AGENTS if a.blocking]
    advisory = [a for a in ALL_AGENTS if not a.blocking]
    assert len(blocking) == 5
    assert len(advisory) == 3


def test_blocking_agent_slugs() -> None:
    blocking_slugs = {a.slug for a in ALL_AGENTS if a.blocking}
    assert blocking_slugs == {
        "bugs",
        "security",
        "performance",
        "docs",
        "constitution",
    }


def test_advisory_agent_slugs() -> None:
    advisory_slugs = {a.slug for a in ALL_AGENTS if not a.blocking}
    assert advisory_slugs == {"tests", "consistency", "general"}


def test_get_agents_all() -> None:
    agents = get_agents(None)
    assert len(agents) == 8


def test_get_agents_filtered() -> None:
    agents = get_agents(["bugs", "security"])
    assert len(agents) == 2
    assert agents[0].slug == "bugs"
    assert agents[1].slug == "security"


def test_get_agents_single() -> None:
    agents = get_agents(["performance"])
    assert len(agents) == 1
    assert agents[0].slug == "performance"


def test_get_agents_invalid() -> None:
    with pytest.raises(ValueError, match="Unknown agent"):
        get_agents(["nonexistent"])


def test_build_user_prompt_minimal() -> None:
    prompt = build_user_prompt("diff content", None, None)
    assert "diff content" in prompt
    assert "Git Diff" in prompt


def test_build_user_prompt_no_styleguide_section() -> None:
    prompt = build_user_prompt("diff", None, None)
    assert "Styleguide" not in prompt


def test_build_user_prompt_with_styleguide() -> None:
    prompt = build_user_prompt("diff", "my style rules", None)
    assert "my style rules" in prompt
    assert "Styleguide" in prompt


def test_build_user_prompt_with_file_listing() -> None:
    prompt = build_user_prompt("diff", None, "src/main.py\nREADME.md")
    assert "src/main.py" in prompt
    assert "File Listing" in prompt


def test_build_user_prompt_with_all_context() -> None:
    prompt = build_user_prompt("diff", "rules", "files")
    assert "rules" in prompt
    assert "files" in prompt
    assert "diff" in prompt


def test_build_constitution_prompt() -> None:
    prompt = build_constitution_prompt("diff", "rules", None, None)
    assert "rules" in prompt
    assert "Constitution" in prompt
    assert "diff" in prompt


def test_build_constitution_prompt_with_context() -> None:
    prompt = build_constitution_prompt("diff", "rules", "style", "files")
    assert "Constitution" in prompt
    assert "rules" in prompt
    assert "style" in prompt
    assert "files" in prompt
    assert "diff" in prompt


def test_constitution_agent_reviews_amendments_as_amendments() -> None:
    """An amendment used to be flagged critical for contradicting the rule it replaced."""
    from gatehouse.agents import CONSTITUTION

    assert "amendment" in CONSTITUTION.system_prompt
    assert "Do NOT flag an amendment" in CONSTITUTION.system_prompt
    assert "today's date" in CONSTITUTION.system_prompt
    # Both sides: the amendment is still reviewed, and nothing else escapes.
    assert "contradict each other or the code" in CONSTITUTION.system_prompt
    assert "still judged by the constitution in force" in CONSTITUTION.system_prompt


def test_constitution_agent_allows_exception_for_already_locked_package() -> None:
    """A pip-audit exception for a package already locked on main was flagged critical under S3."""
    from gatehouse.agents import CONSTITUTION

    prompt = CONSTITUTION.system_prompt
    assert "pip-audit" in prompt
    assert "already locked on the base branch" in prompt
    assert "Do NOT flag such an exception" in prompt
    # Both sides: bringing the package in, or an exception with no expiry, is still judged.
    assert "adds that package to a lockfile or changes its locked version" in prompt
    assert "no reason or no expiry" in prompt


def test_audit_exception_rule_is_constitution_only() -> None:
    for agent in ALL_AGENTS:
        if agent.slug != "constitution":
            assert "AUDIT EXCEPTIONS" not in agent.system_prompt


def test_agent_prompts_contain_anti_noise() -> None:
    for agent in ALL_AGENTS:
        assert "Do NOT flag" in agent.system_prompt


def test_anti_noise_forbids_unseen_version_claims() -> None:
    """Dependabot bumps to majors past the model's cutoff were flagged as missing tags."""
    for agent in ALL_AGENTS:
        assert "does not exist or is not" in agent.system_prompt


def test_anti_noise_includes_diff_direction_awareness() -> None:
    for agent in ALL_AGENTS:
        assert "Fixes being applied" in agent.system_prompt


def test_agent_prompts_contain_output_schema() -> None:
    for agent in ALL_AGENTS:
        assert "JSON array" in agent.system_prompt
        assert "confidence" in agent.system_prompt


def test_agent_prompts_contain_scope() -> None:
    for agent in ALL_AGENTS:
        assert "SCOPE" in agent.system_prompt


def test_security_agent_detects_workflow_exfiltration() -> None:
    prompt = AGENT_BY_SLUG["security"].system_prompt
    assert "workflows" in prompt
    assert "secrets" in prompt
    assert "exfiltration" in prompt
    assert "pull_request_target" in prompt
    assert "CRITICAL" in prompt


def test_agent_by_slug_lookup() -> None:
    assert AGENT_BY_SLUG["bugs"].name == "Bug Hunter"
    assert AGENT_BY_SLUG["security"].name == "Security Scan"
    assert AGENT_BY_SLUG["performance"].name == "Performance Check"
    assert AGENT_BY_SLUG["consistency"].name == "Consistency Check"
    assert AGENT_BY_SLUG["tests"].name == "Test Coverage"
    assert AGENT_BY_SLUG["docs"].name == "Documentation"
    assert AGENT_BY_SLUG["constitution"].name == "Constitution"
    assert AGENT_BY_SLUG["general"].name == "General Review"


def test_diff_section_structured_when_parseable() -> None:
    diff = (
        "diff --git a/f.py b/f.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/f.py\n"
        "+++ b/f.py\n"
        "@@ -1 +1 @@\n"
        "-old_line\n"
        "+new_line\n"
    )
    prompt = build_user_prompt(diff, None, None)
    assert "Code Changes to Review" in prompt
    assert "BEFORE" in prompt
    assert "AFTER" in prompt
    assert "```diff" not in prompt


def test_diff_section_falls_back_to_raw_diff() -> None:
    prompt = build_user_prompt("not a parseable diff", None, None)
    assert "Git Diff to Review" in prompt
    assert "```diff" in prompt
    assert "not a parseable diff" in prompt


def test_documentation_does_not_solicit_private_helper_docstrings() -> None:
    prompt = DOCUMENTATION.system_prompt
    assert "internal helpers or simple wrappers" not in prompt
    assert "- low:" not in prompt
    assert "leading underscore" in prompt


def test_consistency_findings_must_cite_their_counterpart() -> None:
    assert "file:line" in CONSISTENCY_CHECK.system_prompt


def test_build_user_prompt_without_owner_has_no_repository_block() -> None:
    assert "## Repository" not in build_user_prompt("diff", None, None)


def test_build_user_prompt_leads_with_first_party_rule() -> None:
    prompt = build_user_prompt("diff", "rules", None, "crunchtools")
    assert prompt.startswith("## Repository")
    assert "`crunchtools/`" in prompt
    assert "FIRST-PARTY RULE" in prompt


def test_build_constitution_prompt_leads_with_first_party_rule() -> None:
    prompt = build_constitution_prompt("diff", "the law", None, None, "crunchtools")
    assert prompt.startswith("## Repository")
    assert prompt.index("## Repository") < prompt.index("## Project Constitution")


def test_build_constitution_prompt_without_owner() -> None:
    prompt = build_constitution_prompt("diff", "the law", None, None)
    assert prompt.startswith("## Project Constitution")


def test_first_party_rule_keeps_third_party_and_owner_changes_in_scope() -> None:
    section = first_party_section("acme")
    assert "major tag" in section
    assert "still in scope" in section
    assert "any other owner is judged as before" in section
    assert "changes from `acme/` to another owner is still a finding" in section


def test_tests_agent_skips_ci_configuration() -> None:
    assert "Do NOT ask for tests of CI configuration" in TEST_COVERAGE.system_prompt


def test_printed_criteria_are_the_text_the_model_is_sent() -> None:
    """Nothing between the role and the output format may be missing from the printout."""
    printed = render_criteria(list(ALL_AGENTS))
    for agent in ALL_AGENTS:
        sent = agent.system_prompt.removeprefix(agent.role).removesuffix(FINDING_SCHEMA).strip()
        criteria = sent.removesuffix(ANTI_NOISE).strip()
        assert sent.endswith(ANTI_NOISE)
        assert f"## {agent.name} ({agent.slug})\n\n{criteria}\n\n## " in printed
    assert printed.count(ANTI_NOISE) == 1


def test_every_agent_states_what_it_reviews_and_rejects() -> None:
    for agent in ALL_AGENTS:
        assert agent.criteria.startswith("SCOPE: ")
        assert "\nSEVERITY" in agent.criteria
