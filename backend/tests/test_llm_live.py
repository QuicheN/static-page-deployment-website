"""The gateway against the REAL Meta Model API. Skipped unless you opt in.

    RUN_LIVE_LLM=1 uv run pytest tests/test_llm_live.py -s

The key comes from MODEL_API_KEY in the environment or in `.env`. It makes two tiny calls (one per
model in models.yaml), costing a fraction of a cent. It settles what the docs leave open: that
structured output returns usable JSON on both models, that reasoning tokens fit inside the output
cap, and what usage and cost come back.
"""

import os
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.core.config import Settings, get_settings
from app.llm import build_gateway
from app.llm.usage import UsageMeter

KEY = os.environ.get("MODEL_API_KEY") or get_settings().model_api_key

pytestmark = pytest.mark.skipif(
    not (KEY and os.environ.get("RUN_LIVE_LLM") == "1"),
    reason="set RUN_LIVE_LLM=1 and MODEL_API_KEY (environment or .env) to run against the real API",
)


class Greeting(BaseModel):
    word: str
    letters: int


@pytest.mark.parametrize("role", ["analyzer", "failure_explainer"])
async def test_each_configured_model_answers_in_the_requested_shape(
    role: str, tmp_path: Path
) -> None:
    (tmp_path / role).mkdir()
    (tmp_path / role / "live.md").write_text("You answer with JSON only.")
    gateway = build_gateway(Settings(model_api_key=KEY), prompts_dir=tmp_path)
    meter = UsageMeter()

    parsed, usage = await gateway.run(
        role,
        [{"role": "user", "content": "Give me the word 'hello' and how many letters it has."}],
        Greeting,
        "live",
        meter=meter,
    )

    print(
        f"\n{role}: {usage.model} in={usage.input_tokens} out={usage.output_tokens} "
        f"cost={usage.cost_usd} attempts={meter.calls} -> {parsed}"
    )
    assert parsed.word.lower() == "hello" and parsed.letters == 5
    assert usage.input_tokens > 0 and usage.output_tokens > 0
    assert usage.cost_usd is not None and usage.cost_usd > 0
    assert meter.calls == 1, "the first answer should already have matched the schema"
