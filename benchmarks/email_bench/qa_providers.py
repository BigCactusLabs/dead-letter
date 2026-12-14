"""Pure-stdlib HTTP clients for the optional downstream QA track.

Nothing in this module opens a socket on import. Requests go through an
injectable :data:`HttpTransport`; the default :func:`urllib_transport` is used
only by ``email-bench qa run --live``. API keys are read from the environment
at request time and are never returned, logged, or embedded in error strings.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal
import json
import os
import re
from typing import Any, Callable
import urllib.error
import urllib.request

HttpTransport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
API_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
MAX_OUTPUT_TOKENS = 256
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_SECONDS = 60.0
PRICING_VERIFIED = "2026-12-13"
_PER_TOKENS = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")
# Anthropic prompt-cache multipliers on the base input price (cache reads 0.1x,
# 5-minute cache writes 1.25x). The QA prompts never request caching, so these
# only matter if a provider reports cache usage anyway.
_CACHE_READ_MULTIPLIER = Decimal("0.1")
_CACHE_WRITE_MULTIPLIER = Decimal("1.25")

# The answer schema carries no gold values: every question gets the same shape.
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": ["string", "null"]}},
    "required": ["answer"],
    "additionalProperties": False,
}

CALL_STATUSES = ("ok", "refused", "invalid_schema", "api_error")


@dataclass(frozen=True)
class ModelPricing:
    """Exact USD prices per 1,000,000 tokens for one pinned model id."""

    model: str
    provider: str
    input: Decimal
    output: Decimal
    batch_input: Decimal
    batch_output: Decimal
    fixed_weight_snapshot: bool
    notes: str = ""

    def as_json(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "provider": self.provider,
            "input_per_mtok": str(self.input),
            "output_per_mtok": str(self.output),
            "batch_input_per_mtok": str(self.batch_input),
            "batch_output_per_mtok": str(self.batch_output),
            "fixed_weight_snapshot": self.fixed_weight_snapshot,
            "notes": self.notes,
        }


MODEL_PRICING: dict[str, ModelPricing] = {
    "claude-haiku-5-5": ModelPricing(
        model="claude-haiku-5-5",
        provider="anthropic",
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        batch_input=Decimal("0.05"),
        batch_output=Decimal("0.25"),
        fixed_weight_snapshot=True,
        notes="Anthropic fixed-weight dateless snapshot (<=100k input); omit temperature/top_p/top_k",
    ),
    "claude-sonnet-5-5": ModelPricing(
        model="claude-sonnet-5-5",
        provider="anthropic",
        input=Decimal("2.00"),
        output=Decimal("10.00"),
        batch_input=Decimal("1.00"),
        batch_output=Decimal("5.00"),
        fixed_weight_snapshot=True,
    ),
    "gpt-5.4-mini-2026-03-17": ModelPricing(
        model="gpt-5.4-mini-2026-03-17",
        provider="openai",
        input=Decimal("0.75"),
        output=Decimal("4.50"),
        batch_input=Decimal("0.375"),
        batch_output=Decimal("2.25"),
        fixed_weight_snapshot=True,
    ),
    "gpt-6-luna": ModelPricing(
        model="gpt-6-luna",
        provider="openai",
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        batch_input=Decimal("0.05"),
        batch_output=Decimal("0.25"),
        fixed_weight_snapshot=False,
    ),
}
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_MODEL_BY_PROVIDER = {"anthropic": "claude-haiku-5-5", "openai": "gpt-5.4-mini-2026-03-17"}


@dataclass
class CallResult:
    """Outcome of one provider call; every field is safe to persist (no credentials)."""

    call_status: str
    parsed_answer: str | None = None
    raw_text: str | None = None
    request_id: str | None = None
    observed_model: str | None = None
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cost_usd: str = "0.000000"
    error: str | None = None
    http_status: int | None = None

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


class MissingApiKeyError(RuntimeError):
    """The provider's API key environment variable is unset or empty."""


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST ``body`` with :mod:`urllib.request`; HTTP errors come back as ``(code, body)``."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URLs
            return int(response.status), response.read()
    except urllib.error.HTTPError as err:
        try:
            data = err.read()
        except OSError:
            data = b""
        return int(err.code), data


_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    re.compile(r"sk-proj-[A-Za-z0-9_\-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(x-api-key|authorization)\s*[:=]\s*\S+"),
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")


def sanitize_error(text: str, secrets: tuple[str, ...] = (), limit: int = 200) -> str:
    """Collapse control characters, redact credentials and cap length."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    text = _CONTROL_CHARS.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def _usd(tokens: int, per_mtok: Decimal) -> Decimal:
    return Decimal(int(tokens)) * per_mtok / _PER_TOKENS


def compute_cost(
    pricing: ModelPricing,
    input_tokens: int,
    output_tokens: int,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    *,
    batch: bool = False,
) -> Decimal:
    """Exact USD cost for observed usage, quantized to 6 decimal places."""
    in_price = pricing.batch_input if batch else pricing.input
    out_price = pricing.batch_output if batch else pricing.output
    total = (
        _usd(input_tokens, in_price)
        + _usd(output_tokens, out_price)
        + _usd(cache_read_input_tokens, in_price * _CACHE_READ_MULTIPLIER)
        + _usd(cache_creation_input_tokens, in_price * _CACHE_WRITE_MULTIPLIER)
    )
    return total.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP)


def format_usd(value: Decimal) -> str:
    return str(value.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP))


def parse_answer_json(text: str) -> tuple[bool, str | None]:
    """Strictly parse ``{"answer": string | null}``; return (valid, answer)."""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return False, None
    if not isinstance(obj, dict) or set(obj.keys()) != {"answer"}:
        return False, None
    answer = obj["answer"]
    if answer is not None and not isinstance(answer, str):
        return False, None
    return True, answer


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _api_key(provider: str) -> str:
    env = API_KEY_ENV[provider]
    key = os.environ.get(env, "")
    if not key.strip():
        raise MissingApiKeyError(f"{env} is not set")
    return key.strip()


def _http_error(status: int, data: bytes, key: str) -> str:
    snippet = data[:400].decode("utf-8", errors="replace")
    return f"HTTP {status}: {sanitize_error(snippet, (key,))}"


# --- Anthropic Messages API ---------------------------------------------------


def build_anthropic_body(model: str, system: str, user: str, effort: str = DEFAULT_EFFORT) -> dict[str, Any]:
    """Messages API body; never carries temperature/top_p/top_k."""
    return {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": ANSWER_SCHEMA},
        },
    }


def parse_anthropic_response(status: int, data: bytes, pricing: ModelPricing, key: str = "") -> CallResult:
    if status != 200:
        return CallResult(call_status="api_error", error=_http_error(status, data, key), http_status=status)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return CallResult(call_status="api_error", error="HTTP 200: response body is not JSON", http_status=status)
    if not isinstance(payload, dict):
        return CallResult(call_status="api_error", error="HTTP 200: response body is not an object", http_status=status)
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    result = CallResult(
        call_status="ok",
        request_id=_str_or_none(payload.get("id")),
        observed_model=_str_or_none(payload.get("model")),
        stop_reason=_str_or_none(payload.get("stop_reason")),
        input_tokens=_int(usage.get("input_tokens")),
        output_tokens=_int(usage.get("output_tokens")),
        cache_read_input_tokens=_int(usage.get("cache_read_input_tokens")),
        cache_creation_input_tokens=_int(usage.get("cache_creation_input_tokens")),
        http_status=status,
    )
    result.cost_usd = format_usd(
        compute_cost(
            pricing,
            result.input_tokens,
            result.output_tokens,
            result.cache_read_input_tokens,
            result.cache_creation_input_tokens,
        )
    )
    content = payload.get("content")
    blocks = content if isinstance(content, list) else []
    text = "".join(
        block["text"]
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    result.raw_text = text
    if result.stop_reason == "refusal":
        result.call_status = "refused"
        return result
    valid, answer = parse_answer_json(text)
    if not valid:
        result.call_status = "invalid_schema"
        return result
    result.parsed_answer = answer
    return result


def call_anthropic(
    model: str,
    system: str,
    user: str,
    *,
    effort: str = DEFAULT_EFFORT,
    transport: HttpTransport = urllib_transport,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> CallResult:
    pricing = MODEL_PRICING[model]
    key = _api_key("anthropic")
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    body = json.dumps(build_anthropic_body(model, system, user, effort), ensure_ascii=False).encode("utf-8")
    try:
        status, data = transport(ANTHROPIC_URL, headers, body, timeout)
    except Exception as exc:  # noqa: BLE001 - every transport failure is a recorded api_error
        return CallResult(call_status="api_error", error=sanitize_error(f"{type(exc).__name__}: {exc}", (key,)))
    return parse_anthropic_response(status, data, pricing, key)


# --- OpenAI Chat Completions API ---------------------------------------------


def build_openai_body(model: str, system: str, user: str) -> dict[str, Any]:
    return {
        "model": model,
        "max_completion_tokens": MAX_OUTPUT_TOKENS,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "qa_answer", "strict": True, "schema": ANSWER_SCHEMA},
        },
    }


def parse_openai_response(status: int, data: bytes, pricing: ModelPricing, key: str = "") -> CallResult:
    if status != 200:
        return CallResult(call_status="api_error", error=_http_error(status, data, key), http_status=status)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return CallResult(call_status="api_error", error="HTTP 200: response body is not JSON", http_status=status)
    if not isinstance(payload, dict):
        return CallResult(call_status="api_error", error="HTTP 200: response body is not an object", http_status=status)
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    choices = payload.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    result = CallResult(
        call_status="ok",
        request_id=_str_or_none(payload.get("id")),
        observed_model=_str_or_none(payload.get("model")),
        stop_reason=_str_or_none(choice.get("finish_reason")),
        input_tokens=_int(usage.get("prompt_tokens")),
        output_tokens=_int(usage.get("completion_tokens")),
        http_status=status,
    )
    result.cost_usd = format_usd(compute_cost(pricing, result.input_tokens, result.output_tokens))
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal:
        result.call_status = "refused"
        result.raw_text = refusal
        return result
    text = message.get("content")
    result.raw_text = text if isinstance(text, str) else None
    valid, answer = parse_answer_json(text) if isinstance(text, str) else (False, None)
    if not valid:
        result.call_status = "invalid_schema"
        return result
    result.parsed_answer = answer
    return result


def call_openai(
    model: str,
    system: str,
    user: str,
    *,
    transport: HttpTransport = urllib_transport,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> CallResult:
    pricing = MODEL_PRICING[model]
    key = _api_key("openai")
    headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
    body = json.dumps(build_openai_body(model, system, user), ensure_ascii=False).encode("utf-8")
    try:
        status, data = transport(OPENAI_URL, headers, body, timeout)
    except Exception as exc:  # noqa: BLE001 - every transport failure is a recorded api_error
        return CallResult(call_status="api_error", error=sanitize_error(f"{type(exc).__name__}: {exc}", (key,)))
    return parse_openai_response(status, data, pricing, key)


def call_model(
    provider: str,
    model: str,
    system: str,
    user: str,
    *,
    effort: str = DEFAULT_EFFORT,
    transport: HttpTransport = urllib_transport,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> CallResult:
    """Dispatch one call; raises :class:`MissingApiKeyError` before any transport use."""
    if provider == "anthropic":
        return call_anthropic(model, system, user, effort=effort, transport=transport, timeout=timeout)
    if provider == "openai":
        return call_openai(model, system, user, transport=transport, timeout=timeout)
    raise ValueError(f"unknown provider {provider!r}")
