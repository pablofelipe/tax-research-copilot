# Tax Research Copilot

[![CI](https://github.com/pablofelipe/tax-research-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/pablofelipe/tax-research-copilot/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

A multi-step research assistant for Brazil's consumption tax reform (EC 132/2023, LC 214/2025, and the infralegal regulation that follows it through the 2026–2033 transition).

> **Not legal or tax advice.** See [DISCLAIMER.md](DISCLAIMER.md).

## Scope

A question in this domain typically requires synthesizing several sources that change over time and sometimes disagree — statute text, subsequent regulation, and interpretive positions published by law firms. This project decomposes such a question into independently verifiable sub-questions, retrieves cited excerpts for each one, flags disagreement between sources instead of silently picking one, and pauses for human review when confidence is low.

**Out of scope**: tax law outside the consumption reform (income tax, labor tax, etc.), court case law, and binding legal opinions — the system cites and synthesizes sources, it does not replace a legal opinion.

## Architecture

A five-node state graph (Planner → Researcher → Critic → Evaluator → Report Generator), orchestrated with LangGraph and checkpointed to PostgreSQL, so a human-review pause survives a process restart. The LLM is Llama 3.1 8B served locally through Ollama, and retrieval is backed by pgvector with embeddings from nomic-embed-text (also served locally through Ollama). Source ingestion and versioning run as a separate Go service.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full diagram and component map, and [`docs/adr/`](docs/adr/) for the reasoning behind each decision:

- [ADR-0001](docs/adr/0001-langgraph-orchestration-for-multi-step-tax-research.md) — why LangGraph, the graph structure, the output schema, the confidence threshold, the vector store choice, and the Go service's v1 scope.
- [ADR-0002](docs/adr/0002-evaluator-confidence-aggregation.md) — how the Evaluator aggregates sub-answer confidence and when it forces human review.
- [ADR-0003](docs/adr/0003-local-container-packaging.md) — how the Python and Go services are packaged as containers for local use.
- [ADR-0004](docs/adr/0004-audit-trail-persistence.md) — what gets recorded for every completed run, and why it's written from the CLI rather than a graph node.
- [ADR-0005](docs/adr/0005-opentelemetry-instrumentation.md) — how graph nodes and the ingestion CLI are traced, and why there's no Python↔Go trace propagation yet.
- [ADR-0006](docs/adr/0006-ci-scope.md) — what runs in CI, and why the real evaluation harness doesn't.
- [ADR-0007](docs/adr/0007-hosted-demo-deployment.md) — hosting target, HTTP entry point, hosted LLM provider, and access control for the live demo.
- [ADR-0008](docs/adr/0008-resilience-recursion-limit-deadlines-retry-classification.md) — the graph's explicit step limit, per-call deadlines for LLM and retrieval calls, and which failures are retried versus surfaced immediately.
- [ADR-0009](docs/adr/0009-critic-malformed-output-reprompt-then-discard.md) — how the Critic handles malformed conflict groups: one re-prompt with the validation errors, then a visible discard that forces human review.

## Getting started

```bash
uv sync
docker compose up -d                                  # PostgreSQL + pgvector, Ollama, and Jaeger
docker exec tax-research-copilot-ollama-1 ollama pull llama3.1:8b
docker exec tax-research-copilot-ollama-1 ollama pull nomic-embed-text
uv run pytest

# Ask a real question against the compiled graph:
uv run python -m app.main "Uma pergunta sobre a reforma tributaria"
# Traces land in Jaeger at http://localhost:16686

# Run the versioned evaluation dataset against the real graph (slow on CPU-only inference; use --limit for a quick check):
uv run python -m app.evaluate --limit 1
```

### Running in containers instead of native toolchains

The app (Python) and ingestion (Go) images are opt-in — `docker compose up -d` still only starts PostgreSQL and Ollama (see [ADR-0003](docs/adr/0003-local-container-packaging.md)):

```bash
docker compose build app ingestion
docker compose run --rm app python -m app.main --database-url postgres://tax_research:tax_research@postgres:5432/tax_research --ollama-url http://ollama:11434 --otlp-endpoint http://jaeger:4318/v1/traces "Uma pergunta sobre a reforma tributaria"
docker compose run --rm ingestion --url <dou-page-url> --document-id <id> --database-url postgres://tax_research:tax_research@postgres:5432/tax_research --otlp-endpoint jaeger:4318
```

## Deployment

For how the hosted demo environment is set up and operated, see [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Troubleshooting

Hit a real problem running this locally (Docker Desktop, WSL, Ollama, timeouts)? See [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) — every entry there is an issue actually hit while building this project, with what actually fixed it.

## Status

Early development. See [`docs/ROADMAP.md`](docs/ROADMAP.md) for the current checklist of what's done, in progress, and pending.

## More

- [DISCLAIMER.md](DISCLAIMER.md) — what this system does and does not guarantee; it is not legal or tax advice.
- [SECURITY.md](SECURITY.md) — how to report a vulnerability.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) — community standards for this repository.
- [LICENSE](LICENSE) — Apache License 2.0.
