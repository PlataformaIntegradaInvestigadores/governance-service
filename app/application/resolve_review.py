import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.domain.qa import RecordedAssessment
from app.domain.rag import RetainedRagContent
from app.domain.repositories import (
    AssessmentRepository,
    ReviewCaseRepository,
    ReviewResolutionRepository,
)
from app.domain.resolution import (
    CaseType,
    InvalidRecommendationResolutionError,
    InvalidReviewModificationError,
    JustificationRequiredError,
    ReviewCaseAlreadyResolvedError,
    ReviewCaseExpiredError,
    ReviewCaseNotFoundError,
    ReviewCaseSummary,
    ReviewOutcome,
    ReviewResolution,
    justification_required,
)
from app.domain.review import (
    RecommendationSelection,
    RetainedQaContent,
    RetainedQaPair,
    RetainedRecommendation,
    ReviewCase,
)
from app.domain.rubric import RubricLabel, rubric_labels_for
from app.domain.supervision import Supervisor


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class CaseView:
    """What a supervisor sees: the case, why it was suspended and its state."""

    case: ReviewCase
    record: RecordedAssessment
    expires_at: datetime
    resolution: ReviewResolution | None
    expired: bool


@dataclass(frozen=True)
class CaseListing:
    """A listed case: metadata, deadline and state, never retained content."""

    summary: ReviewCaseSummary
    expires_at: datetime
    status: str


@dataclass(frozen=True)
class CasePage:
    items: tuple[CaseListing, ...]
    # Position of the last listed case; None when no further case matches.
    next_after: tuple[datetime, str] | None


@dataclass(frozen=True)
class ResolutionResult:
    resolution: ReviewResolution
    created: bool


def _status(summary: ReviewCaseSummary, expires_at: datetime, now: datetime) -> str:
    if summary.outcome is not None:
        return summary.outcome.value
    return "expired" if now >= expires_at else "pending"


class ReviewCases:
    """Supervisor-facing review workflow: view, resolve and expire cases.

    Callers must pass an authorized supervisor; this class does not authenticate.
    A case gets at most one resolution. Once the window closes, the case is
    denied as expired and can no longer be released.
    """

    def __init__(
        self,
        assessments: AssessmentRepository,
        cases: ReviewCaseRepository,
        resolutions: ReviewResolutionRepository,
        window: timedelta,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if window <= timedelta(0):
            raise ValueError("Review window must be positive")
        self._assessments = assessments
        self._cases = cases
        self._resolutions = resolutions
        self._window = window
        self._clock = clock

    def view(self, case_id: str) -> CaseView:
        case = self._case(case_id)
        record = self._record(case)
        resolution = self._resolutions.get(case_id)
        expires_at = case.created_at + self._window
        expired = (
            resolution.outcome is ReviewOutcome.EXPIRED
            if resolution is not None
            else self._clock() >= expires_at
        )
        return CaseView(case, record, expires_at, resolution, expired)

    def list_cases(
        self,
        status: str = "pending",
        case_type: CaseType | None = None,
        limit: int = 25,
        after: tuple[datetime, str] | None = None,
    ) -> CasePage:
        """Cases in one state, soonest deadline first, after a listed position.

        Status is pending, expired or a supervisor outcome. A pending case whose
        window closed lists as expired, as in view().
        shortcut: filters every stored summary in memory; move the filters into
        the query if the case count grows beyond a few thousand.
        """
        if limit < 1:
            raise ValueError("Limit must be positive")
        now = self._clock()
        matches = []
        for summary in self._cases.summaries():
            if after is not None and (summary.created_at, summary.case_id) <= after:
                continue
            if case_type is not None and summary.case_type is not case_type:
                continue
            expires_at = summary.created_at + self._window
            listing = CaseListing(
                summary, expires_at, _status(summary, expires_at, now)
            )
            if listing.status == status:
                matches.append(listing)
            if len(matches) > limit:
                break
        page = tuple(matches[:limit])
        last = page[-1].summary if len(matches) > limit else None
        return CasePage(page, (last.created_at, last.case_id) if last else None)

    def resolve(
        self,
        case_id: str,
        supervisor: Supervisor,
        outcome: ReviewOutcome,
        justification: str | None = None,
        modified_pairs: tuple[RetainedQaPair, ...] | None = None,
        retained_ranks: tuple[int, ...] | None = None,
        *,
        modified_rag_answer: str | None = None,
        rubric_labels: tuple[RubricLabel, ...] = (),
    ) -> ResolutionResult:
        if outcome is ReviewOutcome.EXPIRED:
            raise ValueError("Expiry is recorded by the service, not a supervisor")
        case = self._case(case_id)
        proposed_outcome = None
        departed_from_plan = None
        if isinstance(case.content, RetainedRecommendation):
            original = case.content
            proposed_outcome = ReviewOutcome(original.permitted_outcome)
            proposed_ranks = (
                original.allowed_ranks
                if proposed_outcome is ReviewOutcome.MODIFY
                else None
            )
            departed_from_plan = (
                outcome is not proposed_outcome or retained_ranks != proposed_ranks
            )
            if not (justification or "").strip():
                raise JustificationRequiredError("This outcome needs a justification")
        content = self._modified_content(
            case, outcome, modified_pairs, retained_ranks, modified_rag_answer
        )
        requested = ReviewResolution(
            str(uuid4()),
            case_id,
            outcome,
            self._clock(),
            case.created_at + self._window,
            supervisor,
            (justification.strip() or None) if justification else None,
            content,
            proposed_outcome,
            departed_from_plan,
            rubric_labels_for(case.content, rubric_labels),
        )
        existing = self._resolutions.get(case_id)
        if existing is not None:
            return self._replay(existing, requested)
        if requested.resolved_at >= requested.expires_at:
            self._expire(case.case_id, case.created_at)
            raise ReviewCaseExpiredError("Review window closed")
        reasons = self._record(case).assessment.reason_codes
        if justification_required(outcome, reasons) and not requested.justification:
            raise JustificationRequiredError("This outcome needs a justification")
        try:
            self._resolutions.save(requested)
        except ReviewCaseAlreadyResolvedError:
            return self._replay(self._resolutions.get(case_id), requested)
        return ResolutionResult(requested, created=True)

    def _modified_content(
        self,
        case: ReviewCase,
        outcome: ReviewOutcome,
        pairs: tuple[RetainedQaPair, ...] | None,
        ranks: tuple[int, ...] | None,
        rag_answer: str | None,
    ) -> RetainedQaContent | RecommendationSelection | RetainedRagContent | None:
        if isinstance(case.content, RetainedRecommendation):
            if (
                pairs is not None
                or rag_answer is not None
                or ((outcome is ReviewOutcome.MODIFY) != (ranks is not None))
            ):
                raise InvalidRecommendationResolutionError
            if ranks is None:
                return None
            profiles = json.loads(case.content.response_json)["recommendations"]
            selected = set(ranks)
            ordered = tuple(p["rank"] for p in profiles if p["rank"] in selected)
            if not ranks or ranks != ordered:
                raise InvalidRecommendationResolutionError
            return RecommendationSelection(ranks)
        if ranks is not None:
            raise InvalidRecommendationResolutionError
        if pairs is None and rag_answer is None:
            return None
        if isinstance(case.content, RetainedRagContent):
            if pairs is None:
                return case.content.correct(rag_answer)
        elif rag_answer is None:
            return RetainedQaContent(pairs, case.content.source_article_ids)
        raise InvalidReviewModificationError("Modification must match the case kind")

    def expire_overdue(self) -> int:
        """Record an expiry for every pending case whose window has closed.

        Works on metadata only: retention may already have removed the content.
        """
        expired = 0
        cutoff = self._clock() - self._window
        for case_id, created_at in self._resolutions.pending_cases(cutoff):
            if self._expire(case_id, created_at):
                expired += 1
        return expired

    def _expire(self, case_id: str, created_at: datetime) -> bool:
        resolution = ReviewResolution(
            str(uuid4()),
            case_id,
            ReviewOutcome.EXPIRED,
            self._clock(),
            created_at + self._window,
            None,
        )
        try:
            self._resolutions.save(resolution)
        except ReviewCaseAlreadyResolvedError:
            return False
        return True

    def _replay(
        self, existing: ReviewResolution | None, requested: ReviewResolution
    ) -> ResolutionResult:
        if existing is None:
            raise ReviewCaseAlreadyResolvedError("Resolution changed concurrently")
        if existing.outcome is ReviewOutcome.EXPIRED:
            raise ReviewCaseExpiredError("Review window closed")
        if not existing.matches(requested):
            if requested.departed_from_plan:
                raise InvalidRecommendationResolutionError
            raise ReviewCaseAlreadyResolvedError("Case already resolved")
        return ResolutionResult(existing, created=False)

    def _case(self, case_id: str) -> ReviewCase:
        case = self._cases.get(case_id)
        if case is None:
            raise ReviewCaseNotFoundError("Unknown review case")
        return case

    def _record(self, case: ReviewCase) -> RecordedAssessment:
        record = self._assessments.get(case.assessment_id)
        if record is None:
            raise ReviewCaseNotFoundError("Review case has no assessment")
        return record
