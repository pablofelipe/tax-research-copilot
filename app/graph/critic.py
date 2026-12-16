import json
from typing import NamedTuple

from pydantic import ValidationError

from app.core.ports import LLMPort
from app.core.schemas import CriticDiscard, DisputedPosition, SubAnswer

_VERIFY_SYSTEM_INSTRUCTION = (
    "Voce verifica se os trechos citados realmente sustentam a afirmacao "
    "feita a partir deles. Responda com um objeto JSON "
    '{"supported": boolean, "reason": string}, sem texto adicional, sem '
    "markdown."
)

_CONFLICT_SYSTEM_INSTRUCTION = (
    "Voce recebe uma lista de sub-respostas sobre a reforma tributaria do "
    "consumo brasileira, cada uma identificada por indice. Identifique "
    "grupos de sub-respostas que discordam sobre o mesmo topico (ex.: texto "
    "de lei vs. parecer de escritorio). Responda com um array JSON de "
    'objetos {"topic": string, "indices": [int, ...], "resolution_note": '
    "string ou null}, sem texto adicional, sem markdown. Cada grupo deve "
    "citar pelo menos dois indices distintos de sub-respostas que discordam "
    "entre si; um topico com uma unica posicao nao e conflito e nao deve "
    "aparecer. Se nao houver conflito, responda []."
)


class VerificationResult(NamedTuple):
    supported: bool
    reason: str


class CriticError(Exception):
    """Raised when the LLM response cannot be parsed into a verdict."""


def validate_conflict_groups(
    parsed: list, sub_answers: list[SubAnswer]
) -> tuple[list[DisputedPosition], list[CriticDiscard]]:
    """Validates each conflict group on its own, so one bad group never
    takes the valid ones next to it down with it."""
    disputes: list[DisputedPosition] = []
    rejections: list[CriticDiscard] = []
    for group in parsed:
        topic = group.get("topic") if isinstance(group, dict) else None
        if not isinstance(topic, str):
            topic = None
        reason = _conflict_group_error(group, len(sub_answers))
        if reason is None:
            try:
                disputes.append(
                    DisputedPosition(
                        topic=group["topic"],
                        positions=[sub_answers[i] for i in group["indices"]],
                        resolution_note=group.get("resolution_note"),
                    )
                )
                continue
            except ValidationError as exc:
                reason = f"group does not form a valid disputed position: {exc.errors()[0]['msg']}"
        rejections.append(CriticDiscard(topic=topic, reason=reason))
    return disputes, rejections


def _conflict_group_error(group: object, sub_answer_count: int) -> str | None:
    if not isinstance(group, dict) or "topic" not in group or "indices" not in group:
        return f"group is not an object with topic and indices: {group!r}"
    indices = group["indices"]
    if not isinstance(indices, list):
        return f"indices is not a list: {indices!r}"
    # bool is a subclass of int, but true/false is never a meaningful index.
    if any(isinstance(i, bool) or not isinstance(i, int) for i in indices):
        return f"indices must be integers, got {indices!r}"
    if any(i < 0 or i >= sub_answer_count for i in indices):
        return f"indices out of range 0..{sub_answer_count - 1}: {indices!r}"
    if len(set(indices)) < 2:
        return f"group needs at least two distinct indices, got {indices!r}"
    return None


class Critic:
    """Verification and conflict detection are two separate LLM calls: the
    former is meaningful for one sub-answer in isolation, the latter is
    inherently cross-sub-answer and only makes sense once the full set is
    known, so forcing them into one call/schema would couple two unrelated
    questions for no benefit.
    """

    def __init__(self, llm: LLMPort):
        self._llm = llm

    def verify(self, sub_answer: SubAnswer) -> VerificationResult:
        prompt = self._build_verify_prompt(sub_answer)
        response = self._llm.generate(_VERIFY_SYSTEM_INSTRUCTION, prompt)

        try:
            parsed = json.loads(response)
        except json.JSONDecodeError as exc:
            raise CriticError(f"critic LLM response is not valid JSON: {response!r}") from exc

        if not isinstance(parsed, dict) or "supported" not in parsed or "reason" not in parsed:
            raise CriticError(
                f"critic LLM response missing supported/reason: {response!r}"
            )

        return VerificationResult(supported=parsed["supported"], reason=parsed["reason"])

    def detect_conflicts(self, sub_answers: list[SubAnswer]) -> list[DisputedPosition]:
        prompt = self._build_conflict_prompt(sub_answers)
        response = self._llm.generate(_CONFLICT_SYSTEM_INSTRUCTION, prompt)

        try:
            parsed = json.loads(response)
        except json.JSONDecodeError as exc:
            raise CriticError(f"critic LLM response is not valid JSON: {response!r}") from exc

        if not isinstance(parsed, list):
            raise CriticError(f"critic LLM response is not a JSON array: {response!r}")

        disputes, rejections = validate_conflict_groups(parsed, sub_answers)
        if rejections:
            raise CriticError(f"critic LLM conflict groups are invalid: {rejections!r}")

        return disputes

    @staticmethod
    def _build_verify_prompt(sub_answer: SubAnswer) -> str:
        excerpts = "\n".join(
            f"- [{c.document_id}] {c.excerpt}" for c in sub_answer.citations
        )
        return (
            f"Afirmacao: {sub_answer.answer}\n\nTrechos citados:\n{excerpts}"
        )

    @staticmethod
    def _build_conflict_prompt(sub_answers: list[SubAnswer]) -> str:
        entries = "\n".join(
            f"{i}. [{sa.sub_question}] {sa.answer}" for i, sa in enumerate(sub_answers)
        )
        return f"Sub-respostas:\n{entries}"
