# 0018. OpenAI-compatible endpoints, loopback only

Date: 2026-12-03
Status: accepted

## Context

`models.primary.provider` was `mlx` only: a model served by Ollama, LM Studio, llama.cpp,
vLLM or `mlx_lm.server` was unreachable, and "use whatever local model infra I already run"
was impossible. Pointing at any URL, though, invites every known failure: credentials leaking
to a remote host, DNS rebinding (a name that resolves inside on validation and outside at
connection), open redirects that walk away from the loopback, and a repository config file
choosing DFM's provider.

## Decision

- **Provider, not client.** `openai_compatible` implements the same `Model` protocol (ADR
  0002) against `/v1/chat/completions` using the standard library for HTTP and JSON parse —
  no SDK, no new runtime dependency (`tests/test_no_remote_inference.py` keeps this true).
- **Loopback is a law, applied three times.** `validate_loopback_url` (config load): http(s)
  only, credentials-in-URL refused, every resolved address of the host inside 127.0.0.0/8 or
  ::1 — a name that fails to resolve *is* an error, not a fallback. `request_json` (each
  call): resolve again, connect to that address while sending the configured name in `Host`,
  so nothing about the name can change between check and connection. Every redirect hop
  re-enters the validator before a byte is sent; more than five hops is an error. Remote
  inference remains structurally unreachable: there is no code path that skips this gate.
- **One validation error, zero fallbacks.** A bad `base_url` breaks configuration clearly
  (`ConfigError`). A repository's `.dfm/config.toml` cannot name providers, endpoints, models
  or keys at all — `models.*` was already outside the repo allowlist, and tests now prove it
  for the new fields.
- **Catalog over code.** `dfm/models/catalog.toml` maps a served model name (longest prefix)
  to its context ceiling, native-tool-call support and thinking knob (`reasoning_effort` or
  none). No match = conservative defaults + a doctor warning. A new model family is a data
  edit.
- **Degrade and say it.** KV snapshots are a worker feature; the provider reports (through
  `healthcheck`, doctor and setup) that it has none, and thinking budgets are only sent when
  the catalog says the server understands them.

## Consequences

Local model infrastructure becomes pluggable without weakening the product's core claim:
everything DFM talks to is on the developer's machine, checked at every hop. The export
surface (chat completions only, no embeddings/assistants) stays deliberately small; tools
arrive as exact JSON arguments the loop parses as it would the worker's own output.
