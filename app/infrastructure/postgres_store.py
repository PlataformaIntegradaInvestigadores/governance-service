import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
from psycopg import errors

from app.core.tracing import current_trace_id
from app.domain.audit import (
    GENESIS_HASH,
    AuditedRecord,
    AuditEvent,
    canonical_json,
    chain_hash,
)
from app.domain.fairness_monitor import MonitorPolicy, SelectionCounts
from app.domain.qa import (
    Assessment,
    PolicyVersionConflictError,
    RecordedAssessment,
    Verdict,
)
from app.domain.qa_sampling import QaSample, QaSampleNotFoundError, QaSamplingPolicy
from app.domain.resolution import (
    ProtectedContentUnavailableError,
    ReviewCaseAlreadyResolvedError,
    ReviewCaseSummary,
    ReviewOutcome,
    ReviewResolution,
)
from app.domain.review import (
    ReviewCase,
    ReviewCaseIntegrityError,
    require_review_case_link,
)
from app.domain.supervision import Supervisor
from app.infrastructure.content_cipher import (
    ContentCipher,
    ContentKeyUnavailableError,
    SealedContent,
)
from app.infrastructure.postgres_migrations import require_current_schema
from app.infrastructure.sqlite_assessment_repository import (
    SUMMARY_QUERY,
    _content_json,
    _labels_json,
    _policy_fields,
    _read_content,
    _read_labels,
    _read_policy,
    _sha256,
    read_summaries,
)
from app.infrastructure.sqlite_fairness_monitor import (
    PRIOR_OBSERVATION,
    next_observation,
)

_AUDIT_LOCK = 7_301_202_602
APPEND_ONLY_TABLES = (
    "policies",
    "assessments",
    "review_cases",
    "review_resolutions",
    "qa_deliveries",
    "qa_delivery_content",
    "qa_samples",
    "qa_sample_reviews",
    "audit_events",
    "recommender_audit",
    "recommender_monitor_observations",
)
# Retention may delete expired rows here; nothing may update or truncate them.
PURGEABLE_TABLE = "protected_content"


class InsecureDatabaseRoleError(Exception):
    """The runtime role could rewrite or erase audit records."""


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


class _AuditTrail:
    """Appends chained events inside the caller's transaction."""

    def __init__(self, connection: psycopg.Connection) -> None:
        self.connection = connection
        self._head: tuple[int, str] | None = None

    def append(self, event_type: str, data: dict[str, object]) -> None:
        if self._head is None:
            row = self.connection.execute(
                "SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            self._head = (row[0], row[1]) if row else (0, GENESIS_HASH)
        seq, prev_hash = self._head[0] + 1, self._head[1]
        body = canonical_json(
            {
                "seq": seq,
                "event_id": str(uuid4()),
                "type": event_type,
                "recorded_at": datetime.now(UTC).isoformat(),
                "trace_id": current_trace_id.get(),
                "data": data,
            }
        )
        digest = chain_hash(prev_hash, body)
        self.connection.execute(
            "INSERT INTO audit_events VALUES (%s, %s, %s, %s)",
            (seq, body, prev_hash, digest),
        )
        self._head = (seq, digest)


class PostgresDatabase:
    """Connection settings plus the checks the runtime makes before serving."""

    def __init__(
        self,
        conninfo: str,
        cipher: ContentCipher | None = None,
        retention: timedelta = timedelta(days=30),
    ) -> None:
        self._conninfo = conninfo
        self._cipher = cipher
        self._retention = retention

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(self._conninfo)

    def require_runtime_role(self) -> None:
        with self.connect() as connection:
            require_current_schema(connection)
            (writable,) = connection.execute(
                "SELECT coalesce(array_agg(name ORDER BY name), '{}') "
                "FROM unnest(%s::text[]) AS name WHERE has_table_privilege("
                "current_user, name, CASE WHEN name = %s THEN 'UPDATE, TRUNCATE' "
                "ELSE 'UPDATE, DELETE, TRUNCATE' END)",
                ([*APPEND_ONLY_TABLES, PURGEABLE_TABLE], PURGEABLE_TABLE),
            ).fetchone()
        if writable:
            raise InsecureDatabaseRoleError(
                f"Runtime role can modify append-only tables: {writable}"
            )

    def _require_cipher(self) -> ContentCipher:
        if self._cipher is None:
            raise ContentKeyUnavailableError("No content key is configured")
        return self._cipher

    def seal(
        self, connection: psycopg.Connection, content_id: str, plaintext: bytes
    ) -> str:
        """Store encrypted content with its retention deadline; return its SHA-256."""
        sealed = self._require_cipher().seal(content_id, plaintext)
        digest = hashlib.sha256(plaintext).hexdigest()
        created_at = datetime.now(UTC)
        connection.execute(
            "INSERT INTO protected_content VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                content_id,
                sealed.key_id,
                sealed.nonce,
                sealed.ciphertext,
                digest,
                created_at,
                created_at + self._retention,
            ),
        )
        return digest

    def open_content(
        self, connection: psycopg.Connection, content_id: str, digest: str
    ) -> bytes:
        """Decrypt and check against the digest kept in the audited record."""
        row = connection.execute(
            "SELECT key_id, nonce, ciphertext FROM protected_content "
            "WHERE content_id = %s",
            (content_id,),
        ).fetchone()
        if row is None:
            raise ProtectedContentUnavailableError("Content removed by retention")
        sealed = SealedContent(row[0], bytes(row[1]), bytes(row[2]))
        plaintext = self._require_cipher().open(content_id, sealed)
        if hashlib.sha256(plaintext).hexdigest() != digest:
            raise ReviewCaseIntegrityError("Protected content digest mismatch")
        return plaintext

    def purge_expired(self) -> tuple[str, ...]:
        """Delete content past its deadline; each removal leaves an audit event."""
        with self.audited() as trail:
            rows = trail.connection.execute(
                "DELETE FROM protected_content WHERE expires_at <= now() "
                "RETURNING content_id, sha256, created_at, expires_at"
            ).fetchall()
            for content_id, digest, created_at, expires_at in sorted(rows):
                trail.append(
                    "protected_content.purged",
                    {
                        "content_id": content_id,
                        "sha256": digest,
                        "created_at": _utc(created_at).isoformat(),
                        "expires_at": _utc(expires_at).isoformat(),
                    },
                )
        return tuple(sorted(row[0] for row in rows))

    @contextmanager
    def audited(self) -> Iterator[_AuditTrail]:
        """One transaction; writers are serialized so the chain stays linear."""
        with self.connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (_AUDIT_LOCK,))
            yield _AuditTrail(connection)


def _snapshot(fields: dict[str, object]) -> str:
    # Same bytes as the SQLite store, so digests match across stores.
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


Build = Callable[[bool], tuple[RecordedAssessment, ReviewCase | None]]


class PostgresAssessmentRepository:
    """Decision metadata and the linked case ID, never retained content.

    Stores Q&A, recommendation and RAG decisions, plus the recommender audit
    evidence and the fairness monitor's observations.
    """

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    def save(
        self,
        record: RecordedAssessment,
        review_case: ReviewCase | None,
        recommendation_audit: dict[str, object] | None = None,
    ) -> None:
        with self._database.audited() as trail:
            self._save(trail, record, review_case, recommendation_audit)

    def save_monitored_recommendation(
        self,
        monitor: tuple[str, MonitorPolicy],
        recommender_version: str,
        counts: SelectionCounts,
        build: Build,
        audit: dict[str, object],
    ) -> tuple[RecordedAssessment, ReviewCase | None]:
        version, policy = monitor
        with self._database.audited() as trail:
            self._register_policy(
                trail, "recommender-monitor", version, _snapshot(asdict(policy))
            )
            require_review, sequence = self._observe(
                trail, version, policy, recommender_version, counts
            )
            record, case = build(require_review)
            self._save(trail, record, case, audit | {"monitor_sequence": sequence})
        return record, case

    @staticmethod
    def _observe(
        trail: _AuditTrail,
        version: str,
        policy: MonitorPolicy,
        recommender_version: str,
        counts: SelectionCounts,
    ) -> tuple[bool, int]:
        # The audit lock serializes writers, so max + 1 cannot collide.
        prior = trail.connection.execute(PRIOR_OBSERVATION).fetchone()
        require_review, observation = next_observation(
            prior, version, policy, recommender_version, counts
        )
        (sequence,) = trail.connection.execute(
            "INSERT INTO recommender_monitor_observations VALUES ("
            "(SELECT coalesce(max(sequence), 0) + 1 "
            "FROM recommender_monitor_observations), %s, %s, %s, %s, %s) "
            "RETURNING sequence",
            (version, recommender_version, *observation),
        ).fetchone()
        trail.append(
            "recommender_monitor.observed",
            {
                "sequence": sequence,
                "monitor_version": version,
                "recommender_version": recommender_version,
                "observation_sha256": _sha256(canonical_json(list(observation))),
                "require_review": require_review,
            },
        )
        return require_review, sequence

    @staticmethod
    def _register_policy(
        trail: _AuditTrail, policy_id: str, version: str, snapshot: str
    ) -> str:
        digest = _sha256(snapshot)
        inserted = trail.connection.execute(
            "INSERT INTO policies VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (policy_id, version, snapshot, digest),
        ).rowcount
        stored = trail.connection.execute(
            "SELECT snapshot_json, sha256 FROM policies "
            "WHERE policy_id = %s AND version = %s",
            (policy_id, version),
        ).fetchone()
        if stored != (snapshot, digest):
            raise PolicyVersionConflictError(
                "Policy content changed without a new version"
            )
        if inserted:
            trail.append(
                "policy.registered",
                {"policy_id": policy_id, "version": version, "sha256": digest},
            )
        return digest

    def _save(
        self,
        trail: _AuditTrail,
        record: RecordedAssessment,
        review_case: ReviewCase | None,
        recommendation_audit: dict[str, object] | None,
    ) -> None:
        require_review_case_link(record, review_case)
        policy = record.policy
        assessment = record.assessment
        if (assessment.policy_id, assessment.policy_version) != (
            policy.policy_id,
            policy.version,
        ):
            raise ValueError("Assessment and policy identities must match")
        digest = self._register_policy(
            trail, policy.policy_id, policy.version, _snapshot(_policy_fields(policy))
        )
        trail.connection.execute(
            "INSERT INTO assessments VALUES (%s, %s, %s, %s, %s, %s)",
            (
                record.assessment_id,
                record.created_at,
                policy.policy_id,
                policy.version,
                assessment.verdict.value,
                json.dumps(assessment.reason_codes),
            ),
        )
        trail.append(
            "assessment.recorded",
            {
                "assessment_id": record.assessment_id,
                "created_at": record.created_at.isoformat(),
                "policy_id": policy.policy_id,
                "policy_version": policy.version,
                "policy_sha256": digest,
                "verdict": assessment.verdict.value,
                "reason_codes": list(assessment.reason_codes),
                "review_case_id": record.review_case_id,
            },
        )
        if review_case is not None:
            self._open_case(trail, review_case)
        if recommendation_audit is not None:
            metadata = canonical_json(recommendation_audit)
            metadata_digest = _sha256(metadata)
            trail.connection.execute(
                "INSERT INTO recommender_audit VALUES (%s, %s, %s)",
                (record.assessment_id, metadata, metadata_digest),
            )
            trail.append(
                "recommendation.audited",
                {
                    "assessment_id": record.assessment_id,
                    "metadata_sha256": metadata_digest,
                },
            )

    def _open_case(self, trail: _AuditTrail, review_case: ReviewCase) -> None:
        content_digest = self._database.seal(
            trail.connection,
            f"review_case:{review_case.case_id}",
            _content_json(review_case.content).encode("utf-8"),
        )
        trail.connection.execute(
            "INSERT INTO review_cases (case_id, assessment_id, created_at, "
            "content_sha256) VALUES (%s, %s, %s, %s)",
            (
                review_case.case_id,
                review_case.assessment_id,
                review_case.created_at,
                content_digest,
            ),
        )
        trail.append(
            "review_case.opened",
            {
                "case_id": review_case.case_id,
                "assessment_id": review_case.assessment_id,
                "created_at": review_case.created_at.isoformat(),
                "content_sha256": content_digest,
            },
        )

    def get(self, assessment_id: str) -> RecordedAssessment | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """SELECT a.assessment_id, a.created_at, a.policy_id,
                          a.policy_version, a.verdict, a.reason_codes_json,
                          p.snapshot_json, p.sha256, r.case_id
                   FROM assessments a JOIN policies p
                   ON a.policy_id = p.policy_id AND a.policy_version = p.version
                   LEFT JOIN review_cases r ON r.assessment_id = a.assessment_id
                   WHERE a.assessment_id = %s""",
                (assessment_id,),
            ).fetchone()
        if row is None:
            return None
        identifier, created_at, policy_id, version, verdict, reasons = row[:6]
        snapshot, digest, case_id = row[6:]
        if _sha256(snapshot) != digest:
            raise ValueError("Stored policy snapshot digest mismatch")
        return RecordedAssessment(
            identifier,
            _utc(created_at),
            _read_policy(snapshot),
            Assessment(
                Verdict(verdict), policy_id, version, tuple(json.loads(reasons))
            ),
            case_id,
        )

    def applied_parameters(self, assessment_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT metadata_json, metadata_sha256 FROM recommender_audit "
                "WHERE assessment_id = %s",
                (assessment_id,),
            ).fetchone()
        if row is None:
            return None
        if _sha256(row[0]) != row[1]:
            raise ValueError("Stored recommendation audit digest mismatch")
        rerank = json.loads(row[0]).get("rerank")
        if rerank is not None and not isinstance(rerank, dict):
            raise ValueError("Stored rerank parameters are malformed")
        return rerank


class PostgresReviewCaseRepository:
    """Protected in-process reads of retained content, separate from audit queries.

    Content is encrypted at rest and removed when its retention period ends.
    """

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    def get(self, case_id: str) -> ReviewCase | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT case_id, assessment_id, created_at, content_sha256 "
                "FROM review_cases WHERE case_id = %s",
                (case_id,),
            ).fetchone()
            if row is None:
                return None
            case_id, assessment_id, created_at, digest = row
            content = self._database.open_content(
                connection, f"review_case:{case_id}", digest
            )
        return ReviewCase(
            case_id,
            assessment_id,
            _utc(created_at),
            _read_content(content.decode("utf-8")),
        )

    def summaries(self) -> tuple[ReviewCaseSummary, ...]:
        # Metadata only: protected_content is never opened or decrypted.
        with self._database.connect() as connection:
            rows = connection.execute(SUMMARY_QUERY).fetchall()
        return read_summaries(rows, _utc)


def _optional_sha256(text: str | None) -> str | None:
    return _sha256(text) if text is not None else None


def _optional_json(text: str | None) -> object:
    return json.loads(text) if text is not None else None


def _resolution_content_id(resolution_id: str, part: str) -> str:
    return f"review_resolution:{resolution_id}:{part}"


class PostgresReviewResolutionRepository:
    """Final review outcomes; one per case, enforced by a unique constraint."""

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    def save(self, resolution: ReviewResolution) -> None:
        supervisor = resolution.supervisor
        content = (
            _content_json(resolution.modified_content)
            if resolution.modified_content is not None
            else None
        )
        labels = _labels_json(resolution.rubric_labels)
        protected = {
            "justification": resolution.justification,
            "modified": content,
        }
        try:
            with self._database.audited() as trail:
                trail.connection.execute(
                    "INSERT INTO review_resolutions (resolution_id, case_id, outcome, "
                    "resolved_at, expires_at, supervisor_identity_id, "
                    "supervisor_snapshot_json, justification_sha256, "
                    "modified_content_sha256, rubric_labels_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        resolution.resolution_id,
                        resolution.case_id,
                        resolution.outcome.value,
                        resolution.resolved_at,
                        resolution.expires_at,
                        supervisor.identity_id if supervisor else None,
                        (
                            json.dumps({"display_name": supervisor.display_name})
                            if supervisor
                            else None
                        ),
                        _optional_sha256(resolution.justification),
                        _optional_sha256(content),
                        labels,
                    ),
                )
                for part, text in protected.items():
                    if text is not None:
                        self._database.seal(
                            trail.connection,
                            _resolution_content_id(resolution.resolution_id, part),
                            text.encode("utf-8"),
                        )
                trail.append(
                    "review.resolved",
                    {
                        "resolution_id": resolution.resolution_id,
                        "case_id": resolution.case_id,
                        "outcome": resolution.outcome.value,
                        "resolved_at": resolution.resolved_at.isoformat(),
                        "expires_at": resolution.expires_at.isoformat(),
                        "supervisor_identity_id": (
                            supervisor.identity_id if supervisor else None
                        ),
                        "justification_sha256": _optional_sha256(
                            resolution.justification
                        ),
                        "modified_content_sha256": _optional_sha256(content),
                        "rubric_labels": _optional_json(labels),
                    },
                )
        except errors.UniqueViolation as error:
            if error.diag.constraint_name == "review_resolutions_one_per_case":
                raise ReviewCaseAlreadyResolvedError("Case already resolved") from error
            raise

    def get(self, case_id: str) -> ReviewResolution | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT resolution_id, case_id, outcome, resolved_at, expires_at, "
                "supervisor_identity_id, supervisor_snapshot_json, "
                "justification_sha256, modified_content_sha256, rubric_labels_json "
                "FROM review_resolutions WHERE case_id = %s",
                (case_id,),
            ).fetchone()
            if row is None:
                return None
            identifier, case, outcome, resolved_at, expires_at = row[:5]
            identity_id, snapshot, justification_digest, content_digest = row[5:9]
            justification, content = (
                self._open(connection, identifier, part, digest)
                for part, digest in (
                    ("justification", justification_digest),
                    ("modified", content_digest),
                )
            )
        supervisor = (
            Supervisor(identity_id, json.loads(snapshot)["display_name"])
            if identity_id is not None
            else None
        )
        return ReviewResolution(
            identifier,
            case,
            ReviewOutcome(outcome),
            _utc(resolved_at),
            _utc(expires_at),
            supervisor,
            justification,
            _read_content(content) if content is not None else None,
            rubric_labels=_read_labels(row[9]),
        )

    def _open(
        self,
        connection: psycopg.Connection,
        resolution_id: str,
        part: str,
        digest: str | None,
    ) -> str | None:
        if digest is None:
            return None
        content_id = _resolution_content_id(resolution_id, part)
        return self._database.open_content(connection, content_id, digest).decode(
            "utf-8"
        )

    def pending_cases(self, opened_until: datetime) -> tuple[tuple[str, datetime], ...]:
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT c.case_id, c.created_at FROM review_cases c "
                "LEFT JOIN review_resolutions r ON r.case_id = c.case_id "
                "WHERE r.case_id IS NULL AND c.created_at <= %s "
                "ORDER BY c.created_at",
                (opened_until,),
            ).fetchall()
        return tuple((case_id, _utc(created_at)) for case_id, created_at in rows)


class PostgresQaDeliveryRepository:
    def __init__(
        self, database: PostgresDatabase, retain_content: bool = False
    ) -> None:
        self._database = database
        self._retain_content = retain_content

    def record(self, assessment_id: str, response_body: bytes) -> None:
        prepared_at = datetime.now(UTC)
        digest = hashlib.sha256(response_body).hexdigest()
        with self._database.audited() as trail:
            inserted = trail.connection.execute(
                "INSERT INTO qa_deliveries VALUES (%s, %s, %s) "
                "ON CONFLICT (assessment_id) DO NOTHING",
                (assessment_id, prepared_at, digest),
            ).rowcount
            if not inserted:
                return
            if self._retain_content:
                trail.connection.execute(
                    "INSERT INTO qa_delivery_content VALUES (%s)", (assessment_id,)
                )
                self._database.seal(
                    trail.connection, f"qa_delivery:{assessment_id}", response_body
                )
            trail.append(
                "qa.delivery.prepared",
                {
                    "assessment_id": assessment_id,
                    "prepared_at": prepared_at.isoformat(),
                    "response_sha256": digest,
                    "content_retained": self._retain_content,
                },
            )

    def review_content(self, assessment_id: str) -> dict:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT response_sha256 FROM qa_delivery_content "
                "JOIN qa_deliveries USING (assessment_id) WHERE assessment_id = %s",
                (assessment_id,),
            ).fetchone()
            if row is None:
                raise QaSampleNotFoundError
            body = self._database.open_content(
                connection, f"qa_delivery:{assessment_id}", row[0]
            )
        return json.loads(body)

    def save_review(self, sample_id: UUID, assessment_id: str, decision: dict) -> dict:
        document = json.dumps(decision, sort_keys=True)
        digest = _sha256(document)
        with self._database.audited() as trail:
            inserted = trail.connection.execute(
                "INSERT INTO qa_sample_reviews (sample_id, assessment_id, "
                "resolved_at, outcome, decision_sha256) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (sample_id, assessment_id) DO NOTHING",
                (
                    str(sample_id),
                    assessment_id,
                    datetime.now(UTC),
                    str(decision.get("outcome")),
                    digest,
                ),
            ).rowcount
            saved, resolved_at = trail.connection.execute(
                "SELECT decision_sha256, resolved_at FROM qa_sample_reviews "
                "WHERE sample_id = %s AND assessment_id = %s",
                (str(sample_id), assessment_id),
            ).fetchone()
            if saved != digest:
                raise ReviewCaseAlreadyResolvedError
            if inserted:
                self._database.seal(
                    trail.connection,
                    f"qa_sample_review:{sample_id}:{assessment_id}",
                    document.encode("utf-8"),
                )
                trail.append(
                    "qa.sample.reviewed",
                    {
                        "sample_id": str(sample_id),
                        "assessment_id": assessment_id,
                        "outcome": decision.get("outcome"),
                        "supervisor_identity_id": decision.get(
                            "supervisor_identity_id"
                        ),
                        "decision_sha256": digest,
                        "resolved_at": _utc(resolved_at).isoformat(),
                    },
                )
        return {**decision, "resolved_at": _utc(resolved_at).isoformat()}

    def intervention_counts(self, sample: QaSample) -> dict[str, int]:
        with self._database.connect() as connection:
            prior, later, combined = connection.execute(
                """
                WITH eligible AS (SELECT unnest(%s::text[]) AS assessment_id),
                prior AS (
                    SELECT assessment_id FROM eligible
                    JOIN review_cases USING (assessment_id)
                    JOIN review_resolutions USING (case_id)
                    WHERE supervisor_identity_id IS NOT NULL
                ),
                later AS (
                    SELECT assessment_id FROM eligible
                    JOIN qa_sample_reviews USING (assessment_id)
                    WHERE sample_id = %s
                )
                SELECT (SELECT count(*) FROM prior), (SELECT count(*) FROM later),
                       (SELECT count(*) FROM (
                           SELECT assessment_id FROM prior
                           UNION SELECT assessment_id FROM later
                       ) AS combined)
                """,
                (list(sample.population), str(sample.sample_id)),
            ).fetchone()
        return {
            "eligible": len(sample.population),
            "prior": prior,
            "retrospective": later,
            "combined": combined,
        }

    def eligible_ids(self, start: datetime, end: datetime) -> tuple[str, ...]:
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT assessment_id FROM qa_deliveries "
                "WHERE prepared_at >= %s AND prepared_at < %s AND (NOT %s OR "
                "assessment_id IN (SELECT assessment_id FROM qa_delivery_content)) "
                "ORDER BY assessment_id",
                (start, end, self._retain_content),
            ).fetchall()
        return tuple(row[0] for row in rows)

    def save(self, sample: QaSample) -> None:
        document = asdict(sample)
        document["sample_id"] = str(sample.sample_id)
        document["start"] = sample.start.isoformat()
        document["end"] = sample.end.isoformat()
        snapshot = json.dumps(document)
        with self._database.audited() as trail:
            trail.connection.execute(
                "INSERT INTO qa_samples VALUES (%s, %s)",
                (str(sample.sample_id), snapshot),
            )
            trail.append(
                "qa.sample.created",
                {
                    "sample_id": str(sample.sample_id),
                    "snapshot_sha256": _sha256(snapshot),
                    "population": len(sample.population),
                    "selected": list(sample.selected),
                },
            )

    def get(self, sample_id: UUID) -> QaSample:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT snapshot_json FROM qa_samples WHERE sample_id = %s",
                (str(sample_id),),
            ).fetchone()
        if row is None:
            raise QaSampleNotFoundError
        document = json.loads(row[0])
        return QaSample(
            sample_id,
            datetime.fromisoformat(document["start"]),
            datetime.fromisoformat(document["end"]),
            document["seed"],
            QaSamplingPolicy(**document["policy"]),
            document["algorithm"],
            tuple(document["population"]),
            tuple(document["selected"]),
        )


class PostgresAuditEventRepository:
    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    def events(self) -> Iterator[AuditEvent]:
        with (
            self._database.connect() as connection,
            connection.cursor(name="audit_events") as cursor,
        ):
            cursor.execute(
                "SELECT seq, body, prev_hash, hash FROM audit_events ORDER BY seq"
            )
            for seq, body, prev_hash, digest in cursor:
                yield AuditEvent(seq, body, prev_hash, digest)


def _checked(digest: str, text: str) -> str | None:
    """A stored digest only if it still matches its stored text."""
    return digest if _sha256(text) == digest else None


_RECORD_QUERIES: dict[str, str] = {
    "policy.registered": (
        "SELECT policy_id, version, sha256, snapshot_json FROM policies"
    ),
    "assessment.recorded": (
        "SELECT a.assessment_id, a.created_at, a.policy_id, a.policy_version, "
        "p.sha256, a.verdict, a.reason_codes_json, r.case_id "
        "FROM assessments a JOIN policies p "
        "ON a.policy_id = p.policy_id AND a.policy_version = p.version "
        "LEFT JOIN review_cases r ON r.assessment_id = a.assessment_id"
    ),
    "review_case.opened": (
        "SELECT case_id, assessment_id, created_at, content_sha256 FROM review_cases"
    ),
    "review.resolved": (
        "SELECT resolution_id, case_id, outcome, resolved_at, expires_at, "
        "supervisor_identity_id, justification_sha256, modified_content_sha256, "
        "rubric_labels_json FROM review_resolutions"
    ),
    "recommendation.audited": (
        "SELECT assessment_id, metadata_sha256, metadata_json FROM recommender_audit"
    ),
    "recommender_monitor.observed": (
        "SELECT sequence, monitor_version, recommender_version, window_json, "
        "control_json, completed_json FROM recommender_monitor_observations"
    ),
    "qa.delivery.prepared": (
        "SELECT d.assessment_id, d.prepared_at, d.response_sha256, "
        "c.assessment_id IS NOT NULL FROM qa_deliveries d "
        "LEFT JOIN qa_delivery_content c ON c.assessment_id = d.assessment_id"
    ),
    "qa.sample.created": "SELECT sample_id, snapshot_json FROM qa_samples",
    "qa.sample.reviewed": (
        "SELECT sample_id, assessment_id, decision_sha256, resolved_at "
        "FROM qa_sample_reviews"
    ),
}


def _record_fields(event_type: str, row: tuple) -> dict[str, object]:
    """Shape a stored row like the data its event recorded."""
    if event_type == "policy.registered":
        policy_id, version, digest, snapshot = row
        return {
            "policy_id": policy_id,
            "version": version,
            "sha256": _checked(digest, snapshot),
        }
    if event_type == "assessment.recorded":
        identifier, created_at, policy_id, version, digest, verdict, reasons = row[:7]
        return {
            "assessment_id": identifier,
            "created_at": _utc(created_at).isoformat(),
            "policy_id": policy_id,
            "policy_version": version,
            "policy_sha256": digest,
            "verdict": verdict,
            "reason_codes": json.loads(reasons),
            "review_case_id": row[7],
        }
    if event_type == "review_case.opened":
        case_id, assessment_id, created_at, digest = row
        return {
            "case_id": case_id,
            "assessment_id": assessment_id,
            "created_at": _utc(created_at).isoformat(),
            "content_sha256": digest,
        }
    if event_type == "review.resolved":
        identifier, case_id, outcome, resolved_at, expires_at = row[:5]
        return {
            "resolution_id": identifier,
            "case_id": case_id,
            "outcome": outcome,
            "resolved_at": _utc(resolved_at).isoformat(),
            "expires_at": _utc(expires_at).isoformat(),
            "supervisor_identity_id": row[5],
            "justification_sha256": row[6],
            "modified_content_sha256": row[7],
            "rubric_labels": _optional_json(row[8]),
        }
    if event_type == "recommendation.audited":
        assessment_id, digest, metadata = row
        return {
            "assessment_id": assessment_id,
            "metadata_sha256": _checked(digest, metadata),
        }
    if event_type == "recommender_monitor.observed":
        sequence, monitor_version, recommender_version, *observation = row
        return {
            "sequence": sequence,
            "monitor_version": monitor_version,
            "recommender_version": recommender_version,
            "observation_sha256": _sha256(canonical_json(observation)),
        }
    if event_type == "qa.delivery.prepared":
        assessment_id, prepared_at, digest, retained = row
        return {
            "assessment_id": assessment_id,
            "prepared_at": _utc(prepared_at).isoformat(),
            "response_sha256": digest,
            "content_retained": retained,
        }
    if event_type == "qa.sample.created":
        sample_id, snapshot = row
        return {"sample_id": sample_id, "snapshot_sha256": _sha256(snapshot)}
    sample_id, assessment_id, digest, resolved_at = row
    return {
        "sample_id": sample_id,
        "assessment_id": assessment_id,
        "decision_sha256": digest,
        "resolved_at": _utc(resolved_at).isoformat(),
    }


class PostgresAuditedRecordRepository:
    """Domain records as their events describe them, for `verify-audit`."""

    def __init__(self, database: PostgresDatabase) -> None:
        self._database = database

    def records(self) -> Iterator[AuditedRecord]:
        with self._database.connect() as connection:
            for event_type, query in _RECORD_QUERIES.items():
                for row in connection.execute(query):
                    yield AuditedRecord(event_type, _record_fields(event_type, row))
