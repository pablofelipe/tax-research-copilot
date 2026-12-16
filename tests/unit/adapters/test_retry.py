import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.adapters.retry import FailureClass, RetryingEmbedding, RetryingLLM, classify
from app.core.errors import ProviderRejectedError, ProviderUnavailableError

_REQUEST = httpx.Request("POST", "https://provider.local/endpoint")


def _status_error(status: int, headers: dict | None = None) -> httpx.HTTPStatusError:
    response = httpx.Response(status, headers=headers, request=_REQUEST)
    return httpx.HTTPStatusError(
        f"status {status}", request=_REQUEST, response=response
    )


class ScriptedLLM:
    """Raises or returns each scripted outcome in order, one per call."""

    def __init__(self, outcomes: list):
        self._outcomes = list(outcomes)
        self.calls = 0

    def generate(self, system_instruction: str, prompt: str) -> str:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ScriptedEmbedding:
    def __init__(self, outcomes: list):
        self._outcomes = list(outcomes)
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _upper_bound(low: float, high: float) -> float:
    return high


def _retrying(inner, slept: list[float], **kwargs) -> RetryingLLM:
    return RetryingLLM(inner, sleep=slept.append, jitter=_upper_bound, **kwargs)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_classifies_rate_limit_and_server_errors_as_transient(status):
    assert classify(_status_error(status)) is FailureClass.TRANSIENT


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_classifies_other_client_errors_as_permanent(status):
    assert classify(_status_error(status)) is FailureClass.PERMANENT


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused", request=_REQUEST),
        httpx.ReadTimeout("read timed out", request=_REQUEST),
        httpx.RemoteProtocolError("server disconnected", request=_REQUEST),
    ],
)
def test_classifies_transport_errors_as_transient(exc):
    assert classify(exc) is FailureClass.TRANSIENT


def test_does_not_classify_errors_that_are_not_outbound_call_failures():
    assert classify(ValueError("not an upstream failure")) is None


def test_returns_the_inner_result_without_sleeping_when_the_first_call_succeeds():
    slept: list[float] = []
    llm = _retrying(ScriptedLLM(["ok"]), slept)

    assert (llm.generate("sys", "prompt"), slept) == ("ok", [])


def test_retries_a_transient_failure_and_returns_the_eventual_result():
    inner = ScriptedLLM(
        [_status_error(503), httpx.ConnectError("down", request=_REQUEST), "ok"]
    )
    llm = _retrying(inner, [])

    assert (llm.generate("sys", "prompt"), inner.calls) == ("ok", 3)


def test_waits_for_retry_after_instead_of_the_computed_backoff():
    slept: list[float] = []
    llm = _retrying(
        ScriptedLLM([_status_error(429, {"retry-after": "7"}), "ok"]), slept
    )

    llm.generate("sys", "prompt")

    assert slept == [7.0]


def test_backs_off_exponentially_when_the_provider_sends_no_retry_after():
    slept: list[float] = []
    inner = ScriptedLLM(
        [_status_error(503), _status_error(503), _status_error(503), "ok"]
    )
    llm = _retrying(inner, slept)

    llm.generate("sys", "prompt")

    assert slept == [1.0, 2.0, 4.0]


def test_caps_the_backoff_at_the_maximum_delay():
    slept: list[float] = []
    inner = ScriptedLLM(
        [_status_error(503), _status_error(503), _status_error(503), "ok"]
    )
    llm = _retrying(inner, slept, max_delay=1.5)

    llm.generate("sys", "prompt")

    assert slept == [1.0, 1.5, 1.5]


def test_falls_back_to_backoff_when_retry_after_is_not_a_number_of_seconds():
    slept: list[float] = []
    retry_after_date = {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}
    llm = _retrying(ScriptedLLM([_status_error(429, retry_after_date), "ok"]), slept)

    llm.generate("sys", "prompt")

    assert slept == [1.0]


def test_raises_provider_unavailable_after_exhausting_attempts():
    inner = ScriptedLLM([_status_error(503)] * 4)
    llm = _retrying(inner, [], max_attempts=4)

    with pytest.raises(ProviderUnavailableError):
        llm.generate("sys", "prompt")

    assert inner.calls == 4


def test_raises_provider_rejected_immediately_on_a_permanent_failure():
    slept: list[float] = []
    inner = ScriptedLLM([_status_error(401), "never reached"])
    llm = _retrying(inner, slept)

    with pytest.raises(ProviderRejectedError):
        llm.generate("sys", "prompt")

    assert (inner.calls, slept) == (1, [])


def test_lets_unclassified_errors_propagate_without_retrying():
    inner = ScriptedLLM([KeyError("choices"), "never reached"])
    llm = _retrying(inner, [])

    with pytest.raises(KeyError):
        llm.generate("sys", "prompt")

    assert inner.calls == 1


def test_records_each_retry_as_an_event_on_the_current_span():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    llm = _retrying(ScriptedLLM([_status_error(503), "ok"]), [])

    with provider.get_tracer("test").start_as_current_span("research"):
        llm.generate("sys", "prompt")

    event = exporter.get_finished_spans()[0].events[0]
    assert (event.name, dict(event.attributes)) == (
        "retry",
        {
            "retry.attempt": 1,
            "retry.failure_class": "transient",
            "retry.delay_seconds": 1.0,
            "retry.error": "HTTPStatusError",
        },
    )


def test_embedding_retries_a_transient_failure_and_returns_the_eventual_result():
    inner = ScriptedEmbedding([_status_error(502), [0.1, 0.2]])
    embedding = RetryingEmbedding(inner, sleep=lambda _: None, jitter=_upper_bound)

    assert embedding.embed("texto") == [0.1, 0.2]


def test_embedding_raises_provider_rejected_on_a_permanent_failure():
    embedding = RetryingEmbedding(
        ScriptedEmbedding([_status_error(404)]),
        sleep=lambda _: None,
        jitter=_upper_bound,
    )

    with pytest.raises(ProviderRejectedError):
        embedding.embed("texto")


class FakeClock:
    """A monotonic clock that only moves when a test (or a fake sleep) moves it."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class SlowScriptedLLM(ScriptedLLM):
    """A ScriptedLLM whose every attempt costs `seconds_per_call` on the fake clock."""

    def __init__(self, outcomes: list, clock: FakeClock, seconds_per_call: float):
        super().__init__(outcomes)
        self._clock = clock
        self._seconds_per_call = seconds_per_call

    def generate(self, system_instruction: str, prompt: str) -> str:
        self._clock.now += self._seconds_per_call
        return super().generate(system_instruction, prompt)


def _with_deadline(
    inner, clock: FakeClock, slept: list[float], deadline: float
) -> RetryingLLM:
    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.sleep(seconds)

    return RetryingLLM(
        inner, sleep=sleep, jitter=_upper_bound, clock=clock, deadline=deadline
    )


def test_fails_without_sleeping_when_retry_after_would_pass_the_deadline():
    clock = FakeClock()
    slept: list[float] = []
    inner = ScriptedLLM([_status_error(429, {"retry-after": "30"}), "never reached"])
    llm = _with_deadline(inner, clock, slept, deadline=10.0)

    with pytest.raises(ProviderUnavailableError):
        llm.generate("sys", "prompt")

    assert (inner.calls, slept) == (1, [])


def test_retries_when_the_wait_fits_within_the_deadline():
    clock = FakeClock()
    slept: list[float] = []
    inner = ScriptedLLM([_status_error(429, {"retry-after": "5"}), "ok"])
    llm = _with_deadline(inner, clock, slept, deadline=10.0)

    assert (llm.generate("sys", "prompt"), slept) == ("ok", [5.0])


def test_counts_time_spent_on_failed_attempts_against_the_deadline():
    clock = FakeClock()
    slept: list[float] = []
    inner = SlowScriptedLLM(
        [_status_error(503), "never reached"], clock, seconds_per_call=9.5
    )
    llm = _with_deadline(inner, clock, slept, deadline=10.0)

    with pytest.raises(ProviderUnavailableError):
        llm.generate("sys", "prompt")

    assert (inner.calls, slept) == (1, [])


def test_the_deadline_starts_fresh_for_each_call():
    clock = FakeClock()
    slept: list[float] = []
    inner = ScriptedLLM(
        [
            _status_error(429, {"retry-after": "6"}),
            "first",
            _status_error(429, {"retry-after": "6"}),
            "second",
        ]
    )
    llm = _with_deadline(inner, clock, slept, deadline=10.0)

    assert (llm.generate("sys", "a"), llm.generate("sys", "b")) == ("first", "second")


def test_embedding_honors_the_deadline_too():
    clock = FakeClock()
    embedding = RetryingEmbedding(
        ScriptedEmbedding([_status_error(429, {"retry-after": "30"}), [0.1]]),
        sleep=clock.sleep,
        jitter=_upper_bound,
        clock=clock,
        deadline=10.0,
    )

    with pytest.raises(ProviderUnavailableError):
        embedding.embed("texto")
