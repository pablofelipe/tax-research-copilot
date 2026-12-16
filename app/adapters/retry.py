import random
import time
from collections.abc import Callable
from enum import Enum
from typing import TypeVar

import httpx
from opentelemetry import trace

from app.core.errors import ProviderRejectedError, ProviderUnavailableError
from app.core.ports import EmbeddingPort, LLMPort

T = TypeVar("T")

_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})


class FailureClass(Enum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"


def classify(exc: BaseException) -> FailureClass | None:
    """Decides whether a failed outbound call is worth retrying (ADR-0008).

    Returns None for anything that is not an outbound-call failure (e.g. a
    malformed response body), which the retry loop lets propagate untouched.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code in _TRANSIENT_STATUSES:
            return FailureClass.TRANSIENT
        return FailureClass.PERMANENT
    if isinstance(exc, httpx.TransportError):
        return FailureClass.TRANSIENT
    return None


def _retry_after_seconds(exc: BaseException) -> float | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    header = exc.response.headers.get("retry-after")
    if header is None:
        return None
    try:
        return float(header)
    except ValueError:
        # Retry-After may also be an HTTP date; not worth parsing for the
        # providers in use, so fall back to the computed backoff.
        return None


class _Retrier:
    """The single retry loop shared by every retrying port decorator.

    Backoff is exponential with full jitter; a provider's Retry-After, when
    present, takes precedence. An optional deadline bounds the whole call,
    attempts and waits together: a wait that would pass it fails the call
    before sleeping. The deadline is only checked between attempts, so a
    single attempt can overrun it by at most its own httpx timeout. Clock,
    sleep and jitter are injected so the loop is unit-tested
    deterministically, without real waiting.
    """

    def __init__(
        self,
        *,
        sleep: Callable[[float], None],
        jitter: Callable[[float, float], float],
        max_attempts: int,
        base_delay: float,
        max_delay: float,
        clock: Callable[[], float],
        deadline: float | None,
    ):
        self._clock = clock
        self._deadline = deadline
        self._sleep = sleep
        self._jitter = jitter
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay

    def call(self, operation: Callable[[], T]) -> T:
        started_at = self._clock()
        attempt = 1
        while True:
            try:
                return operation()
            except Exception as exc:
                failure_class = classify(exc)
                if failure_class is None:
                    raise
                if failure_class is FailureClass.PERMANENT:
                    raise ProviderRejectedError(str(exc)) from exc
                if attempt >= self._max_attempts:
                    raise ProviderUnavailableError(
                        f"still failing after {attempt} attempts: {exc}"
                    ) from exc

                delay = self._delay_for(exc, attempt)
                if self._would_pass_deadline(started_at, delay):
                    # Sleeping only to fail afterwards wastes the caller's
                    # time; give up now (ADR-0008).
                    raise ProviderUnavailableError(
                        f"next retry in {delay:.1f}s would pass the "
                        f"{self._deadline:.0f}s deadline: {exc}"
                    ) from exc
                trace.get_current_span().add_event(
                    "retry",
                    {
                        "retry.attempt": attempt,
                        "retry.failure_class": failure_class.value,
                        "retry.delay_seconds": delay,
                        "retry.error": type(exc).__name__,
                    },
                )
                self._sleep(delay)
                attempt += 1

    def _would_pass_deadline(self, started_at: float, delay: float) -> bool:
        if self._deadline is None:
            return False
        return self._clock() - started_at + delay > self._deadline

    def _delay_for(self, exc: BaseException, attempt: int) -> float:
        retry_after = _retry_after_seconds(exc)
        if retry_after is not None:
            return retry_after
        ceiling = min(self._max_delay, self._base_delay * 2 ** (attempt - 1))
        return self._jitter(0.0, ceiling)


class RetryingLLM:
    """LLMPort decorator adding transient-failure retry to any LLM adapter,
    so concrete adapters stay single-attempt (ADR-0008).
    """

    def __init__(
        self,
        inner: LLMPort,
        *,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        max_attempts: int = 4,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
    ):
        self._inner = inner
        self._retrier = _Retrier(
            sleep=sleep,
            jitter=jitter,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
            clock=clock,
            deadline=deadline,
        )

    def generate(self, system_instruction: str, prompt: str) -> str:
        return self._retrier.call(
            lambda: self._inner.generate(system_instruction, prompt)
        )


class RetryingEmbedding:
    """EmbeddingPort decorator with the same retry policy as RetryingLLM."""

    def __init__(
        self,
        inner: EmbeddingPort,
        *,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        max_attempts: int = 4,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
    ):
        self._inner = inner
        self._retrier = _Retrier(
            sleep=sleep,
            jitter=jitter,
            max_attempts=max_attempts,
            base_delay=base_delay,
            max_delay=max_delay,
            clock=clock,
            deadline=deadline,
        )

    def embed(self, text: str) -> list[float]:
        return self._retrier.call(lambda: self._inner.embed(text))
