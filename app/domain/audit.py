import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

GENESIS_HASH = "0" * 64


def canonical_json(document: object) -> str:
    """Deterministic JSON: sorted keys, no spaces, UTF-8 text kept as is."""
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def chain_hash(prev_hash: str, body: str) -> str:
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuditEvent:
    """One link of the chain: hash = sha256(prev_hash || canonical body)."""

    seq: int
    body: str
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class AuditCheckpoint:
    """Chain head recorded outside the database, used as trusted reference."""

    seq: int
    hash: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        if self.seq < 1 or len(self.hash) != 64:
            raise ValueError("Checkpoints need a positive sequence and a SHA-256")
        if self.recorded_at.utcoffset() is None:
            raise ValueError("Checkpoint time must be timezone-aware")


@dataclass(frozen=True)
class ChainReport:
    events: int
    head_seq: int
    head_hash: str
    failed_seq: int | None = None
    failure: str | None = None

    @property
    def valid(self) -> bool:
        return self.failure is None


class AuditChainBrokenError(Exception):
    def __init__(self, report: ChainReport) -> None:
        super().__init__(f"Audit chain broken at {report.failed_seq}")
        self.report = report


def _body_seq(body: str) -> object:
    try:
        document = json.loads(body)
    except ValueError:
        return None
    return document.get("seq") if isinstance(document, dict) else None


def _event_failure(event: AuditEvent, expected_seq: int, prev_hash: str) -> str | None:
    if event.seq != expected_seq:
        return "sequence gap or reordering"
    if event.prev_hash != prev_hash:
        return "previous hash does not match"
    if _body_seq(event.body) != event.seq:
        return "event body does not match its sequence"
    if chain_hash(event.prev_hash, event.body) != event.hash:
        return "event hash does not match its content"
    return None


def verify_chain(
    events: Iterable[AuditEvent], checkpoints: Sequence[AuditCheckpoint] = ()
) -> ChainReport:
    """Recompute the chain in order and compare it with external checkpoints.

    Reports the first break. A chain alone cannot reveal a complete rewrite or a
    truncation of its tail; the checkpoints can, up to the last one recorded.
    """
    expected = {checkpoint.seq: checkpoint.hash for checkpoint in checkpoints}
    head_seq, head_hash, count = 0, GENESIS_HASH, 0
    for event in events:
        failure = _event_failure(event, head_seq + 1, head_hash)
        if failure is None and expected.get(event.seq, event.hash) != event.hash:
            failure = "differs from an external checkpoint"
        if failure is not None:
            return ChainReport(count, head_seq, head_hash, event.seq, failure)
        head_seq, head_hash, count = event.seq, event.hash, count + 1
    missing = [seq for seq in expected if seq > head_seq]
    if missing:
        return ChainReport(
            count, head_seq, head_hash, min(missing), "truncated before a checkpoint"
        )
    return ChainReport(count, head_seq, head_hash)


# Fields that identify the stored record each audited event describes.
RECORD_KEYS: dict[str, tuple[str, ...]] = {
    "policy.registered": ("policy_id", "version"),
    "assessment.recorded": ("assessment_id",),
    "review_case.opened": ("case_id",),
    "review.resolved": ("resolution_id",),
    "recommendation.audited": ("assessment_id",),
    "recommender_monitor.observed": ("sequence",),
    "qa.delivery.prepared": ("assessment_id",),
    "qa.sample.created": ("sample_id",),
    "qa.sample.reviewed": ("sample_id", "assessment_id"),
}


@dataclass(frozen=True)
class AuditedRecord:
    """A stored domain record, with the field names and formats of its event."""

    event_type: str
    fields: Mapping[str, object]

    def __post_init__(self) -> None:
        if self.event_type not in RECORD_KEYS:
            raise ValueError("Unknown audited record type")
        if any(name not in self.fields for name in RECORD_KEYS[self.event_type]):
            raise ValueError("Audited record lacks its key fields")

    @property
    def key(self) -> tuple[str, tuple[object, ...]]:
        names = RECORD_KEYS[self.event_type]
        return self.event_type, tuple(self.fields[name] for name in names)


def _indexed(
    events: Iterable[AuditEvent],
    index: dict[tuple[str, tuple[object, ...]], tuple[int, dict]],
) -> Iterator[AuditEvent]:
    for event in events:
        try:
            document = json.loads(event.body)
        except ValueError:
            document = None  # the chain check reports the malformed body
        names = (
            RECORD_KEYS.get(document.get("type"))
            if isinstance(document, dict)
            else None
        )
        data = document.get("data") if names is not None else None
        if isinstance(data, dict):
            key = tuple(data.get(name) for name in names)
            if all(isinstance(part, str | int) for part in key):
                index.setdefault((document["type"], key), (event.seq, data))
        yield event


def _record_failure(
    index: dict[tuple[str, tuple[object, ...]], tuple[int, dict]],
    records: Iterable[AuditedRecord],
) -> tuple[int | None, str] | None:
    for record in records:
        found = index.pop(record.key, None)
        if found is None:
            return None, "record without audit event"
        seq, data = found
        if any(data.get(name) != value for name, value in record.fields.items()):
            return seq, "record differs from its audit event"
    if index:
        return min(seq for seq, _data in index.values()), "audit event without record"
    return None


def verify_audit(
    events: Iterable[AuditEvent],
    checkpoints: Sequence[AuditCheckpoint] = (),
    records: Iterable[AuditedRecord] | None = None,
) -> ChainReport:
    """Verify the chain, then that every stored record matches its event.

    The chain alone does not cover the domain tables: a privileged edit of a
    stored decision leaves every event intact. Each record must equal the data
    its event recorded, and every audited event must still have its record.
    """
    index: dict[tuple[str, tuple[object, ...]], tuple[int, dict]] = {}
    report = verify_chain(_indexed(events, index), checkpoints)
    if not report.valid or records is None:
        return report
    failure = _record_failure(index, records)
    if failure is None:
        return report
    return replace(report, failed_seq=failure[0], failure=failure[1])
