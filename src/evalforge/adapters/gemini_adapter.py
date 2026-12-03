import hashlib
import json
import os
import time
from typing import Any, Optional

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from evalforge.adapters.base import ProviderAdapter
from evalforge.constants import MODEL_PRICING
from evalforge.exceptions import ProviderError
from evalforge.logger import get_logger
from evalforge.models import DatasetCase, GenerationResult, ModelConfig
from evalforge.storage.repository import Repository

logger = get_logger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


class GeminiAdapter(ProviderAdapter):
    """Adapter for the Google Gemini Developer API using the official google-genai SDK.

    Includes request hash caching, normalized token usage (including thinking tokens),
    pricing calculations, and provider error mapping.
    """

    DEFAULT_MODEL = DEFAULT_GEMINI_MODEL

    def __init__(
        self,
        api_key: Optional[str] = None,
        default_model: str = DEFAULT_GEMINI_MODEL,
        repository: Optional[Repository] = None,
        timeout_ms: int = 30_000,
    ):
        raw_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self.api_key = raw_key.strip()
        self.default_model = default_model
        self.repository = repository
        self.timeout_ms = timeout_ms

    def _compute_request_hash(
        self,
        model: str,
        prompt: str,
        temperature: float,
        max_tokens: int,
        seed: int,
    ) -> str:
        payload = json.dumps(
            {
                "provider": "gemini",
                "model": model,
                "prompt": prompt,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "seed": seed,
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _extract_usage(response: Any) -> tuple[int, int]:
        usage = getattr(response, "usage_metadata", None)
        if not usage:
            return 0, 0
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        candidates_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        thoughts_tokens = int(getattr(usage, "thoughts_token_count", 0) or 0)
        return input_tokens, candidates_tokens + thoughts_tokens

    @staticmethod
    def _calculate_cost(model_name: str, input_tokens: int, output_tokens: int) -> float:
        pricing = MODEL_PRICING.get(model_name)
        if pricing is None:
            return 0.0
        return (input_tokens / 1_000_000.0) * pricing["input_per_1m"] + (
            output_tokens / 1_000_000.0
        ) * pricing["output_per_1m"]

    @staticmethod
    def _serialize_raw_payload(response: Any, model_name: str, text: str, in_toks: int, out_toks: int) -> dict[str, Any]:
        if hasattr(response, "model_dump"):
            dumped = response.model_dump(mode="json")
            if isinstance(dumped, dict):
                return dumped
        return {
            "model": model_name,
            "text": text,
            "usage_metadata": {
                "prompt_token_count": in_toks,
                "candidates_token_count": out_toks,
            },
        }

    async def generate(
        self,
        prompt: str,
        case: DatasetCase,
        config: ModelConfig,
        seed: int = 42,
    ) -> GenerationResult:
        model_name = config.model or self.default_model
        req_hash = self._compute_request_hash(
            model_name, prompt, config.temperature, config.max_tokens, seed
        )

        # Check repository cache
        if self.repository:
            cached = self.repository.get_cached_response(req_hash)
            if cached:
                logger.info("Cache hit for request hash %s (case %s)", req_hash[:8], case.id)
                return GenerationResult(
                    response_text=cached["response_text"],
                    input_tokens=cached.get("input_tokens", 0),
                    output_tokens=cached.get("output_tokens", 0),
                    latency_ms=cached.get("latency_ms", 1.0),
                    estimated_cost_usd=cached.get("estimated_cost_usd", 0.0),
                    raw_payload={"cached": True, "request_hash": req_hash},
                )

        if not self.api_key:
            raise ProviderError(
                "GEMINI_API_KEY environment variable not configured. "
                "Set GEMINI_API_KEY to a valid Google Gemini API key.",
                provider="gemini",
                retryable=False,
                status_code=401,
            )

        gen_config = genai_types.GenerateContentConfig(
            temperature=config.temperature,
            max_output_tokens=config.max_tokens,
            seed=seed,
        )
        client = genai.Client(
            api_key=self.api_key,
            http_options=genai_types.HttpOptions(timeout=self.timeout_ms),
        )

        start_time = time.perf_counter()
        try:
            aio_client = client.aio
            if hasattr(aio_client, "__aenter__"):
                async with aio_client as aclient:
                    response = await aclient.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=gen_config,
                    )
            else:
                response = await aio_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=gen_config,
                )
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        except genai_errors.APIError as e:
            status_code = getattr(e, "code", None)
            retryable = status_code == 429 or (status_code is not None and status_code >= 500)
            raise ProviderError(
                f"Gemini API error ({status_code}): {e}",
                provider="gemini",
                retryable=retryable,
                status_code=status_code,
            ) from e
        except (TimeoutError, httpx.TimeoutException) as e:
            raise ProviderError(
                f"Request timeout: {e}",
                provider="gemini",
                retryable=True,
            ) from e
        except (OSError, httpx.RequestError) as e:
            raise ProviderError(
                f"Connection error: {e}",
                provider="gemini",
                retryable=True,
            ) from e

        text = response.text or ""
        in_toks, out_toks = self._extract_usage(response)
        cost = self._calculate_cost(model_name, in_toks, out_toks)
        raw_payload = self._serialize_raw_payload(response, model_name, text, in_toks, out_toks)

        gen_res = GenerationResult(
            response_text=text,
            input_tokens=in_toks,
            output_tokens=out_toks,
            latency_ms=elapsed_ms,
            estimated_cost_usd=cost,
            raw_payload=raw_payload,
        )

        # Cache in repository
        if self.repository:
            await self.repository.set_cached_response(
                req_hash,
                {
                    "response_text": text,
                    "input_tokens": in_toks,
                    "output_tokens": out_toks,
                    "latency_ms": elapsed_ms,
                    "estimated_cost_usd": cost,
                },
            )

        return gen_res
