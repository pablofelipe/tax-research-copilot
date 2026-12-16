from collections.abc import Sequence
from typing import NamedTuple

from app.core.schemas import CONFIDENCE_THRESHOLD, CriticDiscard, DisputedPosition, SubAnswer


class EvaluationResult(NamedTuple):
    overall_confidence: float
    requires_human_review: bool


class EvaluatorError(Exception):
    """Raised when confidence cannot be aggregated."""


class Evaluator:
    def __init__(self, threshold: float = CONFIDENCE_THRESHOLD):
        self._threshold = threshold

    def evaluate(
        self,
        sub_answers: list[SubAnswer],
        disputed_positions: list[DisputedPosition],
        critic_discards: Sequence[CriticDiscard] = (),
    ) -> EvaluationResult:
        if not sub_answers:
            raise EvaluatorError("cannot aggregate confidence over an empty sub_answers list")

        overall_confidence = min(sa.confidence for sa in sub_answers)
        # A discard means the conflict check is incomplete, so the report
        # is never delivered automatically (ADR-0009).
        requires_human_review = (
            overall_confidence < self._threshold
            or bool(disputed_positions)
            or bool(critic_discards)
        )

        return EvaluationResult(
            overall_confidence=overall_confidence,
            requires_human_review=requires_human_review,
        )
