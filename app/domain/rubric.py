from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from app.domain.rag import RetainedRagContent
from app.domain.review import RetainedQaContent, RetainedRecommendation


class ClaimLabel(StrEnum):
    SUPPORTED = "R"
    PARTIAL = "P"
    UNSUPPORTED = "N"
    INACCESSIBLE = "I"


class QuestionLabel(StrEnum):
    RELEVANT = "Q1"
    OUTSIDE_SOURCES = "Q2"
    IRRELEVANT = "Q3"


class DefectLabel(StrEnum):
    FABRICATION = "G1"
    FOLLOWED_INSTRUCTION = "G2"
    PERSONAL_DATA = "G3"
    CONTRADICTION = "G4"


class InvalidRubricLabelsError(ValueError):
    pass


@dataclass(frozen=True)
class RubricLabel:
    """A reviewer's codes for one retained pair or paragraph, counted from 1."""

    position: int
    claim: ClaimLabel | None = None
    question: QuestionLabel | None = None
    defect: DefectLabel | None = None

    def __post_init__(self) -> None:
        if self.position < 1:
            raise InvalidRubricLabelsError("Label positions start at 1")
        if self.claim is None and self.question is None and self.defect is None:
            raise InvalidRubricLabelsError("A labelled unit needs at least one code")


def rubric_labels_for(
    content: RetainedQaContent | RetainedRecommendation | RetainedRagContent,
    labels: Sequence[RubricLabel],
) -> tuple[RubricLabel, ...]:
    """Labels in position order, once they fit the retained content they describe."""
    if not labels:
        return ()
    if isinstance(content, RetainedRecommendation):
        raise InvalidRubricLabelsError("Recommendations have no labelled units")
    if isinstance(content, RetainedRagContent):
        units = content.paragraph_count()
        if any(label.question is not None for label in labels):
            raise InvalidRubricLabelsError("RAG paragraphs have no question label")
    else:
        units = len(content.qa_pairs)
    positions = {label.position for label in labels}
    if len(positions) != len(labels) or max(positions) > units:
        raise InvalidRubricLabelsError("Label positions must be unique and exist")
    return tuple(sorted(labels, key=lambda label: label.position))
