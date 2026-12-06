"""Live assistant providers using only ``urllib.request``.

Every provider builds a request (URL, headers *without* credentials, JSON body)
and parses the JSON payload. The API key is attached to headers only inside
``query`` at call time, is never stored on a config object, and never appears
in a ``ProviderResponse``. Network I/O goes through an injectable
``HttpTransport`` so tests run with zero network access.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

# (url, headers, body bytes, timeout seconds) -> parsed JSON object
HttpTransport = Callable[[str, Mapping[str, str], bytes, float], dict]

GEMINI_REFUSAL = (
    "gemini is not supported: the Google Gemini API terms "
    "(https://aistudio.google.com/docs/terms) forbid analysing grounded search "
    "results or collecting their links by automated means. See "
    "docs/project/2026-11-10-agent-recommendation.md (Measurement plan)."
)


class ProviderError(RuntimeError):
    """A request failed; the message never contains credentials."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _TrustedProviderError(ProviderError):
    """Internal ProviderError whose message is built strictly from trusted fields."""


@dataclass(frozen=True)
class ProviderSpec:
    engine: str
    url: str
    key_env: str
    default_model: str
    supports_effort: bool


# Defaults are explicit pins recorded in every artifact; override per run with
# --<engine>-model. Verify they are current before a live run (README).
SPECS: dict[str, ProviderSpec] = {
    "openai": ProviderSpec("openai", "https://api.openai.com/v1/responses",
                           "OPENAI_API_KEY", "gpt-6.1-sol", True),
    "anthropic": ProviderSpec("anthropic", "https://api.anthropic.com/v1/messages",
                              "ANTHROPIC_API_KEY", "claude-sonnet-5-5", True),
    # Perplexity Agent API (OpenAI-Responses-shaped), not the retired Sonar
    # Chat Completions endpoint.
    "perplexity": ProviderSpec("perplexity", "https://api.perplexity.ai/v1/agent",
                               "PERPLEXITY_API_KEY", "openai/gpt-6.1-sol", False),
}
ENGINES = tuple(SPECS)


def get_spec(engine: str) -> ProviderSpec:
    name = engine.strip().lower()
    if name.startswith("gemini") or name == "google":
        raise ValueError(GEMINI_REFUSAL)
    if name in ("sonar", "perplexity-sonar"):
        raise ValueError("Perplexity Sonar Chat Completions ended on 2026-09-27; use engine 'perplexity' (Agent API)")
    try:
        return SPECS[name]
    except KeyError:
        raise ValueError(f"unknown engine {engine!r}; choose from {', '.join(ENGINES)}") from None


@dataclass(frozen=True)
class ProviderConfig:
    engine: str
    model: str
    search_enabled: bool
    effort: str | None = "medium"
    max_output_tokens: int = 4096
    timeout: float = 180.0

    def __post_init__(self) -> None:
        spec = get_spec(self.engine)
        object.__setattr__(self, "engine", spec.engine)
        if not spec.supports_effort:
            object.__setattr__(self, "effort", None)

    def provenance(self) -> dict[str, Any]:
        return {"engine": self.engine, "model": self.model, "search_enabled": self.search_enabled,
                "effort": self.effort, "max_output_tokens": self.max_output_tokens}


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    search_ran: bool
    citations: tuple[str, ...] = field(default_factory=tuple)
    model: str | None = None
    retrieved_urls: tuple[str, ...] = field(default_factory=tuple)


def build_request(config: ProviderConfig, prompt: str, system_prompt: str) -> tuple[str, dict[str, str], dict]:
    """Return (url, headers-without-key, body)."""
    spec = get_spec(config.engine)
    headers = {"content-type": "application/json"}
    if config.engine == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        body: dict[str, Any] = {
            "model": config.model,
            "max_tokens": config.max_output_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": prompt}],
        }
        if config.effort:
            body["output_config"] = {"effort": config.effort}
        if config.search_enabled:
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}]
        return spec.url, headers, body
    body = {
        "model": config.model,
        "instructions": system_prompt,
        "input": prompt,
        "max_output_tokens": config.max_output_tokens,
    }
    if config.effort:
        body["reasoning"] = {"effort": config.effort}
    if config.search_enabled:
        body["tools"] = [{"type": "web_search"}]
    return spec.url, headers, body


def _auth_headers(engine: str, api_key: str) -> dict[str, str]:
    if engine == "anthropic":
        return {"x-api-key": api_key}
    return {"authorization": f"Bearer {api_key}"}


def _add(urls: list[str], value: Any) -> None:
    if isinstance(value, str) and value.startswith(("http://", "https://")) and value not in urls:
        urls.append(value)


_INLINE_CITE_REF = re.compile(r"\[(\d{1,3})\]")


def _cited_search_urls(text: str, search_urls: list[str]) -> list[str]:
    """Resolve only 1-based inline reference markers like [1] that appear in text."""
    resolved: list[str] = []
    for match in _INLINE_CITE_REF.finditer(text):
        idx = int(match.group(1))
        if 1 <= idx <= len(search_urls):
            _add(resolved, search_urls[idx - 1])
    return resolved


def parse_responses_payload(payload: Mapping[str, Any]) -> ProviderResponse:
    """Parse an OpenAI Responses / Perplexity Agent API payload."""
    status = payload.get("status")
    if isinstance(status, str) and status and status.lower() != "completed":
        raise _TrustedProviderError(f"incomplete response status={status!r}")
    texts: list[str] = []
    urls: list[str] = []
    search_urls: list[str] = []
    search_ran = False
    for item in payload.get("output") or []:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        if kind in ("web_search_call", "search_results", "fetch_url_results"):
            search_ran = True
            for result in item.get("results") or []:
                if isinstance(result, Mapping):
                    _add(search_urls, result.get("url"))
        elif kind == "message":
            for part in item.get("content") or []:
                if not isinstance(part, Mapping) or part.get("type") not in ("output_text", "text"):
                    continue
                if isinstance(part.get("text"), str):
                    texts.append(part["text"])
                for ann in part.get("annotations") or []:
                    if isinstance(ann, Mapping):
                        _add(urls, ann.get("url"))
    for url in payload.get("citations") or []:
        _add(urls, url)
    for result in payload.get("search_results") or []:
        if isinstance(result, Mapping):
            search_ran = True
            _add(search_urls, result.get("url"))
    text = "\n\n".join(texts) or (payload.get("output_text") if isinstance(payload.get("output_text"), str) else "")
    if not urls and search_urls:
        # Perplexity numbers inline references [1], [2] against search_results;
        # only resolve indices actually cited in the answer text.
        urls = _cited_search_urls(text, search_urls)
    return ProviderResponse(
        text,
        search_ran,
        tuple(urls),
        payload.get("model"),
        retrieved_urls=tuple(search_urls),
    )


def parse_anthropic_payload(payload: Mapping[str, Any]) -> ProviderResponse:
    texts: list[str] = []
    urls: list[str] = []
    retrieved: list[str] = []
    search_ran = False
    for block in payload.get("content") or []:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "server_tool_use" and block.get("name") == "web_search":
            search_ran = True
        elif kind == "web_search_tool_result":
            search_ran = True
            for item in block.get("content") or []:
                if isinstance(item, Mapping):
                    _add(retrieved, item.get("url"))
        elif kind == "text":
            if isinstance(block.get("text"), str):
                texts.append(block["text"])
            for cite in block.get("citations") or []:
                if isinstance(cite, Mapping):
                    _add(urls, cite.get("url"))
    text = "".join(texts)
    stop_reason = payload.get("stop_reason")
    if isinstance(stop_reason, str) and stop_reason in ("max_tokens", "refusal", "pause_turn") and not text.strip():
        raise _TrustedProviderError(f"incomplete response stop_reason={stop_reason!r}")
    return ProviderResponse(text, search_ran, tuple(urls), payload.get("model"), retrieved_urls=tuple(retrieved))


def parse_payload(engine: str, payload: Mapping[str, Any]) -> ProviderResponse:
    if get_spec(engine).engine == "anthropic":
        return parse_anthropic_payload(payload)
    return parse_responses_payload(payload)


def urllib_transport(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> dict:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URLs
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Deliberately omit the response body and request headers.
        raise _TrustedProviderError(f"HTTP {exc.code} from {url}", status_code=exc.code) from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise _TrustedProviderError(f"{type(exc).__name__} calling {url}") from None


def api_key_for(engine: str, env: Mapping[str, str] | None = None) -> str | None:
    value = (os.environ if env is None else env).get(get_spec(engine).key_env, "")
    return value.strip() or None


def query(config: ProviderConfig, prompt: str, *, system_prompt: str, api_key: str,
          transport: HttpTransport = urllib_transport) -> ProviderResponse:
    url, headers, body = build_request(config, prompt, system_prompt)
    data = json.dumps(body).encode("utf-8")
    try:
        payload = transport(url, {**headers, **_auth_headers(config.engine, api_key)}, data, config.timeout)
    except _TrustedProviderError:
        raise
    except ProviderError as exc:
        # Never propagate raw exception messages from untrusted/custom transports.
        if isinstance(exc.status_code, int):
            raise _TrustedProviderError(f"HTTP {exc.status_code} from {url}", status_code=exc.status_code) from None
        raise _TrustedProviderError(f"ProviderError calling {url}") from None
    except Exception as exc:  # transport bugs must not leak headers via repr
        raise _TrustedProviderError(f"{type(exc).__name__} calling {url}") from None
    if not isinstance(payload, Mapping):
        raise _TrustedProviderError(f"non-object JSON from {url}")
    if payload.get("error"):
        raise _TrustedProviderError(f"API error from {url}")
    response = parse_payload(config.engine, payload)
    if not response.text.strip():
        raise _TrustedProviderError(f"empty answer text from {url}")
    return response
