from collections.abc import Iterator
from datetime import datetime
from typing import Protocol

from app.domain.audit import AuditCheckpoint, AuditedRecord, AuditEvent
from app.domain.qa import QaPolicy, RecordedAssessment
from app.domain.qa_sampling import QaSample
from app.domain.rag import RagPolicy
from app.domain.resolution import ReviewCaseSummary, ReviewResolution
from app.domain.review import ReviewCase


class PolicyRepository(Protocol):
    def load(self) -> QaPolicy: ...


class RagPolicyRepository(Protocol):
    def load(self) -> RagPolicy: ...


class QaSampleRepository(Protocol):
    def eligible_ids(self, start: datetime, end: datetime) -> tuple[str, ...]: ...
    def save(self, sample: QaSample) -> None: ...


class AssessmentRepository(Protocol):
    """General decision queries; never returns retained content."""

    def save(
        self, record: RecordedAssessment, review_case: ReviewCase | None
    ) -> None: ...

    def get(self, assessment_id: str) -> RecordedAssessment | None: ...


class AppliedParametersRepository(Protocol):
    """Recorded rerank parameters of a recommendation, without identities."""

    def applied_parameters(self, assessment_id: str) -> dict[str, object] | None: ...


class ReviewCaseRepository(Protocol):
    """Protected reads of retained content for reviewers."""

    def get(self, case_id: str) -> ReviewCase | None: ...

    def summaries(self) -> tuple[ReviewCaseSummary, ...]:
        """Every case without its content, oldest first, ties by case ID."""
        ...


class AdminTokenValidator(Protocol):
    def validate(self, token: str) -> None:
        """Confirm the admin token or raise a rejection or availability error."""
        ...


class ReviewResolutionRepository(Protocol):
    """Final outcomes of review cases; one per case, append-only."""

    def save(self, resolution: ReviewResolution) -> None:
        """Store it or raise ReviewCaseAlreadyResolvedError if the case has one."""
        ...

    def get(self, case_id: str) -> ReviewResolution | None: ...

    def pending_cases(self, opened_until: datetime) -> tuple[tuple[str, datetime], ...]:
        """ID and opening time of unresolved cases opened up to the given time."""
        ...


class AuditEventRepository(Protocol):
    """Read side of the hash-chained audit log, in sequence order."""

    def events(self) -> Iterator[AuditEvent]: ...


class AuditedRecordRepository(Protocol):
    """Stored domain records shaped like the data of the events that created them."""

    def records(self) -> Iterator[AuditedRecord]: ...


class AuditCheckpointRepository(Protocol):
    """Chain heads kept outside the audit database."""

    def load(self) -> tuple[AuditCheckpoint, ...]: ...
    def append(self, checkpoint: AuditCheckpoint) -> None: ...
