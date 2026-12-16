import pytest

from app.adapters.retry import RetryingLLM
from app.api_main import _build_llm


@pytest.mark.parametrize("provider", ["groq", "ollama"])
def test_build_llm_wraps_every_provider_in_the_retry_policy(monkeypatch, provider):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")

    assert isinstance(_build_llm(), RetryingLLM)
