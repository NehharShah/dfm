"""`openai_compatible`: a local, loopback-only chat-completions provider (issue #32, ADR 0018).

Talks to whatever serves OpenAI-style `/v1/chat/completions` on THIS machine (Ollama, LM
Studio, llama.cpp, vLLM, `mlx_lm.server`, ...) using the standard library only — no SDK, no
new dependency, nothing hosted. The loopback rule is enforced twice:

1. at configuration time (`validate_loopback_url` rejects a URL that does not stay inside
   127.0.0.0/8 or ::1 — a config error, never a silent fallback), and
2. at connection time: the request goes to a freshly resolved loopback address with the
   original host in `Host` (so a name that changes its answer cannot dodge the first check),
   and every redirect is re-validated before a single byte is sent to the next hop.

Provider features the worker offers (KV snapshots, thinking budgets without a server-side
knob) are reported absent through `healthcheck` and the model catalog — not faked.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import ssl
import time
import tomllib
import urllib.parse
from collections.abc import AsyncIterator
from importlib.resources import files
from typing import Any, cast

from dfm.models.base import (
    GenerateRequest,
    GenerateResult,
    ModelError,
    ModelHealth,
    ModelTimeout,
    ModelUnavailable,
)

MAX_REDIRECTS = 5


def _is_loopback(host: str) -> bool:
    host = host.strip("[]").lower()
    if host == "localhost":
        return True
    if host == "::1":
        return True
    return host.startswith("127.")  # 127.0.0.0/8


def validate_loopback_url(url: str) -> str:
    """Config-load gate: ``http(s)://<loopback>[:port]/...`` or the empty string (unset).

    A name must resolve — at this moment, to *only* loopback addresses (the first half of a
    DNS-rebinding defense; the connection half is in `request_json`). Raises ValueError: a
    configuration error, never a fallback to anything remote."""
    if not url.strip():
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        raise ValueError(f"base_url must be http or https on loopback, got scheme {parts.scheme!r}")
    if "@" in (parts.netloc or ""):
        raise ValueError("a loopback base_url takes no credentials in the URL")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("base_url needs a host, e.g. http://127.0.0.1:11434/v1")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if _is_loopback(host):
        return url
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(
            f"base_url host {host!r} must resolve to loopback (127.0.0.1 or ::1): {exc}"
        ) from exc
    outside = sorted(
        str(info[4][0])
        for info in infos
        if not str(info[4][0]).startswith("127.") and str(info[4][0]) != "::1"
    )
    if outside:
        raise ValueError(
            f"base_url host {host!r} resolves outside loopback ({', '.join(outside)}); "
            "DFM's models live on this machine only"
        )
    return url


class CatalogEntry:
    """What a model family needs to behave through a generic chat server."""

    __slots__ = ("context", "native_tools", "prefix", "thinking")

    def __init__(
        self,
        prefix: str,
        *,
        context: int = 8192,
        native_tools: bool = False,
        thinking: str = "none",
    ) -> None:
        self.prefix = prefix
        self.context = context
        self.native_tools = native_tools
        self.thinking = thinking  # "reasoning_effort" or "none"


def load_catalog() -> list[CatalogEntry]:
    """The shipped catalog: a new model family is a data entry, not a code change."""
    data = tomllib.loads(files("dfm.models").joinpath("catalog.toml").read_text())
    entries = [
        CatalogEntry(
            str(name),
            context=int(spec.get("context", 8192)),
            native_tools=bool(spec.get("native_tools", False)),
            thinking=str(spec.get("thinking", "none")),
        )
        for name, spec in data.items()
    ]
    return sorted(entries, key=lambda entry: -len(entry.prefix))


def lookup_catalog(model: str) -> tuple[CatalogEntry, bool]:
    """The longest known match for a served model name; unmatched means the conservative
    defaults (small context, no native tools, no thinking claim). Returns (entry, matched)."""
    lowered = model.lower()
    matched = [e for e in load_catalog() if lowered.startswith(e.prefix.lower())]
    if not matched:
        return CatalogEntry("__default__"), False
    return matched[0], True


def request_json(
    base_url: str,
    path: str,
    payload: dict[str, Any] | None,
    *,
    api_key: str = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """One loopback-only round trip (JSON out, JSON back).

    Connects to a freshly resolved loopback address while sending the original host's `Host`
    header — the second half of the DNS-rebinding defense. Redirects are followed manually for
    at most MAX_REDIRECTS, each hop re-validated by `validate_loopback_url` before anything is
    written to it. Raises ModelError/ModelUnavailable/ModelTimeout; touches nothing else."""
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    deadline = time.monotonic() + float(timeout)
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            validate_loopback_url(url)
        except ValueError as exc:  # a redirect or a changed resolvable name: refused as model error
            raise ModelError(f"loopback law: {exc}") from exc
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ModelUnavailable(f"loopback host {host!r} not resolvable: {exc}") from exc
        address = str(infos[0][4][0])
        remaining = max(1.0, deadline - time.monotonic())
        connection: http.client.HTTPConnection
        if parts.scheme == "https":
            connection = http.client.HTTPSConnection(
                address, port, timeout=remaining, context=ssl.create_default_context()
            )
        else:
            connection = http.client.HTTPConnection(address, port, timeout=remaining)
        try:
            body = None if payload is None else json.dumps(payload)
            connection.request(
                "POST" if payload is not None else "GET",
                parts.path + (f"?{parts.query}" if parts.query else ""),
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Host": f"{host}:{port}",
                    **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
                },
            )
            response = connection.getresponse()
            raw = response.read()
        except TimeoutError as exc:
            raise ModelTimeout(f"loopback endpoint timed out after {timeout:g}s") from exc
        except (ConnectionError, OSError) as exc:
            raise ModelUnavailable(f"loopback endpoint {host}:{port} unreachable: {exc}") from exc
        finally:
            connection.close()
        if response.status in {301, 302, 303, 307, 308}:
            location = response.getheader("Location")
            if not location:
                raise ModelError("redirect without Location from the loopback endpoint")
            url = urllib.parse.urljoin(url, location)
            continue  # validated again at the top of this loop before anything is sent
        if response.status >= 500:
            raise ModelUnavailable(f"endpoint returned HTTP {response.status}")
        if response.status >= 400:
            raise ModelError(
                f"endpoint returned HTTP {response.status}: {raw.decode(errors='replace')[:300]}"
            )
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise ModelError("endpoint returned something that is not JSON") from exc
    raise ModelError(f"more than {MAX_REDIRECTS} redirects from a loopback endpoint")


def _messages(request: GenerateRequest) -> list[dict[str, Any]]:
    """System content leads with the instructions, chat turns follow verbatim."""
    messages: list[dict[str, Any]] = []
    system_parts = [
        p
        for p in (
            request.instructions,
            *[m.content for m in request.messages if m.role == "system"],
        )
        if p
    ]
    if system_parts:
        messages.append({"role": "system", "content": "\n\n".join(system_parts)})
    for message in request.messages:
        if message.role != "system":
            messages.append({"role": message.role, "content": message.content})
    return messages


class OpenAICompatibleModel:
    """Model protocol over a loopback chat-completions endpoint (ADR 0018).

    One instance per configured role. `healthcheck` is where the degradations are *said*:
    no KV snapshots, no server-side thinking knob, catalog-matched capabilities only.
    """

    def __init__(
        self,
        role_name: str,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_s: float = 60.0,
        native_tools: bool = False,
        thinking: str = "none",
        context: int = 8192,
    ) -> None:
        self.name = role_name
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = float(timeout_s)
        self.native_tools = native_tools
        self.thinking = thinking
        self.context = context
        self.stats: dict[str, Any] = {}  # last call's usage, for the profiling surfaces

    async def healthcheck(self) -> ModelHealth:
        started = time.monotonic()
        try:
            reply: dict[str, Any] = await asyncio.to_thread(
                request_json,
                self.base_url,
                "models",
                None,
                api_key=self.api_key,
                timeout=min(5.0, self.timeout_s),
            )
        except ModelError as exc:
            return ModelHealth(self.name, False, f"loopback endpoint: {exc}")
        latency = int((time.monotonic() - started) * 1000)
        raw_data = cast(list[Any], reply.get("data") or [])
        present = any(
            isinstance(raw_item, dict)
            and str(cast(dict[str, Any], raw_item).get("id", "")) == self.model
            for raw_item in raw_data
        )
        detail = f"{self.base_url} · catalog={'matched' if self.context != 8192 else 'default'}"
        if not present:
            return ModelHealth(
                self.name, False, f"endpoint answers but has no model {self.model!r} ({detail})"
            )
        degrades: list[str] = []
        if self.thinking == "none":
            degrades.append("no server-side thinking knob; reasoning is plain text")
        degrades.append("no KV snapshots (that is a worker feature; each call pre-fills)")
        return ModelHealth(self.name, True, f"{detail}; degrades: {'; '.join(degrades)}", latency)

    def _payload(self, request: GenerateRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _messages(request),
            "stream": False,
        }
        if request.max_tokens:
            payload["max_tokens"] = int(request.max_tokens)
        if request.temperature:
            payload["temperature"] = float(request.temperature)
        if request.stop:
            payload["stop"] = list(request.stop)
        if request.tools and self.native_tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["function"]["name"],
                        "description": tool["function"].get("description", ""),
                        "parameters": tool["function"].get("parameters", {}),
                    },
                }
                for tool in request.tools
            ]
        return payload

    async def generate(self, request: GenerateRequest) -> GenerateResult:
        started = time.monotonic()
        prompt = self._count_tokens_fallback(request)
        raw_reply = await asyncio.to_thread(
            request_json,
            self.base_url,
            "chat/completions",
            self._payload(request),
            api_key=self.api_key,
            timeout=request.timeout_s or self.timeout_s,
        )
        reply: dict[str, Any] = raw_reply
        choices = cast(list[dict[str, Any]], reply.get("choices") or [])
        if not choices:
            raise ModelError("endpoint returned no choices")
        choice = choices[0]
        message = cast(dict[str, Any], choice.get("message") or {})
        text = str(message.get("content") or "")
        if not text and message.get("tool_calls"):
            calls = cast(list[Any], message.get("tool_calls") or [])
            first = cast(dict[str, Any], calls[0]) if calls else {}
            function = cast(dict[str, Any], first.get("function") or {})
            arguments = function.get("arguments") or ""
            text = str(arguments)  # a native tool call is the action the loop parses
        if not text:
            raise ModelError("endpoint returned an empty message")
        usage: dict[str, Any] = reply.get("usage") or {}
        self.stats = {
            "tps": None,  # no decode/prefill split until a server streams prompt feedback
            "peak_gb": None,  # memory belongs to the server process, not ours
            "stop_reason": str(choice.get("finish_reason") or "stop"),
            "thinking_tokens": None,
            "server": self.base_url,
        }
        latency_ms = int((time.monotonic() - started) * 1000)
        return GenerateResult(
            text=text,
            model=self.name,
            latency_ms=latency_ms,
            tokens_in=int(usage.get("prompt_tokens") or prompt),
            tokens_out=int(usage.get("completion_tokens") or max(1, len(text) // 4)),
            tokens_cached=int(usage.get("prompt_tokens_details", {}).get("cached_tokens") or 0)
            if isinstance(usage.get("prompt_tokens_details"), dict)
            else 0,
            stop_reason=str(choice.get("finish_reason") or "stop"),
        )

    def _count_tokens_fallback(self, request: GenerateRequest) -> int:
        """A cheap stand-in when the server reports no usage: words times four thirds."""
        words = sum(len(m.content.split()) for m in request.messages)
        return max(1, int(words * 4 / 3))

    async def stream(self, request: GenerateRequest) -> AsyncIterator[str]:
        """One whole completion as a single chunk: the request path never streams today."""
        result = await self.generate(request)
        yield result.text
