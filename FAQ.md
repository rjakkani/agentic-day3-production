# FAQ — HydroLife Support Agent Architecture

---

## Why do we use Pub/Sub? Why is it not synchronous?

An LLM call takes 2–4 seconds. If the API Service calls OpenAI directly and waits, each HTTP connection is held open for that entire duration. With 10,000 concurrent users, you need 10,000 threads sitting idle waiting for OpenAI to respond — expensive, and if OpenAI slows down the entire API grinds to a halt.

**Without Pub/Sub (synchronous):**
```
User → API Service → [waits 3s for OpenAI] → returns response
10,000 users = 10,000 threads stuck waiting
```

**With Pub/Sub (async):**
```
User → API Service → returns request_id in ~10ms  (thread freed immediately)
                  ↓
             Pub/Sub queue  (absorbs traffic spikes)
                  ↓
             LLM Worker → calls OpenAI → writes result to Redis
```

The API Service thread is freed in 10ms instead of 3 seconds — 300x better throughput per thread. Pub/Sub also acts as a buffer: if 50,000 requests arrive in one second they queue up instead of crashing the service.

For a simple deployment under 50 users, synchronous is fine and much simpler. Pub/Sub is the right call specifically at 10,000+ concurrent users where the decoupling, independent worker scaling, and spike buffering are worth the added complexity.

---

## How does the result get back to the user if it uses Pub/Sub?

Two options:

### Option 1 — Polling (what the current spec uses)
```
1. User sends message  →  POST /v1/chat
2. API returns immediately: { request_id: "abc-123", status: "queued" }
3. Client polls every 500ms: GET /v1/chat/abc-123
   → { status: "pending" }
   → { status: "pending" }
   → { status: "complete", content: "Your return window is 30 days..." }
4. Client displays the response
```
Simple to implement, works everywhere. Slightly clunky — the user sees nothing until the full response arrives.

### Option 2 — WebSocket / Server-Sent Events (better UX for chat)
```
1. User connects via WebSocket to /ws/{session_id}
2. User sends message → API publishes to Pub/Sub
3. LLM Worker completes the call, writes result to Redis
4. API Service pushes result down the open WebSocket connection
5. User sees the response — no polling needed
```

With **token streaming** (best UX, like ChatGPT):
```
LLM Worker streams tokens as they arrive from OpenAI
→ pushes each token chunk to a Redis Stream
→ API Service tails the stream, forwards chunks over WebSocket
→ User sees text appear word-by-word in real time
```

---

## How does token-by-token streaming work end to end?

Streaming means the user sees each word appear as the LLM generates it, rather than waiting for the full response. Here is exactly how it works across every layer.

### Step 1 — OpenAI streams tokens to the LLM Worker

OpenAI's API supports a streaming mode. Instead of returning one big response, it sends a continuous stream of small chunks (each chunk is typically 1–3 tokens, roughly 1–3 words):

```python
# LLM Worker — async streaming from OpenAI
async for chunk in await openai_client.chat.completions.create(
    model="gpt-4o-mini",
    messages=messages,
    stream=True              # ← enables streaming
):
    token = chunk.choices[0].delta.content
    if token:
        # token arrives here word by word, e.g. "Your", " return", " window", " is", " 30"...
```

LangChain's `astream()` method wraps this automatically — you don't need to call the OpenAI SDK directly.

### Step 2 — LLM Worker writes each token chunk to a Redis Stream

As each token arrives from OpenAI, the LLM Worker immediately appends it to a Redis Stream (a built-in Redis data structure designed for real-time event streams):

```python
# Redis Stream key per request
stream_key = f"stream:{request_id}"

async for chunk in chain.astream({"company_name": company_name, "input": user_input}):
    token = chunk.content
    await redis.xadd(stream_key, {"token": token, "done": "0"})

# Signal completion
await redis.xadd(stream_key, {"token": "", "done": "1"})
await redis.expire(stream_key, 300)   # clean up after 5 minutes
```

Each `XADD` call is a single atomic write to Redis — extremely fast (~0.1ms). The tokens are stored in order with auto-generated IDs so nothing is lost or reordered.

### Step 3 — API Service tails the Redis Stream and forwards tokens over WebSocket

The API Service has an open WebSocket connection to the browser. It runs a loop that reads new entries from the Redis Stream as they arrive (`XREAD BLOCK`) and immediately forwards each token to the browser:

```python
# API Service — WebSocket handler
@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    await websocket.accept()

    # ... receive user message, publish to Pub/Sub, get request_id ...

    stream_key = f"stream:{request_id}"
    last_id = "0"

    while True:
        # Block for up to 5s waiting for new tokens
        entries = await redis.xread({stream_key: last_id}, block=5000, count=10)

        for _, messages in entries:
            for msg_id, data in messages:
                last_id = msg_id
                if data[b"done"] == b"1":
                    await websocket.send_json({"type": "done"})
                    return
                token = data[b"token"].decode()
                await websocket.send_json({"type": "token", "content": token})
```

### Step 4 — Browser appends each token to the UI

The frontend JavaScript receives each token and appends it to the message bubble as it arrives:

```javascript
const ws = new WebSocket(`wss://api.hydrolife.com/ws/${sessionId}`);

ws.onmessage = (event) => {
    const data = JSON.parse(event.data);
    if (data.type === "token") {
        // Append token to current message bubble
        currentMessageEl.textContent += data.content;
    } else if (data.type === "done") {
        // Response complete — enable send button again
        sendButton.disabled = false;
    }
};
```

### Full picture end to end

```
User types "What is your return policy?" → hits Send
        ↓
Browser opens WebSocket to API Service
        ↓
API Service publishes job to Pub/Sub (returns immediately)
        ↓
LLM Worker picks up job, calls OpenAI with stream=True
        ↓
OpenAI sends tokens one by one:
  "Your" → "return" → "window" → "is" → "30" → "days" ...
        ↓
LLM Worker writes each token to Redis Stream (stream:{request_id})
        ↓
API Service is blocking on XREAD — wakes up for each new token
        ↓
API Service forwards each token over WebSocket to browser
        ↓
Browser appends each token to the message bubble in real time
        ↓
User sees text appear word by word (~50-100ms after first token)
```

### Why Redis Stream instead of sending tokens directly via Pub/Sub?

Redis Stream is the right tool here for three reasons:

1. **Ordering guaranteed** — tokens are stored with sequential IDs so they always arrive in the right order.
2. **Catch-up on reconnect** — if the WebSocket drops and reconnects, the browser can resume from its last received token ID using `XREAD` with that ID. No tokens lost.
3. **Speed** — Redis round-trip is ~0.1ms. Pub/Sub has higher overhead and is designed for job dispatch, not high-frequency token forwarding.

### Latency the user experiences

| Event | Time |
|-------|------|
| User hits Send | 0ms |
| API Service receives and queues | ~10ms |
| LLM Worker picks up job | ~20–50ms (queue wait) |
| OpenAI generates first token | ~200–500ms (model startup) |
| **User sees first word appear** | **~300–600ms** |
| Subsequent tokens arrive | every ~30–80ms |
| Full response complete | ~2–4 seconds total |

This is why streaming feels so much faster than waiting — the user sees something within 300–600ms even though the full response takes 2–4 seconds.

---
