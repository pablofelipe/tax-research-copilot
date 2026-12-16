"""Timeouts and deadlines for every outbound call, per ADR-0008's table.

Kept in one module so the composition roots (api_main, main, evaluate,
index) share the same numbers instead of each hard-coding its own. These
are starting points to be revisited against real traces, not measured
optima.
"""

from dataclasses import dataclass

import httpx
import psycopg


@dataclass(frozen=True)
class CallLimits:
    """Per-phase httpx timeouts plus the total deadline for one logical call
    (all attempts and retry waits), enforced by the retry decorators.
    """

    connect: float
    read: float
    deadline: float

    def http_timeout(self) -> httpx.Timeout:
        # Separate phases so a dead host fails on connect in seconds instead
        # of waiting out a read timeout sized for slow CPU inference.
        return httpx.Timeout(self.read, connect=self.connect)


GROQ_GENERATE = CallLimits(connect=5.0, read=60.0, deadline=120.0)
# CPU-only Llama 3.1 8B legitimately takes minutes per call.
OLLAMA_GENERATE = CallLimits(connect=5.0, read=600.0, deadline=900.0)
OLLAMA_EMBED = CallLimits(connect=5.0, read=60.0, deadline=120.0)

PGVECTOR_STATEMENT_TIMEOUT_MS = 10_000


def connect_for_retrieval(database_url: str) -> psycopg.Connection:
    """Opens the connection used for similarity search, with a server-side
    statement_timeout bounding the database leg of retrieval independently
    of the query-embedding leg.
    """
    return psycopg.connect(
        database_url,
        autocommit=True,
        options=f"-c statement_timeout={PGVECTOR_STATEMENT_TIMEOUT_MS}",
    )
