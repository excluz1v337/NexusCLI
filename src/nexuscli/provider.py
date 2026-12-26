"""Explicit, bounded OpenAI-compatible provider clients.

No external network access is performed unless the user selects a remote
provider and explicitly allows sending project context.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_INPUT_BYTES = 512 * 1024
MAX_BATCH = 32
MAX_EMBED_INPUTS = 1024
MAX_EMBED_VALUES = 1_048_576
BASE_URLS = {
    "ollama": "http://127.0.0.1:11434/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
CHAT_MODELS = {
    "ollama": "llama3.2",
    "openai": "gpt-4.1-mini",
    "openrouter": None,
}
EMBED_MODELS = {
    "ollama": "nomic-embed-text",
    "openai": "text-embedding-3-small",
    "openrouter": None,
}


# Defense in depth for recognizable tokens, not a general secret detector.
_REMOTE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"\b(?:sk-(?:proj-|or-v1-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"),
    re.compile(
        r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?token|password|token)"
        r"\s*[:=]\s*['\"][^'\"\r\n]{8,}['\"]"
    ),
)


def redact_remote_text(text: str) -> str:
    """Remove recognizable credentials; callers still must approve remote data."""
    for pattern in _REMOTE_PATTERNS:
        text = pattern.sub("[REDACTED CREDENTIAL]", text)
    return text


class AIError(RuntimeError):
    """Provider configuration, connectivity, or response error."""


def _model(value: str | None, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 200 or any(
        ord(char) < 33 or ord(char) > 126 for char in value
    ):
        raise AIError(f"Set a valid {label} model using the CLI or environment.")
    return value


@dataclass(frozen=True)
class ProviderConfig:
    provider: str = "offline"
    model: str | None = None
    embedding_model: str | None = None
    allow_remote: bool = False
    timeout: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or self.provider not in {"offline", *BASE_URLS}:
            raise AIError("Provider must be offline, ollama, openai, or openrouter.")
        if type(self.timeout) not in (int, float) or not 1 <= self.timeout <= 180:
            raise AIError("Provider timeout must be between 1 and 180 seconds.")
        if type(self.allow_remote) is not bool:
            raise AIError("Remote consent must be an explicit boolean.")
        for model, label in ((self.model, "chat"), (self.embedding_model, "embedding")):
            if model is not None:
                _model(model, label)

    @property
    def remote(self) -> bool:
        return self.provider in {"openai", "openrouter"}

    @property
    def embedding_id(self) -> str | None:
        if self.provider == "offline":
            return None
        name = self.embedding_model or EMBED_MODELS[self.provider]
        return f"{self.provider}:{name}" if name else None

    @classmethod
    def from_env(
        cls,
        provider: str | None = None,
        model: str | None = None,
        embedding_model: str | None = None,
        allow_remote: bool = False,
    ) -> ProviderConfig:
        try:
            timeout = float(os.environ.get("NEXUS_TIMEOUT", "30"))
        except ValueError as exc:
            raise AIError("NEXUS_TIMEOUT must be a number.") from exc
        return cls(
            provider=provider or os.environ.get("NEXUS_PROVIDER", "offline"),
            model=model or os.environ.get("NEXUS_MODEL") or None,
            embedding_model=embedding_model or os.environ.get("NEXUS_EMBEDDING_MODEL") or None,
            allow_remote=allow_remote,
            timeout=timeout,
        )


def _reject_json_constant(_: str) -> None:
    raise ValueError("Non-standard JSON number")


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _encode_payload(payload: dict[str, Any]) -> bytes:
    try:
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise AIError("Provider input is not valid JSON.") from exc
    if len(body) > MAX_INPUT_BYTES:
        raise AIError("Provider input exceeds the 512 KiB request limit.")
    return body


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


class AIClient:
    """A synchronous, context-managed provider with bounded response sizes."""

    def __init__(
        self, config: ProviderConfig, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.config = config
        self._transport = transport

    def _request(self, endpoint: str, request_body: bytes) -> dict[str, Any]:
        cfg = self.config
        if cfg.provider == "offline":
            raise AIError("Offline mode does not call an AI model.")
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if cfg.remote:
            if not cfg.allow_remote:
                raise AIError("Remote provider requires --allow-remote to send project data.")
            key_name = "OPENAI_API_KEY" if cfg.provider == "openai" else "OPENROUTER_API_KEY"
            key = os.environ.get(key_name)
            if not key:
                raise AIError(f"Set {key_name} in your shell; never put it in a repository.")
            if any(ord(char) < 33 or ord(char) > 126 for char in key):
                raise AIError(f"{key_name} contains invalid characters.")
            headers["Authorization"] = f"Bearer {key}"
        headers["Content-Type"] = "application/json"
        deadline = time.monotonic() + cfg.timeout
        try:
            with httpx.Client(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(cfg.timeout, connect=min(5, cfg.timeout)),
            ) as client:
                with client.stream(
                    "POST", BASE_URLS[cfg.provider] + endpoint,
                    headers=headers, content=request_body,
                ) as response:
                    if response.status_code != 200:
                        hints = {
                            401: "Check API key.",
                            403: "Provider denied this request.",
                            404: "Check the selected model exists; for Ollama, pull it first.",
                            429: "Rate limit reached; try later.",
                        }
                        code = response.status_code
                        raise AIError(f"{cfg.provider}: HTTP {code}. {hints.get(code, 'Check provider status.')}")
                    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                    if encoding != "identity":
                        raise AIError("Compressed provider responses are not accepted.")
                    body = bytearray()
                    if time.monotonic() > deadline:
                        raise AIError(f"{cfg.provider} exceeded the response time budget.")
                    for chunk in response.iter_bytes():
                        if time.monotonic() > deadline:
                            raise AIError(f"{cfg.provider} exceeded the response time budget.")
                        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise AIError("Provider response exceeds the 8 MiB limit.")
                        body.extend(chunk)
        except httpx.TimeoutException as exc:
            raise AIError(f"{cfg.provider} timed out.") from exc
        except httpx.HTTPError as exc:
            hint = " Is Ollama running locally?" if cfg.provider == "ollama" else ""
            raise AIError(f"Cannot reach {cfg.provider}.{hint}") from exc
        try:
            result = json.loads(body, parse_constant=_reject_json_constant,
                                parse_float=_finite_json_float, object_pairs_hook=_unique_object)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise AIError("Provider returned invalid JSON.") from exc
        if not isinstance(result, dict):
            raise AIError("Provider returned an unexpected response.")
        return result

    def chat(self, messages: list[dict[str, str]]) -> str:
        if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
            raise AIError("Expected 1–128 chat messages.")
        size = 0
        for message in messages:
            if (
                not isinstance(message, dict)
                or not isinstance(message.get("role"), str)
                or message["role"] not in {"user", "system", "assistant"}
                or not isinstance(message.get("content"), str)
            ):
                raise AIError("Invalid chat message.")
            if len(message["content"]) > MAX_INPUT_BYTES:
                raise AIError("Provider input exceeds the 512 KiB request limit.")
            size += len(message["content"].encode("utf-8", errors="replace"))
            if size > MAX_INPUT_BYTES:
                raise AIError("Provider input exceeds the 512 KiB request limit.")
        if self.config.provider == "offline":
            raise AIError("Select an AI provider to generate a response.")
        model = _model(self.config.model or CHAT_MODELS[self.config.provider], "chat")
        data = self._request("/chat/completions", _encode_payload({
            "model": model,
            "messages": [
                {"role": message["role"], "content": (
                    redact_remote_text(message["content"]) if self.config.remote else message["content"]
                )}
                for message in messages
            ],
            "stream": False,
            "max_tokens": 1800,
        }))
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError("Provider response contains no message.") from exc
        if not isinstance(content, str) or not content.strip():
            raise AIError("Provider returned an empty or invalid message.")
        return content.strip()

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not isinstance(texts, list):
            raise AIError("Embedding inputs must be a list of strings.")
        if len(texts) > MAX_EMBED_INPUTS:
            raise AIError("Too many embedding inputs; split into smaller batches.")
        if any(not isinstance(text, str) for text in texts):
            raise AIError("Embedding inputs must be a list of strings.")
        if not texts:
            return []
        if self.config.provider == "offline":
            raise AIError("Offline mode does not generate embeddings.")
        model = _model(
            self.config.embedding_model or EMBED_MODELS[self.config.provider], "embedding"
        )
        # Check every exact serialized request before sending any batch. A
        # later batch may exceed the wire budget only after JSON escaping.
        prepared: list[tuple[int, bytes]] = []
        for start in range(0, len(texts), MAX_BATCH):
            batch = texts[start:start + MAX_BATCH]
            size = 0
            for text in batch:
                if len(text) > MAX_INPUT_BYTES:
                    raise AIError("Provider input exceeds the 512 KiB request limit.")
                size += len(text.encode("utf-8", errors="replace"))
                if size > MAX_INPUT_BYTES:
                    raise AIError("Provider input exceeds the 512 KiB request limit.")
            inputs = [redact_remote_text(text) for text in batch] if self.config.remote else batch
            prepared.append((len(batch), _encode_payload({"model": model, "input": inputs})))
        output: list[list[float]] = []
        dimension: int | None = None
        for count, body in prepared:
            data = self._request("/embeddings", body)
            try:
                rows = data["data"]
                expected_indices = set(range(count))
                if not isinstance(rows, list) or len(rows) != count:
                    raise ValueError("count mismatch")
                if any(type(row.get("index")) is not int for row in rows):
                    raise ValueError("invalid index")
                if {row["index"] for row in rows} != expected_indices:
                    raise ValueError("index mismatch")
                for row in sorted(rows, key=lambda row: row["index"]):
                    raw = row["embedding"]
                    if not isinstance(raw, list) or not 1 <= len(raw) <= 8192:
                        raise ValueError("invalid dimensions")
                    if any(type(v) not in (int, float) for v in raw):
                        raise ValueError("invalid vector values")
                    vector = [float(v) for v in raw]
                    if any(not math.isfinite(v) or abs(v) > 1e10 for v in vector):
                        raise ValueError("invalid vector values")
                    if dimension is None:
                        dimension = len(vector)
                    if len(vector) != dimension:
                        raise ValueError("inconsistent dimensions")
                    if (len(output) + 1) * dimension > MAX_EMBED_VALUES:
                        raise AIError("Embedding result exceeds the total vector size limit.")
                    output.append(vector)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
                raise AIError("Provider returned invalid embeddings.") from exc
        return output
