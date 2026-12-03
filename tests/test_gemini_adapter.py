from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from typer.testing import CliRunner

from evalforge import cli
from evalforge.adapters import GeminiAdapter, MockAdapter, get_adapter
from evalforge.constants import MODEL_PRICING
from evalforge.exceptions import ProviderError
from evalforge.models import DatasetCase, ExperimentSpec, GenerationResult, ModelConfig
from evalforge.reporting.html_reporter import HtmlReporter
from evalforge.runner.executor import Executor
from evalforge.scorers.registry import ScorerRegistry
from evalforge.storage.repository import Repository


def _make_fake_client(response=None, error=None, calls=None):
    """Creates a fake genai.Client replacement supporting `async with client.aio`."""
    calls_list = calls if calls is not None else []

    class FakeAsyncModels:
        async def generate_content(self, *, model, contents, config):
            calls_list.append({"model": model, "contents": contents, "config": config})
            if error is not None:
                raise error
            return response

    class FakeAsyncClient:
        def __init__(self):
            self.models = FakeAsyncModels()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            calls_list.append({"client_init": kwargs})
            self.aio = FakeAsyncClient()

    return FakeClient, calls_list


def test_factory_maps_gemini_explicitly_and_preserves_unknown_fallback(repo):
    adapter = get_adapter("gemini", repository=repo)
    assert isinstance(adapter, GeminiAdapter)
    assert adapter.repository is repo

    adapter_upper = get_adapter("GEMINI")
    assert isinstance(adapter_upper, GeminiAdapter)

    fallback = get_adapter("some-unknown-provider")
    assert isinstance(fallback, MockAdapter)


def test_model_config_defaults_model_for_gemini():
    cfg = ModelConfig(
        id="gemini-default",
        provider="gemini",
        prompt="Question: {{ question }}",
    )
    assert cfg.model == "gemini-3.5-flash-lite"

    cfg_override = ModelConfig(
        id="gemini-custom",
        provider="gemini",
        model="gemini-2.5-flash",
        prompt="Question: {{ question }}",
    )
    assert cfg_override.model == "gemini-2.5-flash"


@pytest.mark.asyncio
async def test_missing_gemini_api_key_raises_actionable_error(monkeypatch, sample_case):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    # Even if GOOGLE_API_KEY is present, GeminiAdapter must read GEMINI_API_KEY only
    monkeypatch.setenv("GOOGLE_API_KEY", "ignored-google-key")

    adapter = GeminiAdapter()
    config = ModelConfig(
        id="cfg-gemini",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        prompt="Question: {{ question }}",
    )

    with pytest.raises(ProviderError) as exc_info:
        await adapter.generate("What is the return policy?", sample_case, config)

    err = exc_info.value
    assert err.provider == "gemini"
    assert err.retryable is False
    assert err.status_code == 401
    assert "GEMINI_API_KEY" in str(err)


@pytest.mark.asyncio
async def test_gemini_adapter_parses_response_usage_and_cost(monkeypatch, sample_case, caplog):
    fake_placeholder = "placeholder-env-value"
    monkeypatch.setenv("GEMINI_API_KEY", fake_placeholder)

    fake_response = genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part(text="Refund within 14 days [doc1#chunk1].")],
                )
            )
        ],
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=1000,
            candidates_token_count=200,
            thoughts_token_count=300,
            total_token_count=1500,
        ),
    )
    FakeClient, calls = _make_fake_client(response=fake_response)
    monkeypatch.setattr("evalforge.adapters.gemini_adapter.genai.Client", FakeClient)

    adapter = GeminiAdapter()
    config = ModelConfig(
        id="cfg-gemini",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        prompt="Question: {{ question }}",
        temperature=0.2,
        max_tokens=256,
    )

    result = await adapter.generate("What is the return policy?", sample_case, config, seed=99)

    assert isinstance(result, GenerationResult)
    assert result.response_text == "Refund within 14 days [doc1#chunk1]."
    assert result.input_tokens == 1000
    assert result.output_tokens == 500  # 200 candidates + 300 thoughts
    assert result.latency_ms >= 0.0
    assert result.error is None
    assert isinstance(result.raw_payload, dict)

    pricing = MODEL_PRICING["gemini-3.5-flash-lite"]
    expected_cost = (1000 / 1_000_000.0) * pricing["input_per_1m"] + (
        500 / 1_000_000.0
    ) * pricing["output_per_1m"]
    assert result.estimated_cost_usd == pytest.approx(expected_cost)

    # Verify SDK client & generate_content call arguments
    assert calls[0]["client_init"]["api_key"] == fake_placeholder
    gen_call = calls[1]
    assert gen_call["model"] == "gemini-3.5-flash-lite"
    assert gen_call["contents"] == "What is the return policy?"
    assert gen_call["config"].temperature == 0.2
    assert gen_call["config"].max_output_tokens == 256
    assert gen_call["config"].seed == 99

    # Ensure key never appears in logs or raw_payload
    assert fake_placeholder not in caplog.text
    assert fake_placeholder not in str(result.raw_payload)


@pytest.mark.asyncio
async def test_gemini_adapter_uses_default_model_and_handles_empty_text_and_unknown_pricing(
    monkeypatch, sample_case
):
    monkeypatch.setenv("GEMINI_API_KEY", "placeholder-env-value")

    fake_response = SimpleNamespace(
        text=None,
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=50,
            thoughts_token_count=None,
        ),
    )
    FakeClient, calls = _make_fake_client(response=fake_response)
    monkeypatch.setattr("evalforge.adapters.gemini_adapter.genai.Client", FakeClient)

    adapter = GeminiAdapter()
    # Explicit unknown model not in MODEL_PRICING
    config = ModelConfig(
        id="cfg-custom",
        provider="gemini",
        model="gemini-unlisted-preview",
        prompt="Question: {{ question }}",
    )
    res = await adapter.generate("Hello", sample_case, config)
    assert res.response_text == ""
    assert res.input_tokens == 100
    assert res.output_tokens == 50
    assert res.estimated_cost_usd == 0.0
    assert calls[1]["model"] == "gemini-unlisted-preview"

    # Empty model string falls back to default gemini-3.5-flash-lite
    calls.clear()
    config_empty_model = ModelConfig.model_construct(
        id="cfg-empty",
        provider="gemini",
        model="",
        prompt="Hello",
        temperature=0.0,
        max_tokens=100,
        parameters={},
    )
    await adapter.generate("Hello", sample_case, config_empty_model)
    assert calls[1]["model"] == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_gemini_adapter_caches_responses_in_repository(monkeypatch, temp_db_path, sample_case):
    monkeypatch.setenv("GEMINI_API_KEY", "placeholder-env-value")
    repo = Repository(temp_db_path)

    fake_response = SimpleNamespace(
        text="Cached Gemini answer",
        usage_metadata=SimpleNamespace(
            prompt_token_count=200,
            candidates_token_count=100,
            thoughts_token_count=0,
        ),
    )
    FakeClient, calls = _make_fake_client(response=fake_response)
    monkeypatch.setattr("evalforge.adapters.gemini_adapter.genai.Client", FakeClient)

    adapter = GeminiAdapter(repository=repo)
    config = ModelConfig(
        id="cfg-cache",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        prompt="Question: {{ question }}",
    )

    first = await adapter.generate("Prompt 1", sample_case, config, seed=42)
    assert len(calls) == 2  # client_init + generate_content

    second = await adapter.generate("Prompt 1", sample_case, config, seed=42)
    assert len(calls) == 2  # no second SDK call
    assert second.response_text == first.response_text
    assert second.input_tokens == 200
    assert second.output_tokens == 100
    assert second.estimated_cost_usd == pytest.approx(first.estimated_cost_usd)
    assert second.raw_payload["cached"] is True

    await repo.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sdk_error,expected_retryable,expected_status",
    [
        (
            genai_errors.ServerError(503, {"error": {"message": "Unavailable", "status": "UNAVAILABLE"}}),
            True,
            503,
        ),
        (
            genai_errors.ClientError(429, {"error": {"message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}}),
            True,
            429,
        ),
        (
            genai_errors.ClientError(400, {"error": {"message": "Invalid argument", "status": "INVALID_ARGUMENT"}}),
            False,
            400,
        ),
        (TimeoutError("deadline exceeded"), True, None),
        (OSError("connection reset"), True, None),
    ],
)
async def test_gemini_adapter_maps_sdk_and_transport_errors(
    monkeypatch, sample_case, sdk_error, expected_retryable, expected_status
):
    monkeypatch.setenv("GEMINI_API_KEY", "placeholder-env-value")
    FakeClient, _ = _make_fake_client(error=sdk_error)
    monkeypatch.setattr("evalforge.adapters.gemini_adapter.genai.Client", FakeClient)

    adapter = GeminiAdapter()
    config = ModelConfig(
        id="cfg-err",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        prompt="Question: {{ question }}",
    )

    with pytest.raises(ProviderError) as exc_info:
        await adapter.generate("Hello", sample_case, config)

    assert exc_info.value.provider == "gemini"
    assert exc_info.value.retryable is expected_retryable
    assert exc_info.value.status_code == expected_status


@pytest.mark.asyncio
async def test_gemini_executor_scorers_and_html_report_end_to_end(
    monkeypatch, temp_db_path, tmp_path
):
    monkeypatch.setenv("GEMINI_API_KEY", "placeholder-env-value")

    dataset_path = tmp_path / "mini.jsonl"
    dataset_path.write_text(
        '{"id": "c1", "input": {"question": "What is the refund window?"}, '
        '"expected": {"contains": ["refund", "14 days"], "relevant_chunk_ids": ["doc1#chunk1"]}}\n',
        encoding="utf-8",
    )

    fake_response = genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part(text="Our policy provides a full refund within 14 days [doc1#chunk1].")],
                )
            )
        ],
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=500,
            candidates_token_count=120,
        ),
    )
    FakeClient, _ = _make_fake_client(response=fake_response)
    monkeypatch.setattr("evalforge.adapters.gemini_adapter.genai.Client", FakeClient)

    spec = ExperimentSpec(
        name="gemini_e2e_mocked",
        cases=str(dataset_path),
        configs=[
            ModelConfig(
                id="gemini-lite",
                provider="gemini",
                model="gemini-3.5-flash-lite",
                prompt="Answer: {{ question }}",
            )
        ],
        scorers=["contains", "citation"],
        spending_cap_usd=1.0,
    )

    repo = Repository(temp_db_path)
    executor = Executor(repo)
    run = await executor.run_experiment(spec)
    scores = await ScorerRegistry.execute_scorers_for_run(run.id, spec, repo)
    html = HtmlReporter.generate_html(run.id, repo)
    await repo.aclose()

    assert run.status == "completed"
    assert run.completed_cases == 1
    assert run.total_cost_usd > 0.0
    assert len(scores) == 2
    assert all(s.passed for s in scores)
    assert "gemini-3.5-flash-lite" in html
    assert "Our policy provides a full refund within 14 days" in html


def test_cli_validate_accepts_gemini_spec(tmp_path):
    spec_file = tmp_path / "gemini_spec.yaml"
    spec_file.write_text(
        """name: gemini_validation_check
cases: datasets/support.jsonl
spending_cap_usd: 1.00
max_concurrency: 2
max_retries: 2
seed: 42

configs:
  - id: gemini_flash_lite
    provider: gemini
    model: gemini-3.5-flash-lite
    prompt: prompts/support_v1.txt
    temperature: 0.0
    max_tokens: 300

scorers:
  - contains
  - citation
""",
        encoding="utf-8",
    )

    cli_runner = CliRunner()
    result = cli_runner.invoke(cli.app, ["validate", str(spec_file)])
    assert result.exit_code == 0
    assert "Specification is valid" in result.output
    assert "provider=gemini" in result.output
    assert "model=gemini-3.5-flash-lite" in result.output
