# ADR-0008: Resilience — Recursion Limit, Per-Call Deadlines, and Retry Classification

## Status

Accepted

## Context

The graph and its adapters currently have three resilience gaps, found by reviewing the code rather than by a production incident:

1. **No explicit recursion limit.** No `invoke()` call (`app/api.py`, `app/main.py`, `app/evaluation/langgraph_runner.py`) passes `recursion_limit`, so LangGraph's default of 25 supersteps applies. Today this is not an active risk: the graph built in `app/graph/build.py` is acyclic, and its longest path (`guardrail → plan → research → critique → evaluate → human_review → report`) is 7 nodes. The risk is latent: ADR-0001's rationale for LangGraph includes multi-step state with retry and correction, and the first cycle added to the graph (e.g., Critic sending a sub-question back to the Researcher) turns an implicit, generous default into the only thing bounding a loop.

2. **No per-call deadline.** The `httpx` timeouts configured in the composition roots (60 s for Groq, 600 s for Ollama) are not deadlines for a single `generate()`/`embed()` call:
   - `httpx`'s read timeout bounds the gap between received bytes, not total request duration.
   - `GroqClient` retries a 429 up to 3 times, sleeping for whatever `Retry-After` says with no upper bound — one `generate()` call can take several times its configured timeout.
   - Retrieval has two unbounded legs: the query embedding (Ollama, 600 s) and the pgvector similarity query (no `statement_timeout`).

3. **No distinction between transient and permanent failures.** Only one failure is retried — HTTP 429, and only in `GroqClient`. `OllamaClient` and `OllamaEmbeddingClient` retry nothing; 5xx responses and transport errors (connection refused, read timeout, dropped connection) fail the whole run on the first occurrence. In the other direction, `app/api.py` maps every `httpx.HTTPStatusError` to `503 the LLM provider is unavailable`, including a 401 from an invalid API key — a configuration error reported as an availability problem.

## Decision

### 1. Recursion limit: set once, at graph construction

- `build_graph` applies the limit to the compiled graph via `.with_config(recursion_limit=MAX_GRAPH_STEPS)`, so every caller inherits it without repeating it at each `invoke()` site.
- `MAX_GRAPH_STEPS = 10`: the longest path (7 nodes) plus a small margin. A paused run counts each `invoke()` separately (6 steps up to the interrupt, 2 on resume), so both fit well within it.
- The value is derived from the graph's structure, not chosen arbitrarily, and a test enforces that relationship: it drives the longest path (including a human-review pause and resume) and asserts it completes within the limit. Adding a node or a cycle without revisiting the limit breaks that test instead of silently eating into the margin.
- `GraphRecursionError` is handled in `app/api.py` as a structured JSON 500 — exceeding the limit means the graph's own definition is wrong, not that an upstream dependency failed. Consistent with ADR-0004, an aborted run produces no audit record.

### 2. Failure classification: one function, owned by the adapter layer

A single classification function decides, for any exception raised by an outbound call, which of three classes it belongs to:

| Class | Examples | Behavior |
|---|---|---|
| **Transient** | HTTP 429, 500, 502, 503, 504; `httpx.TransportError` (connect/read/write timeouts, connection refused, remote protocol error) | Retried, within the call's deadline |
| **Permanent** | Any other 4xx (400, 401, 403, 404, 422) | Raised immediately, never retried |
| **Malformed LLM output** | `PlannerError`, `ResearcherError`, `CriticError` | Out of scope for this retry layer (see Alternatives Considered) |

Exceptions leaving the adapter layer are translated into two provider-neutral exception types defined next to the ports in `app/core`: `ProviderUnavailableError` (transient, retries exhausted or deadline exceeded) and `ProviderRejectedError` (permanent). `app/api.py` then depends on those, not on `httpx`, and maps them to distinct responses: 503 for unavailable, 502 for rejected. This keeps the classification in exactly one place instead of being re-derived from HTTP status codes at the API boundary.

### 3. Retry: a decorator over the ports, not inside each adapter

- `RetryingLLM` implements `LLMPort` and wraps any `LLMPort`; `RetryingEmbedding` does the same for `EmbeddingPort`. Both live in `app/adapters/` and share one retry loop.
- The 429/`Retry-After` loop currently inside `GroqClient` moves into this decorator. `GroqClient` and `OllamaClient` become single-attempt adapters again, and Ollama gains retry for free.
- **Backoff:** exponential with full jitter (base 1 s, factor 2, cap 30 s). If the provider sends `Retry-After`, that value takes precedence over the computed backoff.
- **Attempts:** at most 4 (1 initial + 3 retries), matching `GroqClient`'s current behavior.
- **Observability:** each retry adds a span event (`retry`, with attempt number, failure class, and chosen delay) to the current node span from ADR-0005, so a slow run's trace shows *why* it was slow instead of only *that* it was.
- Clock and sleep are injected, so retry and deadline behavior is unit-tested deterministically with `httpx.MockTransport`, without real waiting.

### 4. Per-call deadline: enforced by the retry loop

- Each wrapped call has a total deadline covering all attempts and all waits. Before sleeping, the retry loop checks remaining time: if the next wait (backoff or `Retry-After`) would exceed the deadline, it raises `ProviderUnavailableError` immediately instead of sleeping and failing later.
- `httpx` timeouts are configured per phase (`httpx.Timeout(connect=..., read=...)`) rather than as one number, so a dead host fails on connect in seconds instead of waiting out a read timeout sized for slow CPU inference.
- The pgvector retrieval connection sets a server-side `statement_timeout` via connection options, bounding the database leg of retrieval independently of the embedding leg.
- Values are set per environment in the composition roots (`app/api_main.py`, `app/main.py`, `app/evaluate.py`), never in the domain. Starting points:

| Call | Connect | Read | Deadline (all attempts) |
|---|---|---|---|
| Groq `generate` (hosted demo) | 5 s | 60 s | 120 s |
| Ollama `generate` (local, CPU-only) | 5 s | 600 s | 900 s |
| Ollama `embed` | 5 s | 60 s | 120 s |
| pgvector similarity query | — | — | `statement_timeout` 10 s |

The Ollama read timeout stays at 600 s on purpose: CPU-only Llama 3.1 8B legitimately takes minutes per call (see `TROUBLESHOOTING.md` and ADR-0001's Known Limitations). These values are starting points to be revisited against real traces, not measured optima.

## Consequences

**Positive**

- A transient blip (a 503, a dropped connection, a rate-limit window) no longer fails a multi-minute run that would have succeeded seconds later — on both providers, not just Groq.
- A permanent failure (bad API key, wrong model name) fails fast and is reported as what it is, instead of as provider unavailability.
- Every outbound call has a bounded worst-case duration, so `/ask` can no longer hang on an unbounded sleep chain.
- Retry policy lives in one decorator with one classification function; adapters go back to doing one thing (translating one request).
- The recursion limit becomes a tested property of the graph's structure, ready for the first cycle instead of discovered by it.

**Negative**

- A retried LLM call is a repeated, billable request. Bounded by the attempt cap and deadline, but it means cost per run is no longer strictly one request per logical LLM call; retry span events make this visible rather than hidden.
- Retrying a request is only safe because every outbound call here is a read or a pure generation with no side effects. A future adapter with side effects (e.g., a write through the Go ingestion service) must not reuse this decorator without its own idempotency decision.
- No deadline yet exists for a whole graph run — only per call. A run's worst case is the sum of its calls' deadlines, which for local Ollama is long by design.

## Alternatives Considered

- **LangGraph's node-level `RetryPolicy`:** rejected for transport failures. It re-executes the entire node, and the `research` node processes every sub-question sequentially — one transient failure on the last sub-question would redo all of them, which is exactly the per-minute token budget exhaustion the Groq 429 handling exists to avoid. Node-level retry remains the natural fit for a future *correction* loop (Critic → Researcher), which is a different decision.
- **Re-prompting on malformed LLM output** (retrying when `PlannerError`/`CriticError`/`ResearcherError` is raised): deferred. It is a different kind of retry — non-deterministic, a full billable call each time, and able to mask a prompt defect behind an eventual lucky success. It deserves its own decision with its own evaluation evidence, not to ride along with transport retry.
- **A thread-based timeout wrapper** (run the call in a worker thread, `future.result(timeout=...)`): rejected. It cannot cancel a synchronous HTTP call; it only stops waiting for it, leaving the request running in the background and consuming provider quota for a result nobody reads.
- **`httpx` transport-level retries** (`HTTPTransport(retries=...)`): rejected as the main mechanism — it only retries connection establishment failures, not status codes like 429/503, and knows nothing about `Retry-After` or a deadline. Not needed on top of the decorator either.
- **The `tenacity` library:** a reasonable option that supports classification predicates, jittered backoff, and stop-after-delay. Not adopted because the required loop (classification + `Retry-After` precedence + deadline check before sleeping) is small, and a hand-written loop with injected clock and sleep keeps the tests free of library-specific patching. Revisit if the retry logic grows beyond that.
- **Leaving the recursion limit at LangGraph's default:** rejected — it works today only because the graph is acyclic, and 25 is a value nobody derived from this graph's structure.

## Open Questions Tracked for Future ADRs

- A deadline for an entire graph run (not just per call), which requires cooperative cancellation between nodes rather than another timeout layer.
- Re-prompting on malformed LLM output, with evaluation-dataset evidence on whether it improves grounded answers or just hides prompt defects.
- Reconnecting the PostgreSQL retrieval connection after a dropped connection; in this ADR a database error is not retried, because retrying on the same broken connection cannot succeed.
- Tuning the timeout/deadline table above against real traces from the hosted demo and local runs.
