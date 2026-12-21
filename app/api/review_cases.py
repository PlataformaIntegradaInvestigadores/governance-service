import base64
import binascii
import json
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.api.errors import InvalidCursorError, SupervisionNotConfiguredError
from app.api.supervisors import current_supervisor
from app.application.resolve_review import CaseListing, ReviewCases
from app.domain.rag import RetainedRagContent
from app.domain.resolution import (
    MAX_JUSTIFICATION_LENGTH,
    CaseType,
    ReviewOutcome,
    ReviewResolution,
)
from app.domain.review import (
    RetainedQaContent,
    RetainedQaPair,
    RetainedRecommendation,
)
from app.domain.rubric import ClaimLabel, DefectLabel, QuestionLabel, RubricLabel
from app.domain.supervision import Supervisor

router = APIRouter(prefix="/review-cases", tags=["Review cases"])

_Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)
]
_NO_STORE = {"Cache-Control": "no-store"}


class _Pair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: _Text
    answer: _Text


class _RubricLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: Annotated[int, Field(strict=True, gt=0)]
    claim: ClaimLabel | None = None
    question: QuestionLabel | None = None
    defect: DefectLabel | None = None


class ResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["approve", "modify", "reject"]
    justification: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                max_length=MAX_JUSTIFICATION_LENGTH,
            ),
        ]
        | None
    ) = None
    qa_pairs: list[_Pair] | None = Field(default=None, min_length=1, max_length=50)
    retained_ranks: list[Annotated[int, Field(strict=True, gt=0)]] | None = Field(
        default=None, min_length=1, max_length=1000
    )

    answer_text: _Text | None = None
    rubric_labels: list[_RubricLabel] | None = Field(
        default=None, min_length=1, max_length=1000
    )

    @field_validator("answer_text")
    @classmethod
    def validate_answer_encoding(cls, value: str | None) -> str | None:
        if value is not None:
            value.encode("utf-8")
        return value

    @model_validator(mode="after")
    def content_only_for_modify(self) -> "ResolutionRequest":
        supplied = sum(
            value is not None
            for value in (self.qa_pairs, self.retained_ranks, self.answer_text)
        )
        if supplied != (self.outcome == "modify"):
            raise ValueError("Modify requires exactly one correction")
        return self


def _reviews(request: Request) -> ReviewCases:
    reviews = request.app.state.review_cases
    if reviews is None:
        raise SupervisionNotConfiguredError
    return reviews


_Supervisor = Annotated[Supervisor, Depends(current_supervisor)]
_Reviews = Annotated[ReviewCases, Depends(_reviews)]


def _resolution(resolution: ReviewResolution) -> dict:
    supervisor = resolution.supervisor
    return {
        "resolution_id": resolution.resolution_id,
        "outcome": resolution.outcome.value,
        "resolved_at": resolution.resolved_at.isoformat(),
        "supervisor": (
            {
                "identity_id": supervisor.identity_id,
                "display_name": supervisor.display_name,
            }
            if supervisor is not None
            else None
        ),
        "justification": resolution.justification,
        **(
            {
                "proposed_outcome": resolution.proposed_outcome.value,
                "departed_from_plan": resolution.departed_from_plan,
            }
            if resolution.proposed_outcome is not None
            else {}
        ),
        **(
            {"rubric_labels": [asdict(label) for label in resolution.rubric_labels]}
            if resolution.rubric_labels
            else {}
        ),
    }


def _review_content(
    case_content: RetainedQaContent | RetainedRecommendation | RetainedRagContent,
) -> dict:
    if isinstance(case_content, RetainedRecommendation):
        return {
            "recommendation": json.loads(case_content.response_json),
            "review_plan": {
                "outcome": case_content.permitted_outcome,
                "retained_ranks": list(case_content.allowed_ranks),
            },
        }
    if isinstance(case_content, RetainedRagContent):
        cited, unresolved = case_content.citations()
        return {
            "rag": {
                "query": case_content.query,
                "answer_text": case_content.answer_text,
                "blocks": [asdict(block) for block in case_content.blocks],
                "cited_positions": list(cited),
                "unresolved_positions": list(unresolved),
            }
        }
    return {
        "qa_pairs": [asdict(pair) for pair in case_content.qa_pairs],
        "source_article_ids": list(case_content.source_article_ids),
        "query": case_content.query,
        "submitted_documents": [
            asdict(document) for document in case_content.submitted_documents
        ],
    }


def _encode_cursor(after: tuple[datetime, str]) -> str:
    position = json.dumps([after[0].isoformat(), after[1]], separators=(",", ":"))
    return base64.urlsafe_b64encode(position.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        created_at, case_id = json.loads(raw)
        position = (datetime.fromisoformat(created_at), case_id)
    except (binascii.Error, UnicodeDecodeError, TypeError, ValueError) as error:
        raise InvalidCursorError from error
    if position[0].utcoffset() is None or not isinstance(case_id, str):
        raise InvalidCursorError
    return position


def _listing(listing: CaseListing) -> dict:
    summary = listing.summary
    return {
        "case_id": summary.case_id,
        "case_type": summary.case_type.value,
        "created_at": summary.created_at.isoformat(),
        "expires_at": listing.expires_at.isoformat(),
        "status": listing.status,
        "policy": {"policy_id": summary.policy_id, "version": summary.policy_version},
        "reason_codes": list(summary.reason_codes),
    }


@router.get("/", dependencies=[Depends(current_supervisor)])
def list_cases(
    reviews: _Reviews,
    response: Response,
    status: Literal["pending", "expired", "approve", "modify", "reject"] = "pending",
    case_type: Literal["qa", "recommendation", "rag"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
) -> dict:
    """Case metadata for the review inbox; no retained content or justification."""
    page = reviews.list_cases(
        status,
        CaseType(case_type) if case_type is not None else None,
        limit,
        _decode_cursor(cursor) if cursor is not None else None,
    )
    response.headers.update(_NO_STORE)
    return {
        "items": [_listing(item) for item in page.items],
        "next_cursor": (
            _encode_cursor(page.next_after) if page.next_after is not None else None
        ),
    }


@router.get("/{case_id}", dependencies=[Depends(current_supervisor)])
def view_case(case_id: str, reviews: _Reviews, response: Response) -> dict:
    view = reviews.view(case_id)
    response.headers.update(_NO_STORE)
    if view.resolution is not None:
        status = view.resolution.outcome.value
    else:
        status = "expired" if view.expired else "pending"
    return {
        "case_id": view.case.case_id,
        "assessment_id": view.case.assessment_id,
        "created_at": view.case.created_at.isoformat(),
        "expires_at": view.expires_at.isoformat(),
        "status": status,
        "policy": {
            "policy_id": view.record.policy.policy_id,
            "version": view.record.policy.version,
        },
        "reason_codes": list(view.record.assessment.reason_codes),
        **_review_content(view.case.content),
        "resolution": (
            _resolution(view.resolution) if view.resolution is not None else None
        ),
    }


@router.post("/{case_id}/resolution")
def resolve_case(
    case_id: str,
    body: ResolutionRequest,
    admin: _Supervisor,
    reviews: _Reviews,
    response: Response,
) -> dict:
    pairs = (
        tuple(RetainedQaPair(pair.question, pair.answer) for pair in body.qa_pairs)
        if body.qa_pairs is not None
        else None
    )
    result = reviews.resolve(
        case_id,
        admin,
        ReviewOutcome(body.outcome),
        body.justification,
        pairs,
        tuple(body.retained_ranks) if body.retained_ranks is not None else None,
        modified_rag_answer=body.answer_text,
        rubric_labels=tuple(
            RubricLabel(label.position, label.claim, label.question, label.defect)
            for label in body.rubric_labels or ()
        ),
    )
    response.status_code = 201 if result.created else 200
    response.headers.update(_NO_STORE)
    return {"case_id": case_id, **_resolution(result.resolution)}
