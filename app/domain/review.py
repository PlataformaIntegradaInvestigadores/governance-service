from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.domain.qa import RecordedAssessment, Verdict
from app.domain.rag import RetainedRagContent


class ReviewCaseIntegrityError(ValueError):
    pass


@dataclass(frozen=True)
class RetainedQaPair:
    question: str = field(repr=False)
    answer: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.question.strip() or not self.answer.strip():
            raise ValueError("Retained question and answer must not be blank")


@dataclass(frozen=True, repr=False)
class SubmittedDocument:
    """Source text as the requester sent it; nothing checks it against the corpus."""

    article_id: str
    title: str
    text: str


@dataclass(frozen=True, repr=False)
class RetainedQaContent:
    """Generated output withheld from users until a reviewer decides on it.

    The query and the submitted documents are review context. They are never
    delivered and are absent from cases opened before ADR 0014.
    """

    qa_pairs: tuple[RetainedQaPair, ...]
    source_article_ids: tuple[str, ...]
    query: str | None = None
    submitted_documents: tuple[SubmittedDocument, ...] = ()

    def __post_init__(self) -> None:
        if not self.qa_pairs:
            raise ValueError("Retained content needs at least one pair")
        if any(not article_id.strip() for article_id in self.source_article_ids):
            raise ValueError("Source article identifiers must not be blank")

    def __repr__(self) -> str:
        return (
            f"RetainedQaContent(pairs={len(self.qa_pairs)}, "
            f"sources={len(self.source_article_ids)})"
        )


@dataclass(frozen=True)
class ReviewCase:
    case_id: str
    assessment_id: str
    created_at: datetime
    content: RetainedQaContent | RetainedRecommendation | RetainedRagContent


@dataclass(frozen=True, repr=False)
class RetainedRecommendation:
    response_json: str
    allowed_ranks: tuple[int, ...]
    permitted_outcome: str
    require_rejection_justification: bool


@dataclass(frozen=True)
class RecommendationSelection:
    ranks: tuple[int, ...]


def require_review_case_link(
    record: RecordedAssessment, case: ReviewCase | None
) -> None:
    """A suspended assessment has exactly one linked case; a denial has none."""
    if (record.assessment.verdict is Verdict.SUSPEND) != (case is not None):
        raise ValueError("Only suspended assessments have exactly one review case")
    if case is not None and (
        case.assessment_id != record.assessment_id
        or case.case_id != record.review_case_id
    ):
        raise ValueError("Review case is not linked to this assessment")
