from dataclasses import dataclass
from typing import Protocol

from app.domain.qa import RecordedAssessment


class AssessmentNotFoundError(LookupError):
    pass


class ExplanationUnavailableError(Exception):
    pass


@dataclass(frozen=True, repr=False)
class QaExplanationEvidence:
    pair_count: int
    source_article_ids: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class RankingRow:
    rank: int
    baseline_rank: int | None
    relevance_norm: float | None
    institution_novelty: float | None
    final_score: float | None
    selection_reason: str | None


@dataclass(frozen=True, repr=False)
class RecommendationExplanationEvidence:
    ranking: tuple[RankingRow, ...]


@dataclass(frozen=True, repr=False)
class RagSource:
    position: int
    cite_id: str
    title: str


@dataclass(frozen=True, repr=False)
class RagExplanationEvidence:
    cited_positions: tuple[int, ...]
    unresolved_positions: tuple[str, ...]
    sources: tuple[RagSource, ...]


ExplanationEvidence = (
    QaExplanationEvidence | RecommendationExplanationEvidence | RagExplanationEvidence
)


@dataclass(frozen=True, repr=False)
class DecisionExplanation:
    assessment: RecordedAssessment
    evidence: ExplanationEvidence | None
    applied_parameters: dict[str, object] | None = None


class Explainer(Protocol):
    def execute(self, assessment_id: str) -> DecisionExplanation: ...
