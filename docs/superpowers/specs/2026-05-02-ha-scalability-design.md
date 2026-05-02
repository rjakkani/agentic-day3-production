# HA & Scalability Design — HydroLife Support Agent

**Date:** 2026-05-02
**Status:** Approved
**Scope:** Incremental evolution of existing Python codebase to production-grade HA architecture on GCP

---

## Context

The existing codebase is a single-process, synchronous Python customer support chatbot (~400 lines across 5 modules). It has no HTTP server, no persistence, no containerization, and an in-memory circuit breaker that is not thread-safe. This spec defines the target architecture for scaling to 10,000+ concurrent users while keeping the incremental evolution constraint — existing business logic (security.py, models.py, prompts/, cost calculation) is preserved.

**Constraints:**
- Platform: GCP
- Scale target: 10,000+ concurrent users
- Migration style: Incremental evolution (no full rewrite)
- Auth: Mixed — anonymous users (IP-rate-limited) and authenticated users (JWT)
- LLM providers: Multi-provider with intelligent routing and automatic failover
- Conversation state: Multi-turn with session persistence (survives page refresh)

---

## Architecture Overview

Two Cloud Run services separated by a Pub/Sub queue. The API Service is stateless and returns a `request_id` immediately (~10ms). The LLM Worker processes the actual LLM call asynchronously and writes the result to Redis for the client to poll.

```
Users (Anonymous + Authenticated)
        ↓
Cloud Armor (WAF · DDoS · Geo-block)
        ↓
Cloud Endpoints / API Gateway
(JWT validation · API key auth · Per-user rate limiting · Quota)
        ↓
Cloud Run: API Service
(FastAPI · async · stateless · min 3 / max 100 instances)
        ↓ publishes job
Cloud Pub/Sub Topic: llm-requests
(Durable queue · at-least-once delivery · backpressure)
        ↓ push subscription
Cloud Run: LLM Worker Service
(Async LLM calls · multi-provider routing · circuit breaker · retry)
        ↓
  OpenAI (primary) → Azure OpenAI (fallback 1) → Anthropic (fallback 2)

Storage:
  Memorystore Redis   — circuit breaker, session cost, rate limits, response cache, hot conversation history
  Cloud Firestore     — durable conversation logs, session metadata, audit trail
  Secret Manager      — all API keys (OpenAI, Anthropic, Azure)

Observability:
  Cloud Logging       — structured JSON logs with request_id propagation
  Cloud Trace         — OpenTelemetry spans across both services
  Cloud Monitoring    — dashboards and alerting
```

---

## Section 1 — API Layer

### Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/v1/chat` | Validate, publish to Pub/Sub, return `{ request_id, status: "queued" }` |
| `GET` | `/v1/chat/{id}` | Poll result from Redis by request_id |
| `GET` | `/v1/history` | Fetch session conversation history (auth required) |
| `GET` | `/health` | Liveness probe — always 200 if process is alive |
| `GET` | `/ready` | Readiness probe — 200 if Redis reachable, 503 if not |
| `GET` | `/metrics` | Prometheus metrics scrape endpoint |

### Authentication

**Anonymous users:**
- No token required; session identified by `session_id` cookie
- Rate limited by IP: 10 req/min
- Budget cap: $0.10/session
- Conversation context: last 5 turns in Redis, 1h TTL
- No Firestore persistence

**Authenticated users:**
- JWT Bearer token validated by Cloud Endpoints
- Rate limited by user_id: 60 req/min
- Budget cap: $0.50/session (configurable)
- Conversation context: last 20 turns in Redis, 24h TTL
- Full history persisted to Firestore
- Messages published to `llm-requests-priority` topic (separate from `llm-requests-standard` used by anonymous users); LLM Worker subscribes to priority topic first

### Request Lifecycle

1. Cloud Endpoints validates JWT / extracts anonymous session_id
2. Cloud Endpoints enforces rate limit quota → 429 if exceeded
3. FastAPI: inject `request_id = uuid4()`, log structured event
4. FastAPI: run security check (injection detection) → 400 if blocked
5. FastAPI: check session budget in Redis → 402 if over budget
6. FastAPI: load last N turns from Redis, append new user message
7. FastAPI: publish job to Pub/Sub `{ request_id, session_id, messages, user_tier }`
8. FastAPI: store `{ status: "pending" }` in Redis under `result:{request_id}`
9. FastAPI: return **202 Accepted** with `{ request_id }` — no blocking on LLM

Client polls `GET /v1/chat/{request_id}` until `status == "complete"`.

### Changes to Existing Code

**Remove / replace:**
- `if __name__ == "__main__"` block in `app.py`
- `time.sleep()` → `asyncio.sleep()`
- `chain.invoke()` → `chain.ainvoke()`
- Module-level `_circuit_breaker` singleton (replaced by Redis-backed implementation)

**Keep as-is:**
- `security.py` injection detection logic
- `models.py` data models
- `prompts/` YAML templates
- Cost calculation logic in `session_cost_tracker.py`
- Retry logic (converted to async)

---

## Section 2 — Async LLM Dispatch & Multi-Provider Routing

### Provider Priority Order

```
PRIMARY   → OpenAI       gpt-4o-mini       (cheapest, fastest)
FALLBACK1 → Azure OpenAI gpt-4o-mini       (same model, Microsoft SLA)
FALLBACK2 → Anthropic    claude-haiku-4-5  (independent provider)
```

Order is configurable via `PROVIDER_ORDER` environment variable (comma-separated, e.g. `"openai,azure,anthropic"`). Circuit breaker is per-provider. A tripped provider is skipped; the next in chain is tried immediately.

### LLM Worker Request Flow

1. Pub/Sub push → LLM Worker receives `{ request_id, session_id, messages, user_tier }`
2. Load prompt template from YAML (cached in memory after first load)
3. Check deduplication lock: `SETNX processing:{request_id} 1 EX 120` — if already set, ack and exit
4. Check prompt cache in Redis: `hash(messages)` → cached response?
   - Cache HIT: write result to Redis, ack Pub/Sub, done
   - Cache MISS: continue to LLM call
5. For each provider in priority order:
   - Check Redis circuit breaker — skip if OPEN
   - Call `chain.ainvoke()` with 10s timeout
   - On success: record CB success, break loop
   - On 429/503/timeout: record CB failure, try next provider
6. Validate output with existing `security.py` dangerous-marker check
7. Calculate cost, atomically update session total: `INCRBYFLOAT cost:{session_id} {delta}`
8. Cache response in Redis (policy questions: 1h TTL; personal queries: no cache)
9. Write `result:{request_id} = { status:"complete", content, tokens, provider_used }` to Redis (5m TTL)
10. Append turn to conversation history in Redis, async write to Firestore
11. Ack Pub/Sub message

### Distributed Circuit Breaker (Redis-backed)

Replaces the current in-memory, non-thread-safe `CircuitBreaker` class.

| State | Trigger | Redis Keys | Behaviour |
|-------|---------|------------|-----------|
| CLOSED | Default | `cb:{provider}:failures` (INCR + EXPIRE 60s) | Requests flow through |
| OPEN | 5+ failures in 60s | `cb:{provider}:state = "open"` (EXPIRE 60s) | Provider skipped entirely |
| HALF-OPEN | After 60s timeout | `cb:{provider}:probe = 1` (SETNX, EXPIRE 30s) | 1 probe request; success → CLOSED, failure → OPEN |

All mutations use atomic Redis operations — no race conditions across instances.

### Response Caching Strategy

| Query Type | Cache TTL | Cache Key |
|-----------|-----------|-----------|
| Policy questions (return, shipping, products) | 1 hour | `cache:{sha256(system_prompt_version + normalised_message)}` |
| Generic greetings / FAQ | 5 minutes | Same |
| Personalised queries (contain session context) | No cache | — |

Normalisation: lowercase, strip punctuation, collapse whitespace.

### Scaling Behaviour

**API Service:** Scales on HTTP request count. 1000 concurrent req/instance. Min 3, max 100 instances. ~10ms per request.

**LLM Worker:** Scales on Pub/Sub queue depth. 80 concurrent calls/instance. Min 1, max 200 instances. ~2–4s per request.

---

## Section 3 — Session & State Management

### Redis Key Schema

```
# Circuit Breaker (per provider)
cb:{provider}:failures       INT     EXPIRE 60s   rolling failure count
cb:{provider}:state          STRING  EXPIRE 60s   "open" | absent = closed
cb:{provider}:probe          INT     EXPIRE 30s   half-open probe lock (SETNX)

# Rate Limiting
rl:anon:{ip}                 INT     EXPIRE 60s   request count (limit: 10)
rl:user:{user_id}            INT     EXPIRE 60s   request count (limit: 60)

# Session Cost
cost:{session_id}            FLOAT   EXPIRE 24h   cumulative spend in USD

# Conversation History
hist:{session_id}            LIST    EXPIRE 24h   JSON turn objects, RPUSH/LTRIM to 40

# Request Results (polling target)
result:{request_id}          HASH    EXPIRE 5m    status, content, tokens, provider

# Response Cache
cache:{sha256(prompt)}       STRING  EXPIRE 1h    cached LLM response

# Deduplication
processing:{request_id}      INT     EXPIRE 120s  SETNX lock to prevent duplicate processing
```

### Conversation History Flow

**API Service (on new message):**
- `LRANGE hist:{session_id} -20 -1` (auth) or `-5 -1` (anon)
- Append new user message, publish full context to Pub/Sub

**LLM Worker (after response):**
- `RPUSH hist:{session_id} {role:"assistant", content:"..."}`
- `LTRIM hist:{session_id} -40 -1` (cap at 40 turns)
- `EXPIRE hist:{session_id} 86400` (reset 24h TTL on activity)
- Async write turn to Firestore (fire-and-forget, non-blocking)

### Session Cost Fix

**Current bug:** `SessionCostTracker` is created fresh on every request — budget resets to $0 each time, users can spend unlimited money.

**Fix:** Load cumulative cost from `cost:{session_id}` in Redis at the start of every request. After LLM call: `INCRBYFLOAT cost:{session_id} {delta}` — atomic, safe across all instances.

### Firestore Schema

```
Collection: sessions
  sessions/{session_id}
    user_id: string | null
    created_at: timestamp
    last_active: timestamp
    total_cost_usd: float
    turn_count: int

  sessions/{session_id}/turns/{turn_id}
    role: "user" | "assistant"
    content: string
    timestamp: timestamp
    provider: "openai" | "anthropic" | "azure"
    input_tokens: int
    output_tokens: int
    cost_usd: float
    request_id: string
```

### Redis High Availability

- Memorystore Standard tier with automatic failover (primary + replica across zones)
- AOF persistence enabled — survives planned restarts
- Eviction policy: `allkeys-lru` — cache entries evicted first under memory pressure
- **Degraded mode:** If Redis is unreachable, circuit breaker defaults CLOSED, rate limits fail open — requests continue at reduced safety. Critical alert fires immediately.

---

## Section 4 — Security & Rate Limiting

### Defense Layers (outermost → innermost)

| Layer | Component | Responsibility |
|-------|-----------|----------------|
| 1 | Cloud Armor | DDoS mitigation, geo-blocking, IP allowlists/denylists, OWASP WAF rules |
| 2 | Cloud Endpoints | JWT validation, API key auth, per-user quota enforcement |
| 3 | FastAPI middleware | Request size limit (4KB), content-type enforcement, CORS policy |
| 4 | security.py | Prompt injection detection (regex + semantic embedding check) |
| 5 | Output validation | Dangerous marker detection before response is returned |

### Upgraded Injection Detection

Existing regex patterns are kept as a fast pre-filter. A semantic check is added on top:

- Embed the user message using `text-embedding-3-small`
- Compare cosine similarity against a set of known injection patterns (embedded at startup and cached in memory)
- Threshold: cosine similarity > 0.85 → block
- Adds ~5ms latency; catches paraphrased attacks the regex misses
- Injection patterns library stored in `prompts/injection_patterns.yaml` (versioned alongside the system prompt)

**Repeat offender handling:** After 3 injection attempts from the same `session_id`, flag the session and reduce its rate limit to 1 req/min. Log all attempts with severity WARNING and label `security_event:injection_attempt`.

### Rate Limiting

Implemented as a sliding window counter in Redis using an atomic Lua script:

```
INCR   rl:{tier}:{identity}
EXPIRE rl:{tier}:{identity} 60
if counter > limit: return 429 with Retry-After: 60
```

### Input Validation

- Max request body: 4096 bytes → 413 Payload Too Large
- Strip null bytes and control characters from message content
- `session_id`: UUID format validation
- `user_tier`: enum validation (`"anonymous"` | `"authenticated"`)
- Content-Type must be `application/json` → 415 Unsupported Media Type
- CORS: allowlist of known frontend origins only

### Secret Management

All credentials moved to **Secret Manager**. Cloud Run service account granted `secretAccessor` role. Secrets mounted as environment variables at container start. Rotation: update Secret Manager, redeploy — zero downtime. Every secret access is audit-logged. The `.env` file is removed entirely from all environments.

---

## Section 5 — Edge Conditions & Failure Handling

| Scenario | Trigger | Response |
|----------|---------|----------|
| **All LLM providers down** | All 3 circuit breakers OPEN simultaneously | Return static fallback message. Do not ack Pub/Sub — job redelivers after 30s. Auto-resolves when a provider recovers. |
| **Redis unreachable** | Memorystore failover in progress | Degrade gracefully: CB defaults CLOSED, rate limits fail open, budget unchecked. LLM calls continue. Critical alert fires. |
| **Poison-pill Pub/Sub message** | Malformed job crashes worker on every delivery | Dead-letter topic after 5 delivery failures. Write `status: "failed"` to Redis result key. |
| **LLM response timeout (>10s)** | Provider accepts but never responds | `asyncio.wait_for(chain.ainvoke(), timeout=10)` raises TimeoutError. Count as CB failure. Try next provider. |
| **Client never polls for result** | User closes browser mid-flight | No action needed. Redis result key expires after 5 minutes. Turn still written to Firestore. |
| **Duplicate Pub/Sub delivery** | At-least-once delivery semantics | `SETNX processing:{request_id} 1 EX 120` — if key exists, ack immediately without processing. |
| **Session budget exhausted** | User hits spend cap mid-session | Return `402` with `{ "error": "session_budget_exceeded", "spent_usd": 0.50 }`. |
| **Cloud Run cold start** | New instance spins up after scale-out | API Service: `min-instances: 3` to keep 3 warm always. YAML prompts cached in memory after first load. |
| **Context window overflow** | Long conversation exceeds model token limit | Count tokens before LLM call. If `total_tokens > 0.85 * model_limit`, truncate oldest turns, keep system prompt + last N turns. Log truncation event. |
| **Prompt injection detected** | security.py blocks a request | Return 400 with generic message (never reveal trigger). After 3 attempts: flag session, reduce to 1 req/min. |
| **LLM worker crash / OOM** | Instance dies before acking Pub/Sub | Pub/Sub redelivers after 30s ack deadline. Deduplication key expired with crashed instance — job processes cleanly on new instance. |
| **OpenAI 429 Rate Limit** | Provider returns 429 | `asyncio.sleep(2 ** attempt)` or `Retry-After` header value. After 3 retries on same provider, trip CB and route to next provider. |

---

## Section 6 — Observability

### Structured Log Events

Every request emits two JSON log events with a shared `request_id`:

**API Service (on receipt):**
```json
{
  "event": "request_received",
  "request_id": "uuid",
  "session_id": "uuid",
  "user_tier": "anonymous|authenticated",
  "security_blocked": false,
  "budget_blocked": false,
  "latency_ms": 8
}
```

**LLM Worker (on completion):**
```json
{
  "event": "llm_response",
  "request_id": "uuid",
  "provider": "openai|anthropic|azure",
  "provider_attempts": 1,
  "cache_hit": false,
  "input_tokens": 312,
  "output_tokens": 84,
  "cost_usd": 0.000098,
  "session_total_usd": 0.0034,
  "llm_latency_ms": 1842,
  "success": true
}
```

### OpenTelemetry Trace Spans

Both Cloud Run services share the same `trace_id`, propagated through the Pub/Sub message attributes:

```
http.request                     (API Service root span)
  security.check
  redis.budget_check
  redis.history_load
  pubsub.publish

pubsub.receive                   (LLM Worker root span — same trace_id)
  redis.cache_check
  llm.invoke                     (tagged: provider, model, attempt)
  security.output_check
  redis.result_write
  firestore.turn_write           (async, non-blocking)
```

### Key Metrics

| Category | Metrics |
|----------|---------|
| Traffic | Requests/sec by tier, 429 rate, Pub/Sub queue depth, cache hit rate |
| Latency | API p50/p95/p99, LLM p50/p95 per provider, end-to-end, queue wait time |
| Reliability | Error rate by provider, CB state changes, provider fallback frequency, dead-letter queue size |
| Cost | Total spend/hour by provider, cost per session p50/p95, sessions hitting budget cap, token usage trend |

### Alerts

| Severity | Condition | Action |
|----------|-----------|--------|
| CRITICAL | All 3 circuit breakers OPEN | Page on-call immediately |
| CRITICAL | API Service error rate > 5% over 5 min | Page on-call |
| WARNING | Pub/Sub queue depth > 1000 unacked | Investigate scaling |
| WARNING | Any provider error rate > 20% over 10 min | Check provider status page |
| WARNING | Dead-letter queue receives any message | Manual review |
| WARNING | Hourly LLM spend > $50 (anomaly) | Possible abuse — investigate |
| INFO | Redis memory > 80% capacity | Plan instance upsize |
| INFO | injection_attempt events > 100/hour | Review for coordinated attack |

### Health Check Endpoints

- `GET /health` → always 200 OK — liveness: is the process alive?
- `GET /ready` → 200 OK if Redis reachable, 503 if not — readiness: safe to receive traffic?

Cloud Run uses `/health` for liveness (restart if failing) and `/ready` for readiness (remove from rotation if failing).

---

## Migration Path

| Week | Work | Outcome |
|------|------|---------|
| 1 | Wrap `app.py` in FastAPI, convert to async (`ainvoke`, `asyncio.sleep`), add `/health` and `/ready` endpoints, containerize with Docker | Horizontally scalable, deployable to Cloud Run |
| 2 | Redis-backed circuit breaker, fix session cost tracking (persistent `INCRBYFLOAT`), add rate limiting Lua script | Two critical functional bugs fixed; distributed state |
| 3 | Pub/Sub integration (split into API Service + LLM Worker), move secrets to Secret Manager, add structured logging with `request_id` | Full async architecture; secrets secured |
| 4 | Add response caching, semantic injection detection, Firestore conversation persistence, OpenTelemetry tracing | Production-grade observability and security |
| Ongoing | Load testing, chaos engineering (kill pods, inject provider failures), multi-region if needed | Validated HA |

---

## Summary of Critical Bug Fixes

| File | Bug | Fix |
|------|-----|-----|
| `circuit_breaker.py:32` | `failure_count += 1` not thread-safe | Replace with Redis `INCR` + `EXPIRE` |
| `circuit_breaker.py:8` | In-memory state, not shared across instances | Redis-backed, shared across all workers |
| `app.py:47` | `SessionCostTracker` recreated per request, budget never accumulates | Load/save cost from Redis with `INCRBYFLOAT` |
| `app.py:12` | `chain.invoke()` blocks thread | Replace with `chain.ainvoke()` |
| `app.py:28` | `time.sleep()` blocks worker thread | Replace with `asyncio.sleep()` |
| `security.py:6-14` | Regex injection detection bypassable by paraphrasing | Add semantic embedding similarity check |
| `.env` | API keys in plaintext file | Move to Secret Manager |
| All files | No `request_id` propagated through logs | Add to every log event and OTel span |
| All files | No health check endpoints | Add `/health` and `/ready` |
