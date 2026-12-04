import json

from app.domain.explanation import (
    AssessmentNotFoundError,
    DecisionExplanation,
    ExplanationEvidence,
    ExplanationUnavailableError,
    QaExplanationEvidence,
    RagExplanationEvidence,
    RagSource,
    RankingRow,
    RecommendationExplanationEvidence,
)
from app.domain.qa import QaPolicy, RecordedAssessment
from app.domain.rag import RagPolicy, RetainedRagContent
from app.domain.recommender import RecommenderPolicy
from app.domain.repositories import (
    AppliedParametersRepository,
    AssessmentRepository,
    ReviewCaseRepository,
)
from app.domain.resolution import ProtectedContentUnavailableError
from app.domain.review import RetainedQaContent, RetainedRecommendation, ReviewCase

APPLIED_RERANK_FIELDS = (
    "fairness_mode",
    "lambda_",
    "max_per_institution",
    "min_protected_share",
    "relevance_floor",
)
_RANKING_FIELDS = (
    "baseline_rank",
    "relevance_norm",
    "institution_novelty",
    "final_score",
    "selection_reason",
)


def _scalar(value: object) -> object:
    if value is None or isinstance(value, str | int | float):
        return value
    raise ExplanationUnavailableError("Recorded value is not a scalar")


def _ranking(content: RetainedRecommendation) -> RecommendationExplanationEvidence:
    try:
        profiles = json.loads(content.response_json)["recommendations"]
        rows = tuple(
            RankingRow(
                _rank(profile["rank"]),
                *(_scalar(profile.get(name)) for name in _RANKING_FIELDS),
            )
            for profile in profiles
        )
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ExplanationUnavailableError("Retained ranking is malformed") from error
    return RecommendationExplanationEvidence(rows)


def _rank(value: object) -> int:
    if type(value) is not int:
        raise ExplanationUnavailableError("Retained rank is not an integer")
    return value


def _rag(content: RetainedRagContent) -> RagExplanationEvidence:
    cited, unresolved = content.citations()
    sources = tuple(
        RagSource(position, block.cite_id, block.title)
        for position, block in enumerate(content.blocks, start=1)
    )
    return RagExplanationEvidence(cited, unresolved, sources)


def _evidence(record: RecordedAssessment, case: ReviewCase) -> ExplanationEvidence:
    content = case.content
    policy = record.policy
    if isinstance(policy, QaPolicy) and isinstance(content, RetainedQaContent):
        return QaExplanationEvidence(len(content.qa_pairs), content.source_article_ids)
    if isinstance(policy, RecommenderPolicy) and isinstance(
        content, RetainedRecommendation
    ):
        return _ranking(content)
    if isinstance(policy, RagPolicy) and isinstance(content, RetainedRagContent):
        return _rag(content)
    raise ExplanationUnavailableError("Case content does not match the policy")


class ExplainDecision:
    def __init__(
        self,
        assessments: AssessmentRepository,
        cases: ReviewCaseRepository,
        applied: AppliedParametersRepository,
    ) -> None:
        self._assessments = assessments
        self._cases = cases
        self._applied = applied

    def execute(self, assessment_id: str) -> DecisionExplanation:
        record = self._assessments.get(assessment_id)
        if record is None:
            raise AssessmentNotFoundError("Unknown assessment")
        if record.assessment_id != assessment_id:
            raise ExplanationUnavailableError("Assessment identity mismatch")
        applied = self._applied_parameters(record)
        if record.review_case_id is None:
            return DecisionExplanation(record, None, applied)
        try:
            case = self._cases.get(record.review_case_id)
        except ProtectedContentUnavailableError:
            case = None  # PostgreSQL purges the content but keeps the case row.
        if case is None:
            # Retention can remove the protected evidence while keeping the decision.
            return DecisionExplanation(record, None, applied)
        if case.assessment_id != assessment_id or case.case_id != record.review_case_id:
            raise ExplanationUnavailableError("Review case identity mismatch")
        return DecisionExplanation(record, _evidence(record, case), applied)

    def _applied_parameters(self, record: RecordedAssessment) -> dict | None:
        if not isinstance(record.policy, RecommenderPolicy):
            return None
        recorded = self._applied.applied_parameters(record.assessment_id)
        if recorded is None:
            return None
        return {name: _scalar(recorded.get(name)) for name in APPLIED_RERANK_FIELDS}
