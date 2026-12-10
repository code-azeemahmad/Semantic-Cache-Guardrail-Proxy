# API

OpenAI-compatible public API, a token-protected admin API, and unauthenticated operational endpoints that are never public. FastAPI generates the OpenAPI schema; the V1.1 dashboard generates its TypeScript types from it.

## 1. Public endpoints (client API key)

`Authorization: Bearer sk-...`

| Method | Route | Purpose | Phase |
| --- | --- | --- | --- |
| POST | `/v1/chat/completions` | Chat, streaming or not | 1 |
| GET | `/v1/models` | Models a client may request: `default` and the primary's real name (OpenAI list shape, `owned_by: gateway`, `created: 0`). Unauthenticated until Phase 2 adds keys | 1 |

### Chat request body

Accepted fields: `model`, `messages`, `stream`, `temperature`, `top_p`, `max_tokens`, `stop`, `seed`, `response_format`, `stream_options`. Pydantic uses `extra="allow"`, but fields the proxy reads are validated explicitly:

| Field | Rule |
| --- | --- |
| `messages` | Non-empty; roles `system`, `user`, `assistant`; `content` is text (a content-part list, e.g. images → 400) |
| `temperature` | 0 to 2 |
| `top_p` | 0 to 1 |
| `stop` | A string or up to 4 strings |
| `cache` | `default`, `bypass` or `refresh` |
| `max_tokens` | 1 to 4096 |
| `model` | `default` or an allow-listed Ollama name; unknown → 400 `model_not_allowed`; fallback cannot be requested directly |
| Unsupported features (`tools`, `tool_choice`, `functions`, `function_call`, `logprobs`, `top_logprobs`, `audio`, images, `n > 1`) | 400 `invalid_request`, never silently ignored |

Prompt longer than `max_prompt_tokens` (default ~3,000) → 400 `prompt_too_long`. Body over 256 KB → 413.

Cache control extension: `extra_body={"cache": "default" | "bypass" | "refresh"}` or header `X-Cache-Control: bypass`.

The response body is the standard OpenAI shape (JSON or SSE chunks ending with `data: [DONE]`). The gateway never changes it; it only re-stamps `id` and `model` consistently.

- `id` is `chatcmpl-<X-Request-Id without dashes>`; `model` is the real model name (also in `X-Model-Used`), not the `default` alias.
- Streaming: the usage chunk (empty `choices`, `usage` set) is sent only with `stream_options: {"include_usage": true}`. While waiting for the first token the stream may carry `: keep-alive` SSE comments (every 15 s); upstream failures in the first 15 s are returned as normal HTTP errors.

### Response headers (every chat response)

| Header | Values |
| --- | --- |
| `X-Request-Id` | UUID, on every response (errors too). A valid incoming UUID is kept; anything else is replaced. Same value as `request_id` in error bodies and logs |
| `X-Cache` | `HIT-L1`, `HIT-L2`, `MISS`, `BYPASS`, `INELIGIBLE` |
| `X-Cache-Similarity` | Cosine score (L2 hits only) |
| `X-Model-Used` | Real model that answered (cached answer's model on hits) |
| `X-Guardrail` | e.g. `pii-redacted,injection-flagged` |
| `X-RateLimit-Remaining` | Bucket tokens left |

Streaming responses also set `Cache-Control: no-cache` and `X-Accel-Buffering: no`.

## 2. Admin endpoints

`Authorization: Bearer <ADMIN_TOKEN>`, compared in constant time. Never routed through the public tunnel.

| Method | Route | Purpose | Phase |
| --- | --- | --- | --- |
| POST | `/admin/tenants` | Create tenant and its default policy | 2 |
| GET | `/admin/tenants` | List tenants with today's usage | 2 |
| PATCH | `/admin/tenants/{id}` | Change status (`active` / `suspended`) | 2 |
| POST | `/admin/tenants/{id}/keys` | Create key; returns the full key **once** | 2 |
| DELETE | `/admin/keys/{key_id}` | Revoke key and delete its Redis `apikey:` entry (immediate effect) | 2 |
| GET / PUT | `/admin/tenants/{id}/policy` | Read or replace policy (validated ranges) | 2 |
| POST | `/admin/tenants/{id}/cache/flush` | Increment `cache_ns` | 4 |
| GET | `/admin/requests` | Query log, keyset pagination, max 200 per page | 7 |
| GET | `/admin/stats` | Hit rate, p50/p95 latency by cache status, guardrail counts | 7 |
| POST | `/admin/playground/nearest` | Top 5 cached entries for a tenant with score and mismatch verdict | 11 |

The playground only ever returns the given tenant's own redacted entries.

## 3. Operational endpoints (no auth, never public)

| Route | Behavior |
| --- | --- |
| `GET /healthz` | Always 200 |
| `GET /readyz` | Redis, Postgres, Qdrant, Ollama each `ok` or `degraded`; 200 unless Postgres and Redis are both down |
| `GET /metrics` | Prometheus exposition |

## 4. Errors

One `GatewayError` hierarchy, one handler, OpenAI's shape. No stack traces to clients.

```json
{"error": {"message": "Rate limit exceeded", "type": "rate_limit_error", "code": "rate_limited", "request_id": "5f1c..."}}
```

| Status | Codes | When |
| --- | --- | --- |
| 400 | `invalid_request`, `prompt_too_long`, `model_not_allowed` | Validation failures (body validation and malformed JSON are 400, not FastAPI's default 422; the message names the field and reason, never the input value) |
| 401 | `invalid_api_key` | Missing, unknown or revoked key |
| 403 | `blocked_by_guardrail`, `tenant_suspended` | Policy block (names the category, never the matched text) |
| 413 | `request_too_large` | Body over the limit (256 KB) |
| 429 | `rate_limited`, `budget_exceeded` | With `Retry-After` |
| 502 | `upstream_error` | Ollama returned an error status (other than 503) or a malformed/failed stream |
| 503 | `overloaded`, `upstream_unavailable` | Queue full, Ollama busy (its 503), Ollama unreachable, or both breakers open; with `Retry-After` |
| 504 | `upstream_timeout` | Upstream timed out before the response started |
| 500 | `internal_error` | Unexpected exception; logged with class name and `request_id` only, no stack trace or message to the client |

429 is for policy rejections (rate, budget); 503 is for temporary capacity exhaustion. Errors after a stream has started are sent as a final `data: {"error": {...}}` event, then the stream closes.

SDK contract: the OpenAI Python SDK must raise `RateLimitError` on 429 and `AuthenticationError` on 401 (tested in the API-contract layer, [testing.md](testing.md)).
