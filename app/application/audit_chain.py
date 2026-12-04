from collections.abc import Callable
from datetime import datetime

from app.domain.audit import (
    AuditChainBrokenError,
    AuditCheckpoint,
    ChainReport,
    verify_audit,
)
from app.domain.repositories import (
    AuditCheckpointRepository,
    AuditedRecordRepository,
    AuditEventRepository,
)


class VerifyAuditChain:
    def __init__(
        self,
        events: AuditEventRepository,
        checkpoints: AuditCheckpointRepository,
        records: AuditedRecordRepository | None = None,
    ) -> None:
        self._events = events
        self._checkpoints = checkpoints
        self._records = records

    def execute(self) -> ChainReport:
        records = self._records.records() if self._records is not None else None
        return verify_audit(self._events.events(), self._checkpoints.load(), records)


class RecordAuditCheckpoint:
    """Store the current head outside the database, only for a valid chain."""

    def __init__(
        self,
        events: AuditEventRepository,
        checkpoints: AuditCheckpointRepository,
        clock: Callable[[], datetime],
        records: AuditedRecordRepository | None = None,
    ) -> None:
        self._events = events
        self._checkpoints = checkpoints
        self._clock = clock
        self._records = records

    def execute(self) -> AuditCheckpoint | None:
        stored = self._checkpoints.load()
        records = self._records.records() if self._records is not None else None
        report = verify_audit(self._events.events(), stored, records)
        if not report.valid:
            raise AuditChainBrokenError(report)
        if report.head_seq == 0 or (stored and stored[-1].seq == report.head_seq):
            return None
        checkpoint = AuditCheckpoint(report.head_seq, report.head_hash, self._clock())
        self._checkpoints.append(checkpoint)
        return checkpoint
