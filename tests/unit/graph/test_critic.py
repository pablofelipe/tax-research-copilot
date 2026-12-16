import pytest

from app.core.schemas import CriticDiscard, SourceCitation, SubAnswer
from app.graph.critic import Critic, CriticError, validate_conflict_groups


def _citation(**overrides) -> SourceCitation:
    defaults = dict(
        source_type="primary",
        document_id="lc-214-2025",
        title="LC 214/2025",
        published_at="2025-01-16",
        content_hash="abc123",
        excerpt="Fica instituida a Contribuicao sobre Bens e Servicos (CBS).",
        url=None,
    )
    defaults.update(overrides)
    return SourceCitation(**defaults)


def _sub_answer(**overrides) -> SubAnswer:
    defaults = dict(
        sub_question="Quando o CBS entra em vigor?",
        answer="A partir de 2026, de forma escalonada.",
        citations=[_citation()],
        confidence=0.9,
    )
    defaults.update(overrides)
    return SubAnswer(**defaults)


class ScriptedLLM:
    """Returns one scripted response per call and records every prompt."""

    def __init__(self, responses: list[str]):
        self._responses = list(responses)
        self.prompts: list[str] = []

    def generate(self, system_instruction: str, prompt: str) -> str:
        self.prompts.append(prompt)
        return self._responses[len(self.prompts) - 1]


_VALID_GROUP = '{"topic": "vigencia", "indices": [0, 1], "resolution_note": null}'
_ONE_SIDED_GROUP = '{"topic": "um lado so", "indices": [2], "resolution_note": null}'


class FakeLLM:
    def __init__(self, response: str):
        self.response = response
        self.last_prompt: str | None = None
        self.last_system_instruction: str | None = None

    def generate(self, system_instruction: str, prompt: str) -> str:
        self.last_prompt = prompt
        self.last_system_instruction = system_instruction
        return self.response


def test_verify_returns_supported_true_when_llm_confirms():
    llm = FakeLLM('{"supported": true, "reason": "o trecho sustenta a afirmacao"}')
    critic = Critic(llm)

    result = critic.verify(_sub_answer())

    assert result.supported is True
    assert result.reason == "o trecho sustenta a afirmacao"


def test_verify_returns_supported_false_when_llm_denies():
    llm = FakeLLM('{"supported": false, "reason": "o trecho nao menciona a data"}')
    critic = Critic(llm)

    result = critic.verify(_sub_answer())

    assert result.supported is False


def test_verify_raises_when_llm_response_is_not_valid_json():
    llm = FakeLLM("isso nao e json")
    critic = Critic(llm)

    with pytest.raises(CriticError):
        critic.verify(_sub_answer())


def test_verify_raises_when_llm_response_missing_supported_field():
    llm = FakeLLM('{"reason": "sem veredito"}')
    critic = Critic(llm)

    with pytest.raises(CriticError):
        critic.verify(_sub_answer())


def test_detect_conflicts_returns_empty_list_when_llm_reports_no_conflicts():
    llm = FakeLLM("[]")
    critic = Critic(llm)
    sub_answers = [_sub_answer()]

    conflicts = critic.detect_conflicts(sub_answers)

    assert conflicts.disputes == []


def test_detect_conflicts_groups_subanswers_by_indices():
    llm = FakeLLM(
        '[{"topic": "vigencia do split payment", "indices": [0, 1], '
        '"resolution_note": "Receita Federal ainda nao publicou posicao"}]'
    )
    critic = Critic(llm)
    sub_answers = [
        _sub_answer(answer="Vigora a partir de 2026."),
        _sub_answer(answer="Vigora a partir de 2027, segundo parecer de escritorio."),
    ]

    conflicts = critic.detect_conflicts(sub_answers)

    assert len(conflicts.disputes) == 1
    assert conflicts.disputes[0].topic == "vigencia do split payment"
    assert conflicts.disputes[0].positions == sub_answers
    assert conflicts.disputes[0].resolution_note == "Receita Federal ainda nao publicou posicao"


def test_conflict_instruction_requires_at_least_two_distinct_indices_per_group():
    llm = FakeLLM("[]")
    critic = Critic(llm)

    critic.detect_conflicts([_sub_answer(), _sub_answer()])

    assert "pelo menos dois indices distintos" in llm.last_system_instruction


def test_validate_conflict_groups_keeps_valid_groups_next_to_invalid_ones():
    sub_answers = [_sub_answer(), _sub_answer(), _sub_answer()]
    parsed = [
        {"topic": "valido", "indices": [0, 1], "resolution_note": None},
        {"topic": "um lado so", "indices": [2], "resolution_note": None},
    ]

    disputes, _ = validate_conflict_groups(parsed, sub_answers)

    assert [d.topic for d in disputes] == ["valido"]


@pytest.mark.parametrize(
    "group, expected_topic",
    [
        ({"topic": "um lado so", "indices": [2]}, "um lado so"),
        ({"topic": "repetido", "indices": [1, 1]}, "repetido"),
        ({"topic": "fora do intervalo", "indices": [0, 7]}, "fora do intervalo"),
        ({"topic": "negativo", "indices": [-1, 0]}, "negativo"),
        ({"topic": "nao inteiro", "indices": [0, "1"]}, "nao inteiro"),
        ({"topic": "booleano", "indices": [True, 0]}, "booleano"),
        ({"topic": "indices nao lista", "indices": 3}, "indices nao lista"),
        ({"indices": [0, 1]}, None),
        ("nao e objeto", None),
    ],
)
def test_validate_conflict_groups_rejects_invalid_group_with_its_topic(group, expected_topic):
    sub_answers = [_sub_answer(), _sub_answer(), _sub_answer()]

    disputes, rejections = validate_conflict_groups([group], sub_answers)

    assert disputes == []
    assert [r.topic for r in rejections] == [expected_topic]


def test_validate_conflict_groups_explains_why_a_group_was_rejected():
    sub_answers = [_sub_answer(), _sub_answer(), _sub_answer()]

    _, rejections = validate_conflict_groups([{"topic": "um lado so", "indices": [2]}], sub_answers)

    assert rejections == [
        CriticDiscard(topic="um lado so", reason="group needs at least two distinct indices, got [2]")
    ]


def test_detect_conflicts_makes_a_single_call_when_the_first_response_is_valid():
    llm = ScriptedLLM([f"[{_VALID_GROUP}]"])

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer()])

    assert (len(llm.prompts), result.reprompted, result.discards) == (1, False, [])


def test_detect_conflicts_uses_the_corrected_response_after_a_reprompt():
    llm = ScriptedLLM([f"[{_VALID_GROUP}, {_ONE_SIDED_GROUP}]", f"[{_VALID_GROUP}]"])

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer(), _sub_answer()])

    assert ([d.topic for d in result.disputes], result.discards, result.reprompted) == (
        ["vigencia"],
        [],
        True,
    )


def test_reprompt_includes_the_previous_response_and_the_rejection_reasons():
    first = f"[{_ONE_SIDED_GROUP}]"
    llm = ScriptedLLM([first, "[]"])

    Critic(llm).detect_conflicts([_sub_answer(), _sub_answer(), _sub_answer()])

    reprompt = llm.prompts[1]
    assert first in reprompt
    assert "group needs at least two distinct indices, got [2]" in reprompt


def test_reprompt_keeps_the_original_sub_answers_in_the_prompt():
    llm = ScriptedLLM(["isso nao e json", "[]"])

    Critic(llm).detect_conflicts([_sub_answer(answer="Vigora a partir de 2026.")])

    assert "Vigora a partir de 2026." in llm.prompts[1]


def test_detect_conflicts_keeps_valid_groups_and_discards_invalid_ones_after_a_failed_reprompt():
    still_invalid = f"[{_VALID_GROUP}, {_ONE_SIDED_GROUP}]"
    llm = ScriptedLLM([still_invalid, still_invalid])

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer(), _sub_answer()])

    assert [d.topic for d in result.disputes] == ["vigencia"]
    assert result.discards == [
        CriticDiscard(topic="um lado so", reason="group needs at least two distinct indices, got [2]")
    ]


@pytest.mark.parametrize("response", ["isso nao e json", '{"topic": "x"}'])
def test_detect_conflicts_discards_everything_when_the_reprompt_is_still_not_an_array(response):
    llm = ScriptedLLM([f"[{_VALID_GROUP}]x", response])

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer()])

    assert result.disputes == []
    assert [d.topic for d in result.discards] == [None]


def test_detect_conflicts_never_makes_more_than_two_calls():
    llm = ScriptedLLM(["isso nao e json"] * 3)

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer()])

    assert (len(llm.prompts), result.reprompted) == (2, True)


def test_detect_conflicts_reprompts_when_the_first_response_is_not_an_array():
    llm = ScriptedLLM(['{"topic": "x"}', f"[{_VALID_GROUP}]"])

    result = Critic(llm).detect_conflicts([_sub_answer(), _sub_answer()])

    assert ([d.topic for d in result.disputes], result.discards) == (["vigencia"], [])
