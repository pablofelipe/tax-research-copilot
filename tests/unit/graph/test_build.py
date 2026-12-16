import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

import app.graph.build as graph_build
from app.core.schemas import SourceCitation
from app.graph.build import build_graph


class FakeSequentialLLM:
    def __init__(self, responses: list[str]):
        self._responses = iter(responses)

    def generate(self, system_instruction: str, prompt: str) -> str:
        return next(self._responses)


class FakeRetrieval:
    def __init__(self, citation: SourceCitation):
        self._citation = citation

    def search(self, query: str) -> list[SourceCitation]:
        return [self._citation]


def _citation() -> SourceCitation:
    return SourceCitation(
        source_type="primary",
        document_id="lc-214-2025",
        title="LC 214/2025",
        published_at="2025-01-16",
        content_hash="abc123",
        excerpt="Fica instituida a Contribuicao sobre Bens e Servicos (CBS).",
        url=None,
    )


def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def test_graph_produces_response_without_pausing_when_confidence_is_high():
    llm = FakeSequentialLLM(
        [
            '["Quando o CBS entra em vigor?"]',
            '{"answer": "A partir de 2026, de forma escalonada.", "confidence": 0.9}',
            "[]",
        ]
    )
    graph = build_graph(llm, FakeRetrieval(_citation()), checkpointer=InMemorySaver())

    result = graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=_config("t1"))

    assert "__interrupt__" not in result
    assert result["response"].requires_human_review is False
    assert result["response"].overall_confidence == 0.9


def test_graph_pauses_for_human_review_when_confidence_is_low():
    llm = FakeSequentialLLM(
        [
            '["Quando o CBS entra em vigor?"]',
            '{"answer": "A partir de 2026, de forma escalonada.", "confidence": 0.5}',
            "[]",
        ]
    )
    graph = build_graph(llm, FakeRetrieval(_citation()), checkpointer=InMemorySaver())
    config = _config("t2")

    paused = graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=config)

    assert "__interrupt__" in paused
    assert "response" not in paused
    pause_value = paused["__interrupt__"][0].value
    assert pause_value["sub_answers"][0].answer == "A partir de 2026, de forma escalonada."

    resumed = graph.invoke(Command(resume="approved"), config=config)

    assert resumed["response"].requires_human_review is True
    assert resumed["response"].overall_confidence == 0.5


def test_graph_runs_without_a_checkpointer_when_no_pause_is_needed():
    llm = FakeSequentialLLM(
        [
            '["Quando o CBS entra em vigor?"]',
            '{"answer": "A partir de 2026.", "confidence": 0.9}',
            "[]",
        ]
    )
    graph = build_graph(llm, FakeRetrieval(_citation()))

    result = graph.invoke({"query": "Quando o CBS entra em vigor?"})

    assert result["response"].overall_confidence == 0.9


class NeverCalledLLM:
    def generate(self, system_instruction: str, prompt: str) -> str:
        raise AssertionError("LLM must not be called for an out-of-scope query")


class NeverCalledRetrieval:
    def search(self, query: str) -> list[SourceCitation]:
        raise AssertionError("retrieval must not be called for an out-of-scope query")


def test_graph_rejects_an_out_of_scope_query_without_calling_llm_or_retrieval():
    graph = build_graph(NeverCalledLLM(), NeverCalledRetrieval())

    result = graph.invoke({"query": "Qual a capital da Franca?"})

    assert result["response"].query == "Qual a capital da Franca?"
    assert "escopo" in result["response"].message.lower()


def _low_confidence_llm() -> FakeSequentialLLM:
    return FakeSequentialLLM(
        [
            '["Quando o CBS entra em vigor?"]',
            '{"answer": "A partir de 2026, de forma escalonada.", "confidence": 0.5}',
            "[]",
        ]
    )


def test_longest_path_fits_within_the_step_limit_on_each_invoke():
    graph = build_graph(_low_confidence_llm(), FakeRetrieval(_citation()), checkpointer=InMemorySaver())
    config = _config("t-longest")

    steps_until_pause = len(
        list(graph.stream({"query": "Quando o CBS entra em vigor?"}, config=config))
    )
    steps_on_resume = len(list(graph.stream(Command(resume="approved"), config=config)))

    assert max(steps_until_pause, steps_on_resume) <= graph_build.MAX_GRAPH_STEPS


def test_graph_aborts_a_run_whose_path_exceeds_the_step_limit(monkeypatch):
    monkeypatch.setattr(graph_build, "MAX_GRAPH_STEPS", 3)
    graph = build_graph(_low_confidence_llm(), FakeRetrieval(_citation()), checkpointer=InMemorySaver())

    with pytest.raises(GraphRecursionError):
        graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=_config("t-limit"))


_ONE_SIDED = '[{"topic": "um lado so", "indices": [0], "resolution_note": null}]'
_HIGH_CONFIDENCE_ANSWER = '{"answer": "A partir de 2026, de forma escalonada.", "confidence": 0.9}'


def _discarding_llm() -> FakeSequentialLLM:
    return FakeSequentialLLM(
        ['["Quando o CBS entra em vigor?"]', _HIGH_CONFIDENCE_ANSWER, _ONE_SIDED, _ONE_SIDED]
    )


def test_graph_pauses_for_human_review_when_the_critic_discards_a_group():
    graph = build_graph(_discarding_llm(), FakeRetrieval(_citation()), checkpointer=InMemorySaver())

    paused = graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=_config("t-discard"))

    pause_value = paused["__interrupt__"][0].value
    assert [d.topic for d in pause_value["critic_discards"]] == ["um lado so"]
    assert pause_value["critic_reprompted"] is True


def test_graph_delivers_a_reviewed_response_after_a_critic_discard():
    graph = build_graph(_discarding_llm(), FakeRetrieval(_citation()), checkpointer=InMemorySaver())
    config = _config("t-discard-resume")
    graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=config)

    resumed = graph.invoke(Command(resume="approved"), config=config)

    assert resumed["response"].requires_human_review is True


def test_graph_does_not_pause_when_the_critic_reprompt_succeeds_without_discards():
    llm = FakeSequentialLLM(
        ['["Quando o CBS entra em vigor?"]', _HIGH_CONFIDENCE_ANSWER, _ONE_SIDED, "[]"]
    )
    graph = build_graph(llm, FakeRetrieval(_citation()), checkpointer=InMemorySaver())

    result = graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=_config("t-reprompt"))

    assert "__interrupt__" not in result
    assert (result["critic_reprompted"], result["critic_discards"]) == (True, [])


def test_critique_span_records_the_reprompt_and_each_discard_as_events(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(graph_build, "_tracer", provider.get_tracer("test"))
    graph = build_graph(_discarding_llm(), FakeRetrieval(_citation()), checkpointer=InMemorySaver())

    graph.invoke({"query": "Quando o CBS entra em vigor?"}, config=_config("t-span"))

    critique = next(s for s in exporter.get_finished_spans() if s.name == "critique")
    assert [(e.name, dict(e.attributes)) for e in critique.events] == [
        ("critic.reprompt", {}),
        (
            "critic.discard",
            {
                "critic.topic": "um lado so",
                "critic.reason": "group needs at least two distinct indices, got [0]",
            },
        ),
    ]
