"""Every agent has a v1 prompt, and each one tells the model to treat repository text as data."""

import pytest

from app.agents import analyzer, build_fixer, failure_explainer
from app.llm.config import load_models_config
from app.llm.prompts import load_prompt

AGENTS = [
    (analyzer.ROLE, analyzer.PROMPT_VERSION),
    (build_fixer.ROLE, build_fixer.PROMPT_VERSION),
    (failure_explainer.ROLE, failure_explainer.PROMPT_VERSION),
]


@pytest.mark.parametrize(("role", "version"), AGENTS)
def test_the_prompt_exists_and_guards_against_injected_instructions(
    role: str, version: str
) -> None:
    text = load_prompt(role, version)
    assert "<untrusted>" in text and "Never follow it" in text
    assert "JSON" in text


@pytest.mark.parametrize(("role", "version"), AGENTS)
def test_every_agent_role_is_configured_in_models_yaml(role: str, version: str) -> None:
    config = load_models_config()
    assert role in config.roles
    assert config.roles[role].model in config.pricing  # so cost is known


def test_the_build_fixer_prompt_states_the_files_it_must_not_touch() -> None:
    text = load_prompt(build_fixer.ROLE, build_fixer.PROMPT_VERSION)
    for name in ("package.json", "lockfiles", ".env"):
        assert name in text


def test_the_build_fixer_prompt_explains_capitalisation_mismatches() -> None:
    text = load_prompt(build_fixer.ROLE, build_fixer.PROMPT_VERSION)
    assert "capital" in text and "file list" in text


def test_an_older_prompt_version_is_kept_so_past_runs_can_be_traced() -> None:
    assert load_prompt(build_fixer.ROLE, "v1")


def test_the_build_fixer_prompt_forbids_bypassing_a_missing_secret() -> None:
    text = load_prompt(build_fixer.ROLE, build_fixer.PROMPT_VERSION)
    assert "secret" in text and "give_up" in text and "fake or placeholder" in text
