import argparse
import sys

import httpx
from langgraph.checkpoint.postgres import PostgresSaver

from app.adapters.ollama_client import OllamaClient
from app.adapters.ollama_embedding_client import OllamaEmbeddingClient
from app.adapters.pgvector_chunk_repository import PgVectorChunkRepository
from app.adapters.pgvector_retrieval_adapter import PgVectorRetrievalAdapter
from app.adapters.retry import RetryingEmbedding, RetryingLLM
from app.call_limits import OLLAMA_EMBED, OLLAMA_GENERATE, connect_for_retrieval
from app.evaluation.dataset import load_dataset
from app.evaluation.harness import run_suite
from app.evaluation.langgraph_runner import LangGraphRunner
from app.graph.build import build_graph
from app.main import DEFAULT_DATABASE_URL, DEFAULT_OLLAMA_URL, EMBEDDING_MODEL, LLM_MODEL
from app.observability.tracing import DEFAULT_OTLP_ENDPOINT, configure_tracing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the evaluation dataset against the real graph (Ollama + pgvector)."
    )
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    parser.add_argument(
        "--limit", type=int, default=None, help="only run the first N cases (for a quick smoke run)"
    )
    parser.add_argument("--otlp-endpoint", default=DEFAULT_OTLP_ENDPOINT)
    args = parser.parse_args(argv)

    configure_tracing("tax-research-copilot-evaluate", args.otlp_endpoint)

    cases = load_dataset()
    if args.limit is not None:
        cases = cases[: args.limit]

    # Separate clients: generation and embedding have different read timeouts.
    llm_http = httpx.Client(base_url=args.ollama_url, timeout=OLLAMA_GENERATE.http_timeout())
    llm = RetryingLLM(
        OllamaClient(model=LLM_MODEL, client=llm_http), deadline=OLLAMA_GENERATE.deadline
    )
    embedding_http = httpx.Client(base_url=args.ollama_url, timeout=OLLAMA_EMBED.http_timeout())
    embedding = RetryingEmbedding(
        OllamaEmbeddingClient(model=EMBEDDING_MODEL, client=embedding_http),
        deadline=OLLAMA_EMBED.deadline,
    )

    conn = connect_for_retrieval(args.database_url)
    chunk_repository = PgVectorChunkRepository(conn)
    retrieval = PgVectorRetrievalAdapter(embedding=embedding, chunk_repository=chunk_repository)

    with PostgresSaver.from_conn_string(args.database_url) as checkpointer:
        checkpointer.setup()
        graph = build_graph(llm, retrieval, checkpointer=checkpointer)
        runner = LangGraphRunner(graph)

        suite = run_suite(runner, cases)

    for result in suite.case_results:
        status = "PASS" if result.passed else "FAIL"
        print(
            f"[{status}] {result.case_id} "
            f"(grounded={result.groundedness_ok}, "
            f"missing={result.keyword_misses}, "
            f"human_review={result.requires_human_review}, "
            f"latency={result.latency_seconds:.1f}s)"
        )

    print(
        f"\n{len(suite.case_results)} cases, "
        f"pass_rate={suite.pass_rate:.0%}, "
        f"avg_latency={suite.average_latency_seconds:.1f}s"
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
