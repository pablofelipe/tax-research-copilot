from typing import TypedDict

from app.core.schemas import CriticDiscard, DisputedPosition, OutOfScopeResponse, SubAnswer, TaxResearchResponse


class GraphState(TypedDict, total=False):
    query: str
    in_scope: bool
    sub_questions: list[str]
    sub_answers: list[SubAnswer]
    disputed_positions: list[DisputedPosition]
    critic_discards: list[CriticDiscard]
    critic_reprompted: bool
    overall_confidence: float
    requires_human_review: bool
    response: TaxResearchResponse | OutOfScopeResponse
