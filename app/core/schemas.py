from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

CONFIDENCE_THRESHOLD = 0.7


class SourceCitation(BaseModel):
    source_type: Literal["primary", "secondary"]
    document_id: str
    title: str
    published_at: date
    content_hash: str
    excerpt: str
    url: str | None = None


class OutOfScopeResponse(BaseModel):
    """Returned when the intent guardrail rejects a query before any
    retrieval or LLM call is made — deliberately has no citations field,
    since fabricating one to satisfy TaxResearchResponse's schema would
    defeat the guardrail's purpose.
    """

    query: str
    message: str
    generated_at: datetime


class AuditedCitation(BaseModel):
    """A citation as recorded in the audit trail — id/title/hash only,
    not the full excerpt text, to keep audit rows small.
    """

    document_id: str
    title: str
    content_hash: str


class CriticDiscard(BaseModel):
    """A conflict group the Critic could not use. topic is None when the
    group itself had no readable topic, or when the whole response was
    unusable."""

    topic: str | None
    reason: str


class AuditRecord(BaseModel):
    """One row of the audit trail: a reconstructible summary of a
    completed graph run, including an out-of-scope rejection.
    """

    thread_id: str
    query: str
    in_scope: bool
    sub_questions: list[str] = []
    citations: list[AuditedCitation] = []
    disputed_topics: list[str] = []
    overall_confidence: float | None = None
    requires_human_review: bool | None = None
    human_decision: str | None = None
    critic_reprompted: bool = False
    critic_discards: list[CriticDiscard] = []
    recorded_at: datetime


class ChunkToIndex(BaseModel):
    """A single embedded chunk of a source document, ready to persist."""

    document_id: str
    source_type: Literal["primary", "secondary"]
    title: str
    published_at: date
    content_hash: str
    url: str | None = None
    chunk_index: int
    chunk_text: str
    embedding: list[float]


class ChunkSearchResult(BaseModel):
    """A chunk returned by a similarity search, without its embedding
    vector — callers only need the text and its source metadata to build
    a SourceCitation.
    """

    document_id: str
    source_type: Literal["primary", "secondary"]
    title: str
    published_at: date
    content_hash: str
    url: str | None = None
    chunk_text: str


class SubAnswer(BaseModel):
    sub_question: str
    answer: str
    citations: list[SourceCitation]
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("citations")
    @classmethod
    def citations_must_not_be_empty(
        cls, value: list[SourceCitation]
    ) -> list[SourceCitation]:
        if not value:
            raise ValueError("a SubAnswer requires at least one citation")
        return value


class DisputedPosition(BaseModel):
    topic: str
    positions: list[SubAnswer]
    resolution_note: str | None = None

    @field_validator("positions")
    @classmethod
    def positions_must_conflict(cls, value: list[SubAnswer]) -> list[SubAnswer]:
        if len(value) < 2:
            raise ValueError(
                "a DisputedPosition requires at least two conflicting positions"
            )
        return value


class TaxResearchResponse(BaseModel):
    query: str
    sub_answers: list[SubAnswer]
    disputed_positions: list[DisputedPosition]
    overall_confidence: float = Field(ge=0.0, le=1.0)
    requires_human_review: bool
    human_review_notes: str | None = None
    generated_at: datetime

    @field_validator("sub_answers")
    @classmethod
    def sub_answers_must_not_be_empty(cls, value: list[SubAnswer]) -> list[SubAnswer]:
        if not value:
            raise ValueError("a TaxResearchResponse requires at least one sub-answer")
        return value

    @model_validator(mode="after")
    def low_confidence_forces_human_review(self) -> "TaxResearchResponse":
        if self.overall_confidence < CONFIDENCE_THRESHOLD and not self.requires_human_review:
            raise ValueError(
                f"overall_confidence below {CONFIDENCE_THRESHOLD} requires "
                "requires_human_review=True"
            )
        return self
