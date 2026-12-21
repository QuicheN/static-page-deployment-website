from decimal import Decimal
from pathlib import Path

import pytest

from app.llm.config import DEFAULT_MODELS_PATH, load_models_config
from app.llm.errors import LlmConfigError
from app.llm.prompts import PROMPTS_DIR, load_prompt

VALID = """
providers:
  p: {sdk: openai, base_url_env: A, api_key_env: B}
roles:
  r: {provider: p, model: m, max_output_tokens: 100}
budgets: {max_tokens_per_run: 1000}
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(text)
    return path


def test_the_shipped_models_yaml_is_valid_and_matches_the_plan() -> None:
    config = load_models_config()
    assert set(config.roles) == {"analyzer", "build_fixer", "failure_explainer"}
    assert config.roles["analyzer"].model == "muse-spark-1.3"
    assert config.roles["analyzer"].max_output_tokens == 4000
    assert config.roles["failure_explainer"].model == "muse-ember-1.1"
    assert config.roles["failure_explainer"].max_output_tokens == 1000
    assert config.budgets.max_tokens_per_run == 200_000
    assert config.providers["meta"].default_base_url == "https://api.meta.ai/v1"
    # Every model a role uses has a price, so cost is recorded for all of them.
    assert {r.model for r in config.roles.values()} <= set(config.pricing)


def test_prices_are_exact_decimals_not_floats() -> None:
    price = load_models_config().pricing["muse-spark-1.3"]
    assert price.input_per_mtok == Decimal("1.25") and price.output_per_mtok == Decimal("4.25")
    ember = load_models_config().pricing["muse-ember-1.1"]
    assert ember.input_per_mtok == Decimal("0.07") and ember.output_per_mtok == Decimal("0.35")
    assert ember.long_context is None  # 1.1 has no long-context premium


def test_a_valid_minimal_config_loads(tmp_path: Path) -> None:
    config = load_models_config(write(tmp_path, VALID))
    assert config.roles["r"].reasoning_effort is None and config.pricing == {}


def test_a_role_with_an_unknown_provider_is_rejected(tmp_path: Path) -> None:
    text = VALID.replace("{provider: p,", "{provider: nope,")
    with pytest.raises(LlmConfigError, match="unknown provider 'nope'"):
        load_models_config(write(tmp_path, text))


def test_a_fallback_or_escalation_to_an_unknown_role_is_rejected(tmp_path: Path) -> None:
    text = VALID.replace("max_output_tokens: 100}", "max_output_tokens: 100, fallback: ghost}")
    with pytest.raises(LlmConfigError, match="unknown role 'ghost'"):
        load_models_config(write(tmp_path, text))


@pytest.mark.parametrize(
    "text",
    [
        VALID.replace("max_output_tokens: 100", "max_output_tokens: 0"),
        VALID.replace("max_tokens_per_run: 1000", "max_tokens_per_run: -5"),
        VALID.replace("sdk: openai", "sdk: carrier-pigeon"),
        VALID.replace("max_output_tokens: 100}", "max_output_tokens: 100, reasoning_effort: none}"),
        "roles: {}",
        "- just\n- a list",
    ],
)
def test_bad_values_fail_loudly(tmp_path: Path, text: str) -> None:
    with pytest.raises(LlmConfigError, match="invalid"):
        load_models_config(write(tmp_path, text))


def test_unreadable_and_non_yaml_files_give_readable_errors(tmp_path: Path) -> None:
    with pytest.raises(LlmConfigError, match="Cannot read"):
        load_models_config(tmp_path / "missing.yaml")
    with pytest.raises(LlmConfigError, match="not valid YAML"):
        load_models_config(write(tmp_path, "a: [unclosed"))


def test_the_default_path_is_the_file_in_backend() -> None:
    assert DEFAULT_MODELS_PATH.name == "models.yaml" and DEFAULT_MODELS_PATH.exists()


# ---- prompts ---------------------------------------------------------------------------


def test_loads_a_prompt_by_role_and_version(tmp_path: Path) -> None:
    (tmp_path / "analyzer").mkdir()
    (tmp_path / "analyzer" / "v2.md").write_text("Be careful.\n")
    assert load_prompt("analyzer", "v2", tmp_path) == "Be careful.\n"


@pytest.mark.parametrize(
    ("role", "version"),
    [("analyzer", "v9"), ("ghost", "v1"), ("analyzer", "../v1"), ("../x", "v1"), ("a/b", "v1"),
     ("analyzer", ""), ("analyzer", "v1.md/.."), ("analyzer", "/etc/passwd")],
)  # fmt: skip
def test_missing_or_unsafe_prompt_names_are_refused(
    tmp_path: Path, role: str, version: str
) -> None:
    (tmp_path / "analyzer").mkdir()
    (tmp_path / "analyzer" / "v1.md").write_text("x")
    (tmp_path / "secret.md").write_text("do not read")
    with pytest.raises(LlmConfigError):
        load_prompt(role, version, tmp_path)


def test_an_empty_prompt_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "analyzer").mkdir()
    (tmp_path / "analyzer" / "v1.md").write_text("  \n")
    with pytest.raises(LlmConfigError, match="empty"):
        load_prompt("analyzer", "v1", tmp_path)


def test_prompt_folders_exist_for_every_configured_role() -> None:
    for role in load_models_config().roles:
        assert (PROMPTS_DIR / role).is_dir()
