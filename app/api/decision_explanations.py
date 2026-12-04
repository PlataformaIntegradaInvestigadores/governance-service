from dataclasses import asdict
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.api.supervisors import current_supervisor
from app.domain.explanation import Explainer, ExplanationUnavailableError
from app.domain.qa import QaPolicy
from app.domain.rag import RagPolicy
from app.domain.recommender import RecommenderPolicy
from app.infrastructure.storage_errors import STORAGE_ERRORS

router = APIRouter(prefix="/assessments", tags=["Decision explanations"])


def _policy(policy: QaPolicy | RecommenderPolicy | RagPolicy) -> tuple[str, dict]:
    if isinstance(policy, RecommenderPolicy):
        return "recommendation", {
            "mode": policy.mode,
            "baseline": policy.baseline,
            "max_weight": policy.max_weight,
            "max_per_institution": policy.max_per_institution,
            "min_protected_share": policy.min_protected_share,
            "max_relevance_floor": policy.max_relevance_floor,
            "protected_attribute": policy.protected_attribute,
            "require_rejection_justification": policy.require_rejection_justification,
        }
    if isinstance(policy, RagPolicy):
        return "rag", {"allow_complete": policy.allow_complete}
    return "qa", {
        "expected_pairs": policy.expected_pairs,
        "allow_complete": policy.allow_complete,
    }


@router.get("/{assessment_id}/explanation", dependencies=[Depends(current_supervisor)])
def explain_decision(
    assessment_id: UUID, request: Request, response: Response
) -> dict[str, object]:
    explainer: Explainer | None = request.app.state.decision_explainer
    if explainer is None:
        raise ExplanationUnavailableError("Explanation store is unavailable")
    try:
        result = explainer.execute(str(assessment_id))
    except (OSError, ValueError, *STORAGE_ERRORS):
        raise ExplanationUnavailableError("Explanation store is unavailable") from None
    record = result.assessment
    case_type, parameters = _policy(record.policy)
    response.headers["Cache-Control"] = "no-store"
    return {
        "assessment_id": record.assessment_id,
        "review_case_id": record.review_case_id,
        "created_at": record.created_at.isoformat(),
        "case_type": case_type,
        "verdict": record.assessment.verdict.value,
        "reason_codes": list(record.assessment.reason_codes),
        "policy": {
            "policy_id": record.policy.policy_id,
            "version": record.policy.version,
            "parameters": parameters,
        },
        "applied_parameters": result.applied_parameters,
        "evidence": asdict(result.evidence) if result.evidence is not None else None,
    }
