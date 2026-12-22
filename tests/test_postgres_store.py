"""PostgreSQL store, roles and hash chain against a real server.

Set GOVERNANCE_TEST_POSTGRES_URL to a role that can create roles and schemas.
Each test gets its own schema; the roles are created once per session.
"""

import base64
import json
import os
import secrets
import shutil
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo
from pydantic import ValidationError

from app import cli
from app.application.explain_decision import ExplainDecision
from app.core.config import Settings
from app.core.tracing import current_trace_id
from app.domain.audit import AuditCheckpoint, verify_audit, verify_chain
from app.domain.fairness_monitor import MonitorPolicy, SelectionCounts
from app.domain.qa import (
    Assessment,
    PolicyVersionConflictError,
    QaPolicy,
    RecordedAssessment,
    Verdict,
)
from app.domain.qa_sampling import QaSample, QaSampleNotFoundError, QaSamplingPolicy
from app.domain.rag import RagBlock, RagPolicy, RagTiming, RetainedRagContent
from app.domain.recommender import RecommenderPolicy
from app.domain.resolution import (
    CaseType,
    ProtectedContentUnavailableError,
    ReviewCaseAlreadyResolvedError,
    ReviewCaseSummary,
    ReviewOutcome,
    ReviewResolution,
)
from app.domain.review import (
    RetainedQaContent,
    RetainedQaPair,
    RetainedRecommendation,
    ReviewCase,
    ReviewCaseIntegrityError,
    SubmittedDocument,
)
from app.domain.rubric import ClaimLabel, DefectLabel, QuestionLabel, RubricLabel
from app.domain.supervision import Supervisor
from app.infrastructure import postgres_store
from app.infrastructure.content_cipher import (
    ContentKeyUnavailableError,
    parse_content_keys,
)
from app.infrastructure.file_checkpoints import FileCheckpointRepository
from app.infrastructure.postgres_migrations import (
    MIGRATIONS,
    MigrationError,
    apply_migrations,
    require_current_schema,
)
from app.infrastructure.postgres_store import (
    APPEND_ONLY_TABLES,
    InsecureDatabaseRoleError,
    PostgresAssessmentRepository,
    PostgresAuditedRecordRepository,
    PostgresAuditEventRepository,
    PostgresDatabase,
    PostgresQaDeliveryRepository,
    PostgresReviewCaseRepository,
    PostgresReviewResolutionRepository,
)
from app.infrastructure.sqlite_assessment_repository import SqliteAssessmentRepository
from app.main import create_app, create_review_cases, create_storage

ADMIN_URL = os.environ.get("GOVERNANCE_TEST_POSTGRES_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(ADMIN_URL is None, reason="GOVERNANCE_TEST_POSTGRES_URL unset"),
]

_NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)
_POLICY = QaPolicy("qa", "1", 1)
_KEY = base64.b64encode(bytes(range(32))).decode()
_OTHER_KEY = base64.b64encode(bytes(range(32, 64))).decode()
_KEYS = f"k1:{_KEY}"
_CIPHER = parse_content_keys(_KEYS)
_CONTENT = RetainedQaContent((RetainedQaPair("Synthetic q", "Synthetic a"),), ("7",))


class Server:
    """Session roles plus a fresh schema per test, as centinela-ops grants them."""

    def __init__(self, admin_url):
        self.admin_url = admin_url
        prefix = f"gov_t{secrets.token_hex(3)}"
        self.passwords = {}
        self.roles = {}
        for kind in ("migrator", "app", "audit"):
            self.roles[kind] = f"{prefix}_{kind}"
            self.passwords[kind] = secrets.token_urlsafe(18)
        self.schemas = []

    def admin(self):
        return psycopg.connect(self.admin_url, autocommit=True)

    def create_roles(self):
        with self.admin() as connection:
            for kind, role in self.roles.items():
                connection.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER").format(
                        sql.Identifier(role), sql.Literal(self.passwords[kind])
                    )
                )

    def create_schema(self):
        schema = f"s{uuid4().hex[:12]}"
        role = sql.Identifier
        migrator, app, audit = (
            role(self.roles[k]) for k in ("migrator", "app", "audit")
        )
        statements = [
            sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(role(schema), migrator),
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
                role(schema), app, audit
            ),
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                "GRANT SELECT, INSERT ON TABLES TO {}"
            ).format(migrator, role(schema), app),
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} "
                "GRANT SELECT ON TABLES TO {}"
            ).format(migrator, role(schema), audit),
        ]
        with self.admin() as connection:
            for statement in statements:
                connection.execute(statement)
        self.schemas.append(schema)
        return schema

    def url(self, kind, schema):
        return make_conninfo(
            self.admin_url,
            user=self.roles[kind],
            password=self.passwords[kind],
            options=f"-c search_path={schema}",
        )

    def drop(self):
        with self.admin() as connection:
            for schema in self.schemas:
                connection.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                        sql.Identifier(schema)
                    )
                )
            for role in self.roles.values():
                connection.execute(
                    sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role))
                )
                connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


class Store:
    def __init__(self, server, schema):
        self.server = server
        self.schema = schema
        self.migrator_url = server.url("migrator", schema)
        self.app_url = server.url("app", schema)
        self.audit_url = server.url("audit", schema)
        self.database = self.reopen()

    def admin_execute(self, statement, params=()):
        with self.server.admin() as connection:
            connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
            )
            cursor = connection.execute(statement, params)
            return cursor.fetchall() if cursor.description else None

    def reopen(self, cipher=_CIPHER, retention=timedelta(days=30)):
        """Fresh adapters on a fresh connection: nothing comes from memory."""
        return PostgresDatabase(self.app_url, cipher, retention)

    def migrate(self, directory=MIGRATIONS):
        applied = apply_migrations(self.migrator_url, directory)
        # Same grant as centinela-ops after migrations: retention may delete.
        self.admin_execute(
            sql.SQL("GRANT DELETE ON protected_content TO {}").format(
                sql.Identifier(self.server.roles["app"])
            )
        )
        return applied

    def count(self, table):
        return self.admin_execute(
            sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        )[0][0]

    def events(self):
        rows = self.admin_execute("SELECT body FROM audit_events ORDER BY seq")
        return [json.loads(body) for (body,) in rows]


@pytest.fixture(scope="session")
def server():
    instance = Server(ADMIN_URL)
    instance.create_roles()
    yield instance
    instance.drop()


@pytest.fixture
def empty_store(server):
    return Store(server, server.create_schema())


@pytest.fixture
def store(empty_store):
    empty_store.migrate()
    return empty_store


def _record(verdict=Verdict.SUSPEND, policy=_POLICY):
    case_id = str(uuid4()) if verdict is Verdict.SUSPEND else None
    return RecordedAssessment(
        str(uuid4()),
        _NOW,
        policy,
        Assessment(verdict, policy.policy_id, policy.version, ("synthetic",)),
        case_id,
    )


def _case(record):
    return ReviewCase(record.review_case_id, record.assessment_id, _NOW, _CONTENT)


def _save_suspended(database):
    record = _record()
    PostgresAssessmentRepository(database).save(record, _case(record))
    return record


# Migrations


def test_migrations_apply_once_and_are_recorded(empty_store):
    assert apply_migrations(empty_store.migrator_url) == (
        "0001_audit_store",
        "0002_protected_content",
        "0003_recommender_audit",
        "0004_rubric_labels",
    )
    assert apply_migrations(empty_store.migrator_url) == ()
    with psycopg.connect(empty_store.app_url) as connection:
        require_current_schema(connection)


def test_edited_applied_migration_is_refused(empty_store, tmp_path):
    apply_migrations(empty_store.migrator_url)
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
    (tmp_path / "0001_audit_store.sql").write_text("-- edited\n", encoding="utf-8")

    with pytest.raises(MigrationError, match="were edited"):
        apply_migrations(empty_store.migrator_url, tmp_path)


def test_database_ahead_of_the_code_is_refused(empty_store, tmp_path):
    apply_migrations(empty_store.migrator_url)

    with pytest.raises(MigrationError, match="unknown to the code"):
        apply_migrations(empty_store.migrator_url, tmp_path)


def test_failed_migration_leaves_no_partial_schema(empty_store, tmp_path):
    shutil.copy(MIGRATIONS / "0001_audit_store.sql", tmp_path)
    (tmp_path / "0002_broken.sql").write_text("CREATE TABLE x (", encoding="utf-8")

    with pytest.raises(errors.SyntaxError):
        apply_migrations(empty_store.migrator_url, tmp_path)

    assert empty_store.admin_execute(
        "SELECT count(*) FROM pg_tables WHERE schemaname = %s", (empty_store.schema,)
    ) == [(0,)]


def test_runtime_refuses_a_schema_without_migrations(empty_store):
    with pytest.raises(MigrationError, match="no applied migrations"):
        empty_store.database.require_runtime_role()


def test_runtime_refuses_a_schema_missing_migrations(store, tmp_path):
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
    (tmp_path / "0099_next.sql").write_text("SELECT 1;", encoding="utf-8")

    with (
        psycopg.connect(store.app_url) as connection,
        pytest.raises(MigrationError, match="missing migrations"),
    ):
        require_current_schema(connection, tmp_path)


# Roles and append-only enforcement


def test_runtime_role_has_only_select_and_insert(store):
    store.database.require_runtime_role()


def test_owner_role_is_refused_as_runtime_role(store):
    with pytest.raises(InsecureDatabaseRoleError, match="audit_events"):
        PostgresDatabase(store.migrator_url).require_runtime_role()


@pytest.mark.parametrize("table", APPEND_ONLY_TABLES)
@pytest.mark.parametrize(
    "statement", ["UPDATE {} SET {} = {}", "DELETE FROM {}", "TRUNCATE {}"]
)
def test_runtime_role_cannot_change_or_erase_records(store, table, statement):
    _save_suspended(store.database)
    with psycopg.connect(store.app_url) as connection:
        column = connection.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = %s ORDER BY ordinal_position LIMIT 1",
            (table,),
        ).fetchone()[0]
        query = sql.SQL(statement).format(
            sql.Identifier(table), sql.Identifier(column), sql.Identifier(column)
        )
        with pytest.raises(errors.InsufficientPrivilege, match="permission denied"):
            connection.execute(query)


@pytest.mark.parametrize("statement", ["UPDATE {} SET seq = seq", "DELETE FROM {}"])
def test_triggers_block_the_owner_too(store, statement):
    _save_suspended(store.database)
    with (
        psycopg.connect(store.migrator_url) as connection,
        pytest.raises(errors.InsufficientPrivilege, match="append-only"),
    ):
        connection.execute(sql.SQL(statement).format(sql.Identifier("audit_events")))


def test_truncate_trigger_blocks_the_owner(store):
    with (
        psycopg.connect(store.migrator_url) as connection,
        pytest.raises(errors.InsufficientPrivilege, match="append-only"),
    ):
        connection.execute("TRUNCATE assessments CASCADE")


def test_audit_role_can_read_but_not_write(store):
    _save_suspended(store.database)
    with psycopg.connect(store.audit_url) as connection:
        assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (
            3,
        )
        with pytest.raises(errors.InsufficientPrivilege, match="permission denied"):
            connection.execute("INSERT INTO qa_samples VALUES ('x', '{}')")


# Assessments, cases and resolutions


def test_suspended_assessment_and_case_survive_reopening(store):
    record = _save_suspended(store.database)

    database = store.reopen()
    loaded = PostgresAssessmentRepository(database).get(record.assessment_id)
    case = PostgresReviewCaseRepository(database).get(record.review_case_id)

    assert loaded == record
    assert loaded.created_at.tzinfo is UTC
    assert case == _case(record)
    assert [event["type"] for event in store.events()] == [
        "policy.registered",
        "assessment.recorded",
        "review_case.opened",
    ]


def test_events_hold_metadata_and_digests_but_no_retained_content(store):
    _save_suspended(store.database)

    bodies = json.dumps(store.events())

    assert "Synthetic a" not in bodies
    assert "Synthetic q" not in bodies
    assert store.events()[2]["data"]["content_sha256"]


def test_unknown_ids_return_none(store):
    assert PostgresAssessmentRepository(store.database).get("missing") is None
    assert PostgresReviewCaseRepository(store.database).get("missing") is None
    assert PostgresReviewResolutionRepository(store.database).get("missing") is None


def test_policy_is_registered_once_and_conflicts_leave_nothing(store):
    repository = PostgresAssessmentRepository(store.database)
    repository.save(_record(Verdict.DENY), None)
    repository.save(_record(Verdict.ALLOW), None)
    changed = replace(_POLICY, expected_pairs=2)

    with pytest.raises(PolicyVersionConflictError, match="new version"):
        repository.save(_record(Verdict.DENY, changed), None)

    assert store.count("assessments") == 2
    assert [event["type"] for event in store.events()].count("policy.registered") == 1
    assert verify_chain(PostgresAuditEventRepository(store.reopen()).events()).valid


def test_allow_complete_policy_is_stored_and_read_back(store):
    policy = QaPolicy("qa", "2", 1, allow_complete=True)
    record = _record(Verdict.ALLOW, policy)
    PostgresAssessmentRepository(store.database).save(record, None)

    loaded = PostgresAssessmentRepository(store.reopen()).get(record.assessment_id)

    assert loaded.policy.allow_complete


def test_mismatched_policy_identity_is_rejected(store):
    record = _record(Verdict.DENY)
    record = replace(record, assessment=replace(record.assessment, policy_version="9"))

    with pytest.raises(ValueError, match="identities must match"):
        PostgresAssessmentRepository(store.database).save(record, None)


def test_failure_inside_the_transaction_leaves_no_partial_record(store, monkeypatch):
    original = postgres_store._AuditTrail.append
    calls = []

    def failing(self, event_type, data):
        calls.append(event_type)
        if event_type == "review_case.opened":
            raise OSError("Simulated write failure")
        original(self, event_type, data)

    monkeypatch.setattr(postgres_store._AuditTrail, "append", failing)
    record = _record()

    with pytest.raises(OSError, match="Simulated write failure"):
        PostgresAssessmentRepository(store.database).save(record, _case(record))

    database = store.reopen()
    assert PostgresAssessmentRepository(database).get(record.assessment_id) is None
    assert [store.count(t) for t in ("policies", "assessments", "review_cases")] == [
        0,
        0,
        0,
    ]
    assert store.count("audit_events") == 0
    assert calls[-1] == "review_case.opened"


def test_case_needs_a_suspended_assessment_in_the_database(store):
    record = _record(Verdict.DENY)
    PostgresAssessmentRepository(store.database).save(record, None)

    with pytest.raises(errors.CheckViolation, match="suspended assessment"):
        store.admin_execute(
            "INSERT INTO review_cases VALUES (%s, %s, now(), %s)",
            (str(uuid4()), record.assessment_id, "a" * 64),
        )


def test_tampered_case_digest_is_detected(store):
    record = _save_suspended(store.database)
    store.admin_execute("ALTER TABLE review_cases DISABLE TRIGGER USER")
    store.admin_execute("UPDATE review_cases SET content_sha256 = repeat('0', 64)")

    with pytest.raises(ReviewCaseIntegrityError, match="digest mismatch"):
        PostgresReviewCaseRepository(store.database).get(record.review_case_id)


def test_tampered_ciphertext_fails_authentication(store):
    record = _save_suspended(store.database)
    store.admin_execute("ALTER TABLE protected_content DISABLE TRIGGER USER")
    store.admin_execute(
        "UPDATE protected_content SET ciphertext = "
        "set_byte(ciphertext, 0, mod(get_byte(ciphertext, 0) + 1, 256))"
    )

    with pytest.raises(ReviewCaseIntegrityError, match="failed authentication"):
        PostgresReviewCaseRepository(store.database).get(record.review_case_id)


def test_tampered_policy_snapshot_is_detected(store):
    record = _save_suspended(store.database)
    store.admin_execute("ALTER TABLE policies DISABLE TRIGGER USER")
    store.admin_execute("UPDATE policies SET snapshot_json = snapshot_json || ' '")

    with pytest.raises(ValueError, match="snapshot digest mismatch"):
        PostgresAssessmentRepository(store.database).get(record.assessment_id)


def _resolution(record, outcome=ReviewOutcome.MODIFY):
    supervisor = None
    if outcome is not ReviewOutcome.EXPIRED:
        supervisor = Supervisor("sup-1", "Synthetic supervisor")
    return ReviewResolution(
        str(uuid4()),
        record.review_case_id,
        outcome,
        _NOW,
        _NOW + timedelta(hours=1),
        supervisor,
        "Synthetic reason" if supervisor else None,
        _CONTENT if outcome is ReviewOutcome.MODIFY else None,
    )


def test_case_summaries_list_metadata_without_opening_content(store):
    pending = _save_suspended(store.database)
    resolved = _save_suspended(store.database)
    PostgresReviewResolutionRepository(store.database).save(
        _resolution(resolved, ReviewOutcome.REJECT)
    )

    # No content key: listing must not need to decrypt anything.
    summaries = PostgresReviewCaseRepository(store.reopen(None)).summaries()

    expected = sorted(
        [
            ReviewCaseSummary(
                record.review_case_id,
                _NOW,
                CaseType.QA,
                "qa",
                "1",
                ("synthetic",),
                outcome,
            )
            for record, outcome in (
                (pending, None),
                (resolved, ReviewOutcome.REJECT),
            )
        ],
        key=lambda summary: summary.case_id,
    )
    assert list(summaries) == expected
    assert summaries[0].created_at.tzinfo is UTC
    assert "Synthetic" not in repr(summaries)


def test_resolution_survives_reopening_and_is_audited(store):
    record = _save_suspended(store.database)
    resolution = _resolution(record)
    PostgresReviewResolutionRepository(store.database).save(resolution)

    loaded = PostgresReviewResolutionRepository(store.reopen()).get(
        record.review_case_id
    )

    assert loaded == resolution
    event = store.events()[-1]
    assert event["type"] == "review.resolved"
    assert event["data"]["supervisor_identity_id"] == "sup-1"
    assert event["data"]["justification_sha256"]
    assert "Synthetic reason" not in json.dumps(event)


_LABELS = (
    RubricLabel(1, ClaimLabel.UNSUPPORTED, QuestionLabel.RELEVANT),
    RubricLabel(2, defect=DefectLabel.FABRICATION),
)


def test_rubric_labels_survive_reopening_and_are_audited(store):
    record = _save_suspended(store.database)
    resolution = replace(_resolution(record), rubric_labels=_LABELS)
    PostgresReviewResolutionRepository(store.database).save(resolution)

    loaded = PostgresReviewResolutionRepository(store.reopen()).get(
        record.review_case_id
    )

    assert loaded == resolution
    assert store.events()[-1]["data"]["rubric_labels"] == [
        {"position": 1, "claim": "N", "question": "Q1", "defect": None},
        {"position": 2, "claim": None, "question": None, "defect": "G1"},
    ]
    assert _verify_records(store).valid


def test_database_rejects_an_expiry_with_labels(store):
    record = _save_suspended(store.database)
    PostgresReviewResolutionRepository(store.database).save(
        _resolution(record, ReviewOutcome.EXPIRED)
    )
    store.admin_execute("ALTER TABLE review_resolutions DISABLE TRIGGER USER")
    with pytest.raises(errors.CheckViolation):
        store.admin_execute("UPDATE review_resolutions SET rubric_labels_json = '[]'")


def test_resolution_audited_before_labels_still_verifies(server, tmp_path):
    """Upgrade path: rows and events written with migrations 0001 to 0003."""
    earlier = Store(server, server.create_schema())
    previous = tmp_path / "previous"
    previous.mkdir()
    for path in sorted(MIGRATIONS.glob("*.sql"))[:3]:
        shutil.copy(path, previous)
    earlier.migrate(previous)
    record = _save_suspended(earlier.database)
    resolved_at = _NOW.isoformat()
    with earlier.database.audited() as trail:
        trail.connection.execute(
            "INSERT INTO review_resolutions (resolution_id, case_id, outcome, "
            "resolved_at, expires_at) VALUES ('old', %s, 'expired', %s, %s)",
            (record.review_case_id, _NOW, _NOW),
        )
        trail.append(
            "review.resolved",
            {
                "resolution_id": "old",
                "case_id": record.review_case_id,
                "outcome": "expired",
                "resolved_at": resolved_at,
                "expires_at": resolved_at,
                "supervisor_identity_id": None,
                "justification_sha256": None,
                "modified_content_sha256": None,
            },
        )

    assert earlier.migrate() == ("0004_rubric_labels",)

    assert _verify_records(earlier).valid
    loaded = PostgresReviewResolutionRepository(earlier.reopen()).get(
        record.review_case_id
    )
    assert loaded.rubric_labels == ()


def test_request_context_is_sealed_and_absent_from_events(store):
    record = _record()
    content = replace(
        _CONTENT,
        query="Synthetic query",
        submitted_documents=(SubmittedDocument("7", "Synthetic title", "Text"),),
    )
    case = replace(_case(record), content=content)
    PostgresAssessmentRepository(store.database).save(record, case)

    loaded = PostgresReviewCaseRepository(store.reopen()).get(case.case_id)

    assert loaded == case
    assert "Synthetic query" not in _all_text(store)


def test_expired_resolution_has_no_supervisor(store):
    record = _save_suspended(store.database)
    resolution = _resolution(record, ReviewOutcome.EXPIRED)
    PostgresReviewResolutionRepository(store.database).save(resolution)

    assert (
        PostgresReviewResolutionRepository(store.reopen()).get(record.review_case_id)
        == resolution
    )


def test_second_resolution_is_refused_and_not_audited(store):
    record = _save_suspended(store.database)
    repository = PostgresReviewResolutionRepository(store.database)
    repository.save(_resolution(record))
    events = store.count("audit_events")

    with pytest.raises(ReviewCaseAlreadyResolvedError, match="already resolved"):
        repository.save(_resolution(record, ReviewOutcome.REJECT))

    assert store.count("audit_events") == events


def test_other_unique_violations_propagate(store):
    record = _save_suspended(store.database)
    resolution = _resolution(record)
    PostgresReviewResolutionRepository(store.database).save(resolution)
    second = _save_suspended(store.database)

    with pytest.raises(errors.UniqueViolation, match="review_resolutions_pkey"):
        PostgresReviewResolutionRepository(store.database).save(
            replace(_resolution(second), resolution_id=resolution.resolution_id)
        )


def test_tampered_resolution_content_is_detected(store):
    record = _save_suspended(store.database)
    PostgresReviewResolutionRepository(store.database).save(_resolution(record))
    store.admin_execute("ALTER TABLE review_resolutions DISABLE TRIGGER USER")
    store.admin_execute(
        "UPDATE review_resolutions SET modified_content_sha256 = repeat('0', 64)"
    )

    with pytest.raises(ReviewCaseIntegrityError, match="digest mismatch"):
        PostgresReviewResolutionRepository(store.database).get(record.review_case_id)


def test_pending_cases_are_listed_until_resolved(store):
    first = _save_suspended(store.database)
    second = _save_suspended(store.database)
    repository = PostgresReviewResolutionRepository(store.database)
    repository.save(_resolution(first))

    assert repository.pending_cases(_NOW) == ((second.review_case_id, _NOW),)
    assert repository.pending_cases(_NOW - timedelta(seconds=1)) == ()


# Deliveries and retrospective samples


def test_delivery_is_recorded_once_with_its_digest(store):
    record = _record(Verdict.ALLOW)
    PostgresAssessmentRepository(store.database).save(record, None)
    deliveries = PostgresQaDeliveryRepository(store.database)

    deliveries.record(record.assessment_id, b'{"status":"success"}')
    deliveries.record(record.assessment_id, b'{"status":"other"}')

    assert store.count("qa_deliveries") == 1
    assert store.count("qa_delivery_content") == 0
    assert [e["type"] for e in store.events()].count("qa.delivery.prepared") == 1
    with pytest.raises(QaSampleNotFoundError):
        deliveries.review_content(record.assessment_id)


def _delivered(store, count=2):
    deliveries = PostgresQaDeliveryRepository(store.database, retain_content=True)
    identifiers = []
    for _ in range(count):
        record = _record(Verdict.ALLOW)
        PostgresAssessmentRepository(store.database).save(record, None)
        deliveries.record(record.assessment_id, b'{"qa_pairs":[]}')
        identifiers.append(record.assessment_id)
    return deliveries, sorted(identifiers)


def test_retained_delivery_is_readable_and_sampled(store):
    deliveries, identifiers = _delivered(store)
    start = datetime.now(UTC) - timedelta(minutes=1)
    end = datetime.now(UTC) + timedelta(minutes=1)

    assert deliveries.review_content(identifiers[0]) == {"qa_pairs": []}
    assert deliveries.eligible_ids(start, end) == tuple(identifiers)
    assert deliveries.eligible_ids(end, end + timedelta(minutes=1)) == ()
    unretained = PostgresQaDeliveryRepository(store.database)
    assert unretained.eligible_ids(start, end) == tuple(identifiers)


def test_tampered_delivery_content_is_detected(store):
    deliveries, identifiers = _delivered(store, 1)
    store.admin_execute("ALTER TABLE qa_deliveries DISABLE TRIGGER USER")
    store.admin_execute("UPDATE qa_deliveries SET response_sha256 = repeat('0', 64)")

    with pytest.raises(ReviewCaseIntegrityError, match="digest mismatch"):
        deliveries.review_content(identifiers[0])


def _sample(identifiers):
    policy = QaSamplingPolicy("1", 10, 1)
    return QaSample(
        uuid4(),
        _NOW,
        _NOW + timedelta(days=1),
        42,
        policy,
        "sha256-seed-colon-id-v1",
        tuple(identifiers),
        tuple(identifiers[:1]),
    )


def test_sample_and_its_reviews_survive_reopening(store):
    deliveries, identifiers = _delivered(store)
    sample = _sample(identifiers)
    deliveries.save(sample)
    decision = {"outcome": "confirm", "supervisor_identity_id": "sup-1"}

    saved = deliveries.save_review(sample.sample_id, identifiers[0], decision)
    again = deliveries.save_review(sample.sample_id, identifiers[0], decision)

    reopened = PostgresQaDeliveryRepository(store.reopen(), retain_content=True)
    assert reopened.get(sample.sample_id) == sample
    assert saved == again
    assert datetime.fromisoformat(saved["resolved_at"]).tzinfo is not None
    assert reopened.intervention_counts(sample) == {
        "eligible": 2,
        "prior": 0,
        "retrospective": 1,
        "combined": 1,
    }
    types = [event["type"] for event in store.events()]
    assert types.count("qa.sample.created") == 1
    assert types.count("qa.sample.reviewed") == 1
    with pytest.raises(ReviewCaseAlreadyResolvedError):
        deliveries.save_review(
            sample.sample_id, identifiers[0], {**decision, "outcome": "correct"}
        )


def test_prior_supervision_counts_towards_interventions(store):
    record = _save_suspended(store.database)
    PostgresReviewResolutionRepository(store.database).save(_resolution(record))
    deliveries = PostgresQaDeliveryRepository(store.database, retain_content=True)
    deliveries.record(record.assessment_id, b"{}")
    sample = _sample([record.assessment_id])
    deliveries.save(sample)

    assert deliveries.intervention_counts(sample)["prior"] == 1


def test_missing_sample_is_reported(store):
    with pytest.raises(QaSampleNotFoundError):
        PostgresQaDeliveryRepository(store.database).get(uuid4())


# The hash chain


def test_chain_verifies_and_detects_tampering_by_a_superuser(store):
    for _ in range(3):
        _save_suspended(store.database)
    events = PostgresAuditEventRepository(PostgresDatabase(store.audit_url, _CIPHER))
    assert verify_chain(events.events()).valid
    store.admin_execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
    store.admin_execute(
        "UPDATE audit_events SET body = replace(body, 'suspend', 'allow') "
        "WHERE seq = 2"
    )

    report = verify_chain(events.events())

    assert (report.valid, report.failed_seq) == (False, 2)


def test_deleted_middle_event_is_a_gap(store):
    for _ in range(2):
        _save_suspended(store.database)
    store.admin_execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
    store.admin_execute("DELETE FROM audit_events WHERE seq = 3")

    report = verify_chain(PostgresAuditEventRepository(store.database).events())

    assert (report.failed_seq, report.failure) == (4, "sequence gap or reordering")


def test_checkpoint_outside_the_database_detects_a_truncated_tail(store, tmp_path):
    for _ in range(2):
        _save_suspended(store.database)
    events = PostgresAuditEventRepository(store.database)
    head = verify_chain(events.events())
    checkpoint = AuditCheckpoint(head.head_seq, head.head_hash, _NOW)
    store.admin_execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
    store.admin_execute("DELETE FROM audit_events WHERE seq > 3")

    assert verify_chain(events.events()).valid
    report = verify_chain(events.events(), [checkpoint])

    assert report.failure == "truncated before a checkpoint"


def test_concurrent_writers_keep_one_linear_chain(store):
    errors_seen = []

    def write():
        try:
            for _ in range(5):
                _save_suspended(store.reopen())
        except psycopg.Error as error:  # pragma: no cover - reported below
            errors_seen.append(error)

    threads = [threading.Thread(target=write) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    report = verify_chain(PostgresAuditEventRepository(store.database).events())
    assert errors_seen == []
    assert report.valid
    assert report.events == 1 + 6 * 5 * 2
    assert store.admin_execute("SELECT max(seq) FROM audit_events") == [
        (report.events,)
    ]


def test_events_carry_the_current_trace_id(store):
    token = current_trace_id.set("trace-synthetic")
    try:
        _save_suspended(store.database)
    finally:
        current_trace_id.reset(token)
    _save_suspended(store.database)

    traces = [event["trace_id"] for event in store.events()]

    assert traces == ["trace-synthetic"] * 3 + [None, None]


# Composition, HTTP and operations commands


def _settings(store, tmp_path, **overrides):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps({"policy_id": "qa", "version": "1", "expected_pairs": 1})
    )
    values = {
        "_env_file": None,
        "admin_verifier_base_url": "http://search.test",
        "database_url": store.app_url,
        "qa_upstream_base_url": "http://search.test",
        "qa_policy_path": policy,
        "qa_release_key": "synthetic-test-material-of-at-least-32-bytes",
        "content_keys": _KEYS,
    }
    return Settings(**(values | overrides))


def test_settings_refuse_two_stores(store, tmp_path):
    with pytest.raises(ValidationError, match="either a SQLite database or"):
        _settings(store, tmp_path, database=tmp_path / "x.sqlite3")


def test_settings_refuse_an_empty_database_url():
    with pytest.raises(ValidationError, match="at least 1 item"):
        Settings(_env_file=None, database_url="")


def test_composition_refuses_the_owner_role(store, tmp_path):
    with pytest.raises(InsecureDatabaseRoleError):
        create_storage(_settings(store, tmp_path, database_url=store.migrator_url))


def test_composition_without_a_store_has_no_review_cases(tmp_path):
    settings = Settings(_env_file=None)

    assert create_storage(settings) is None
    assert create_review_cases(settings) is None


def test_governed_qa_over_postgres_audits_with_the_request_trace(
    store, tmp_path, respx_mock
):
    client = TestClient(create_app(_settings(store, tmp_path)))
    respx_mock.post("http://search.test/api-se/v1/llm-search/generate-qa/").respond(
        json={
            "status": "success",
            "qa_pairs": [{"question": "Synthetic q", "answer": "Synthetic a"}],
            "source_docs": [{"article_id": 1}],
        }
    )

    response = client.post("/api/v1/governed/qa/generate", json={"query": "q"})

    assert response.status_code == 202
    traces = {event["trace_id"] for event in store.events()}
    assert traces == {response.headers["X-Trace-ID"]}
    assert client.get("/api/v1/status").json()["governance_enabled"]


def test_governed_qa_is_denied_when_postgres_fails(store, tmp_path, respx_mock):
    application = create_app(_settings(store, tmp_path))
    respx_mock.post("http://search.test/api-se/v1/llm-search/generate-qa/").respond(
        json={
            "status": "success",
            "qa_pairs": [{"question": "Synthetic q", "answer": "Synthetic a"}],
            "source_docs": [{"article_id": 1}],
        }
    )
    application.state.qa_assessor._assessments._database = PostgresDatabase(
        make_conninfo(store.app_url, dbname="governance_missing"), _CIPHER
    )

    response = TestClient(application).post(
        "/api/v1/governed/qa/generate", json={"query": "q"}
    )

    assert response.status_code == 403
    assert response.json()["code"] == "QA_DENIED"


def _run_cli(monkeypatch, url, checkpoints, command):
    monkeypatch.setenv("GOVERNANCE_DATABASE_URL", url)
    if checkpoints is None:
        monkeypatch.delenv("GOVERNANCE_AUDIT_CHECKPOINT_PATH", raising=False)
    else:
        monkeypatch.setenv("GOVERNANCE_AUDIT_CHECKPOINT_PATH", str(checkpoints))
    return cli.main([command])


def test_cli_migrates_verifies_and_checkpoints(
    empty_store, tmp_path, monkeypatch, capsys
):
    checkpoints = tmp_path / "checkpoints.jsonl"
    url = empty_store.migrator_url

    assert _run_cli(monkeypatch, url, None, "migrate") == 0
    assert json.loads(capsys.readouterr().out) == {
        "applied": [
            "0001_audit_store",
            "0002_protected_content",
            "0003_recommender_audit",
            "0004_rubric_labels",
        ]
    }
    _save_suspended(empty_store.database)
    audit = empty_store.audit_url
    assert _run_cli(monkeypatch, audit, checkpoints, "checkpoint-audit") == 0
    assert json.loads(capsys.readouterr().out)["checkpoint"]["seq"] == 3
    assert _run_cli(monkeypatch, audit, checkpoints, "checkpoint-audit") == 0
    assert json.loads(capsys.readouterr().out) == {"checkpoint": None}
    assert _run_cli(monkeypatch, audit, checkpoints, "verify-audit") == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    empty_store.admin_execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
    empty_store.admin_execute("DELETE FROM audit_events WHERE seq = 3")

    assert _run_cli(monkeypatch, audit, checkpoints, "verify-audit") == 1
    assert json.loads(capsys.readouterr().out)["failed_seq"] == 3
    assert _run_cli(monkeypatch, audit, checkpoints, "checkpoint-audit") == 1
    assert json.loads(capsys.readouterr().out)["valid"] is False
    assert len(FileCheckpointRepository(checkpoints).load()) == 1


def test_cli_reports_missing_configuration(store, monkeypatch, capsys):
    monkeypatch.delenv("GOVERNANCE_DATABASE_URL", raising=False)
    assert cli.main(["verify-audit"]) == 2
    assert "GOVERNANCE_DATABASE_URL" in capsys.readouterr().out

    assert _run_cli(monkeypatch, store.audit_url, None, "verify-audit") == 2
    assert "GOVERNANCE_AUDIT_CHECKPOINT_PATH" in capsys.readouterr().out


# Encryption at rest and retention (AB#321)


def _all_text(store):
    """Every text and bytea value in the schema, as one string."""
    rows = store.admin_execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND data_type IN ('text', 'bytea', 'character')",
        (store.schema,),
    )
    values = []
    for table, column in rows:
        query = sql.SQL("SELECT {}::text FROM {}").format(
            sql.Identifier(column), sql.Identifier(table)
        )
        values += [value for (value,) in store.admin_execute(query) if value]
    return "\n".join(values)


def test_protected_content_is_encrypted_at_rest(store):
    record = _save_suspended(store.database)
    resolution = _resolution(record)
    PostgresReviewResolutionRepository(store.database).save(resolution)

    stored = _all_text(store)

    assert "Synthetic a" not in stored
    assert "Synthetic reason" not in stored
    assert "53796e7468657469632061" not in stored  # hex of "Synthetic a"
    assert store.count("protected_content") == 3
    assert PostgresReviewCaseRepository(store.reopen()).get(
        record.review_case_id
    ) == _case(record)


def test_reading_without_the_key_is_refused(store):
    record = _save_suspended(store.database)
    other = parse_content_keys(f"k2:{_OTHER_KEY}")

    with pytest.raises(ContentKeyUnavailableError, match="k1"):
        PostgresReviewCaseRepository(store.reopen(other)).get(record.review_case_id)
    with pytest.raises(ContentKeyUnavailableError, match="No content key"):
        PostgresReviewCaseRepository(store.reopen(None)).get(record.review_case_id)


def test_a_different_key_with_the_same_id_fails_authentication(store):
    record = _save_suspended(store.database)
    impostor = parse_content_keys(f"k1:{_OTHER_KEY}")

    with pytest.raises(ReviewCaseIntegrityError, match="failed authentication"):
        PostgresReviewCaseRepository(store.reopen(impostor)).get(record.review_case_id)


def test_writing_without_a_key_stores_nothing(store):
    record = _record()

    with pytest.raises(ContentKeyUnavailableError):
        PostgresAssessmentRepository(store.reopen(None)).save(record, _case(record))

    assert [store.count(t) for t in ("assessments", "audit_events")] == [0, 0]


def test_swapped_ciphertexts_fail_authentication(store):
    first = _save_suspended(store.database)
    _save_suspended(store.database)
    store.admin_execute("ALTER TABLE protected_content DISABLE TRIGGER USER")
    store.admin_execute(
        "UPDATE protected_content SET (nonce, ciphertext) = "
        "(SELECT nonce, ciphertext FROM protected_content o "
        " WHERE o.content_id <> protected_content.content_id)"
    )

    with pytest.raises(ReviewCaseIntegrityError, match="failed authentication"):
        PostgresReviewCaseRepository(store.database).get(first.review_case_id)


def test_rotated_keys_open_old_content_and_seal_with_the_new_one(store):
    old = _save_suspended(store.database)
    rotated = store.reopen(parse_content_keys(f"k2:{_OTHER_KEY},{_KEYS}"))
    new = _save_suspended(rotated)

    cases = PostgresReviewCaseRepository(rotated)

    assert cases.get(old.review_case_id) == _case(old)
    assert cases.get(new.review_case_id) == _case(new)
    assert sorted(store.admin_execute("SELECT key_id FROM protected_content")) == [
        ("k1",),
        ("k2",),
    ]


def test_expired_content_is_purged_with_an_event_and_the_chain_holds(store):
    expired = store.reopen(retention=timedelta(0))
    record = _save_suspended(expired)
    PostgresReviewResolutionRepository(expired).save(_resolution(record))
    kept = _save_suspended(store.database)
    digest = store.admin_execute(
        "SELECT content_sha256 FROM review_cases WHERE case_id = %s",
        (record.review_case_id,),
    )[0][0]

    purged = store.database.purge_expired()

    assert len(purged) == 3
    assert f"review_case:{record.review_case_id}" in purged
    events = [e for e in store.events() if e["type"] == "protected_content.purged"]
    assert {e["data"]["content_id"] for e in events} == set(purged)
    assert digest in {e["data"]["sha256"] for e in events}
    assert all(e["data"]["expires_at"] <= e["recorded_at"] for e in events)
    assert verify_chain(PostgresAuditEventRepository(store.reopen()).events()).valid
    reopened = store.reopen()
    assert PostgresAssessmentRepository(reopened).get(record.assessment_id) == record
    with pytest.raises(ProtectedContentUnavailableError, match="retention"):
        PostgresReviewCaseRepository(reopened).get(record.review_case_id)
    with pytest.raises(ProtectedContentUnavailableError):
        PostgresReviewResolutionRepository(reopened).get(record.review_case_id)
    assert PostgresReviewCaseRepository(reopened).get(kept.review_case_id)
    assert store.count("review_cases") == 2
    assert store.database.purge_expired() == ()


def test_unexpired_content_cannot_be_deleted_or_rewritten(store):
    _save_suspended(store.database)

    assert store.database.purge_expired() == ()
    with (
        psycopg.connect(store.app_url) as connection,
        pytest.raises(errors.InsufficientPrivilege, match="retention period"),
    ):
        connection.execute("DELETE FROM protected_content")
    for statement in (
        "UPDATE protected_content SET key_id = key_id",
        "TRUNCATE protected_content",
    ):
        with (
            psycopg.connect(store.app_url) as connection,
            pytest.raises(errors.InsufficientPrivilege, match="permission denied"),
        ):
            connection.execute(statement)
    with (
        psycopg.connect(store.migrator_url) as connection,
        pytest.raises(errors.InsufficientPrivilege, match="append-only"),
    ):
        connection.execute("UPDATE protected_content SET key_id = key_id")
    assert store.count("protected_content") == 1


def test_role_that_can_rewrite_protected_content_is_refused(store):
    store.admin_execute(
        sql.SQL("GRANT UPDATE ON protected_content TO {}").format(
            sql.Identifier(store.server.roles["app"])
        )
    )

    with pytest.raises(InsecureDatabaseRoleError, match="protected_content"):
        store.database.require_runtime_role()


def test_retained_delivery_and_sample_decision_are_sealed(store):
    deliveries, identifiers = _delivered(store, 1)
    sample = _sample(identifiers)
    deliveries.save(sample)
    decision = {"outcome": "correct", "justification": "Synthetic reason"}

    deliveries.save_review(sample.sample_id, identifiers[0], decision)

    assert deliveries.review_content(identifiers[0]) == {"qa_pairs": []}
    assert "Synthetic reason" not in _all_text(store)
    assert store.count("protected_content") == 2


def test_purged_delivery_content_is_reported_as_expired(store):
    record = _record(Verdict.ALLOW)
    PostgresAssessmentRepository(store.database).save(record, None)
    expired = store.reopen(retention=timedelta(0))
    PostgresQaDeliveryRepository(expired, retain_content=True).record(
        record.assessment_id, b"{}"
    )
    store.database.purge_expired()

    with pytest.raises(ProtectedContentUnavailableError):
        PostgresQaDeliveryRepository(store.database).review_content(
            record.assessment_id
        )


def test_migration_refuses_existing_clear_text_content(empty_store, tmp_path):
    shutil.copy(MIGRATIONS / "0001_audit_store.sql", tmp_path)
    apply_migrations(empty_store.migrator_url, tmp_path)
    digest = "a" * 64
    empty_store.admin_execute(
        "INSERT INTO policies VALUES ('qa', '1', '{}', %s)", (digest,)
    )
    empty_store.admin_execute(
        "INSERT INTO assessments VALUES ('a1', now(), 'qa', '1', 'suspend', '[]')"
    )
    empty_store.admin_execute(
        "INSERT INTO review_cases VALUES ('c1', 'a1', now(), '{}', %s)", (digest,)
    )

    with pytest.raises(errors.RaiseException, match="Clear-text protected content"):
        apply_migrations(empty_store.migrator_url)

    assert empty_store.admin_execute("SELECT version FROM schema_migrations") == [
        ("0001_audit_store",)
    ]


def test_settings_require_keys_and_a_retention_longer_than_review(store, tmp_path):
    with pytest.raises(ValueError, match="requires content keys"):
        create_storage(_settings(store, tmp_path, content_keys=None))
    with pytest.raises(ValidationError, match="outlast the review window"):
        _settings(store, tmp_path, content_retention_days=1, review_window_minutes=1440)


def test_poll_after_retention_is_denied_over_http(store, tmp_path, respx_mock):
    client = TestClient(create_app(_settings(store, tmp_path)))
    respx_mock.post("http://search.test/api-se/v1/llm-search/generate-qa/").respond(
        json={
            "status": "success",
            "qa_pairs": [{"question": "Synthetic q", "answer": "Synthetic a"}],
            "source_docs": [{"article_id": 1}],
        }
    )
    review = client.post("/api/v1/governed/qa/generate", json={"query": "q"}).json()
    store.admin_execute(
        "ALTER TABLE protected_content DISABLE TRIGGER protected_content_purge_expired"
    )
    store.admin_execute("DELETE FROM protected_content")

    response = client.get(
        f"/api/v1/governed/qa/reviews/{review['review_id']}",
        headers={"Authorization": f"Bearer {review['review_token']}"},
    )

    assert response.status_code == 403
    assert "Synthetic a" not in response.text


def test_cli_purges_expired_content(store, monkeypatch, capsys):
    _save_suspended(store.reopen(retention=timedelta(0)))

    assert _run_cli(monkeypatch, store.app_url, None, "purge-expired") == 0
    assert json.loads(capsys.readouterr().out) == {"purged": 1}


def _aged_case(database, policy, content, age):
    """A suspended decision whose review case was opened in the past."""
    opened_at = datetime.now(UTC) - age
    record = RecordedAssessment(
        str(uuid4()),
        opened_at,
        policy,
        Assessment(Verdict.SUSPEND, policy.policy_id, policy.version, ("synthetic",)),
        str(uuid4()),
    )
    case = ReviewCase(record.review_case_id, record.assessment_id, opened_at, content)
    PostgresAssessmentRepository(database).save(record, case)
    return case


def _expiries(store):
    return [
        event["data"]
        for event in store.events()
        if event["type"] == "review.resolved" and event["data"]["outcome"] == "expired"
    ]


def _expire_reviews(monkeypatch, capsys, url):
    # As in the scheduled job, no content key is needed to record an expiry.
    monkeypatch.delenv("GOVERNANCE_CONTENT_KEYS", raising=False)
    monkeypatch.setenv("GOVERNANCE_REVIEW_WINDOW_MINUTES", "60")
    assert _run_cli(monkeypatch, url, None, "expire-reviews") == 0
    return json.loads(capsys.readouterr().out)


def test_cli_records_one_expiry_event_per_overdue_case_of_each_kind(
    store, monkeypatch, capsys
):
    overdue = [
        _aged_case(store.database, policy, content, timedelta(minutes=61))
        for policy, content in (
            (_POLICY, _CONTENT),
            (_RAG_POLICY, _RAG_CONTENT),
            (_RECOMMENDER, _RECOMMENDATION),
        )
    ]
    pending = _aged_case(store.database, _POLICY, _CONTENT, timedelta(minutes=59))
    resolved = _aged_case(store.database, _POLICY, _CONTENT, timedelta(minutes=61))
    resolutions = PostgresReviewResolutionRepository(store.database)
    resolutions.save(replace(_resolution(_record()), case_id=resolved.case_id))

    assert _expire_reviews(monkeypatch, capsys, store.app_url) == {"expired": 3}

    events = _expiries(store)
    assert {(event["case_id"], event["expires_at"]) for event in events} == {
        (case.case_id, (case.created_at + timedelta(hours=1)).isoformat())
        for case in overdue
    }
    assert all(event["supervisor_identity_id"] is None for event in events)
    assert resolutions.get(pending.case_id) is None
    assert resolutions.get(resolved.case_id).outcome is ReviewOutcome.MODIFY
    assert _verify_records(store).valid

    before = store.count("audit_events")
    assert _expire_reviews(monkeypatch, capsys, store.app_url) == {"expired": 0}
    assert store.count("audit_events") == before


def test_cli_records_the_expiry_of_a_case_whose_content_was_purged(
    store, monkeypatch, capsys
):
    age = timedelta(days=31)
    purged = _aged_case(store.reopen(retention=timedelta(0)), _POLICY, _CONTENT, age)
    kept = _aged_case(store.database, _POLICY, _CONTENT, age)
    assert store.database.purge_expired() == (f"review_case:{purged.case_id}",)

    assert _expire_reviews(monkeypatch, capsys, store.app_url) == {"expired": 2}

    assert {event["case_id"] for event in _expiries(store)} == {
        purged.case_id,
        kept.case_id,
    }
    assert _verify_records(store).valid


def test_cli_expiry_with_the_audit_role_records_nothing(store, monkeypatch, capsys):
    _aged_case(store.database, _POLICY, _CONTENT, timedelta(minutes=61))

    with pytest.raises(errors.InsufficientPrivilege):
        _expire_reviews(monkeypatch, capsys, store.audit_url)

    assert store.count("review_resolutions") == 0
    assert _expiries(store) == []


# Recommendations and RAG (migration 0003)

_RECOMMENDER = RecommenderPolicy(
    "draft-3", 0.5, 2, 0.3, 0.9, "fair", "retain", "low_visibility", "unknown", True
)
_MONITOR = ("draft-1", MonitorPolicy(1, 1, 0.8, (-0.1, 0.1), "pool", 0.13, 1, 1))
_RERANK = {"weight": 0.4, "min_protected_share": 0.3}
_RANKING = json.dumps({"recommendations": [{"rank": 1, "final_score": 0.9}]})
_RECOMMENDATION = RetainedRecommendation(_RANKING, (1,), "allow", True)
_RAG_POLICY = RagPolicy("rag-ask-review", "draft-1")
_RAG_CONTENT = RetainedRagContent(
    "Synthetic question?",
    "Synthetic answer [1].",
    (RagBlock("1", "Synthetic title", "Synthetic block."),),
    RagTiming(1, 2, 3, 6),
)
_AUDIT = {"status": 200, "team_hmac": ["a" * 64], "rerank": _RERANK, "list_size": 3}


def _recommendation(verdict=Verdict.SUSPEND):
    record = _record(verdict, _RECOMMENDER)
    case = None
    if verdict is Verdict.SUSPEND:
        case = ReviewCase(
            record.review_case_id, record.assessment_id, _NOW, _RECOMMENDATION
        )
    return record, case


def test_recommendation_and_its_audit_survive_reopening(store):
    record, case = _recommendation()
    PostgresAssessmentRepository(store.database).save(record, case, _AUDIT)

    repository = PostgresAssessmentRepository(store.reopen())
    assert repository.get(record.assessment_id) == record
    assert repository.applied_parameters(record.assessment_id) == _RERANK
    assert PostgresReviewCaseRepository(store.reopen()).get(case.case_id) == case
    assert repository.applied_parameters(str(uuid4())) is None
    audited = [e for e in store.events() if e["type"] == "recommendation.audited"]
    assert audited[0]["data"]["assessment_id"] == record.assessment_id
    assert verify_chain(PostgresAuditEventRepository(store.database).events()).valid


def test_recommendation_without_audit_has_no_applied_parameters(store):
    record, _ = _recommendation(Verdict.DENY)
    PostgresAssessmentRepository(store.database).save(record, None)
    repository = PostgresAssessmentRepository(store.database)
    assert repository.applied_parameters(record.assessment_id) is None
    assert store.count("recommender_audit") == 0


def test_tampered_recommendation_audit_is_detected(store):
    record, _ = _recommendation(Verdict.ALLOW)
    PostgresAssessmentRepository(store.database).save(record, None, _AUDIT)
    store.admin_execute("ALTER TABLE recommender_audit DISABLE TRIGGER USER")
    store.admin_execute(
        "UPDATE recommender_audit SET metadata_json = %s",
        (json.dumps(_AUDIT | {"rerank": {"weight": 0.0}}),),
    )
    with pytest.raises(ValueError, match="audit digest mismatch"):
        PostgresAssessmentRepository(store.database).applied_parameters(
            record.assessment_id
        )


def test_malformed_rerank_is_refused(store):
    record, _ = _recommendation(Verdict.ALLOW)
    PostgresAssessmentRepository(store.database).save(
        record, None, _AUDIT | {"rerank": [1]}
    )
    with pytest.raises(ValueError, match="malformed"):
        PostgresAssessmentRepository(store.database).applied_parameters(
            record.assessment_id
        )


def _monitored(repository, counts):
    requested = []

    def build(require_review):
        requested.append(require_review)
        verdict = Verdict.SUSPEND if require_review else Verdict.ALLOW
        return _recommendation(verdict)

    record, _ = repository.save_monitored_recommendation(
        _MONITOR, _RECOMMENDER.version, counts, build, _AUDIT
    )
    return requested[0], record


_OBSERVED = (
    SelectionCounts(1, 5, 10, 10),  # out of threshold: escalates
    SelectionCounts(5, 5, 10, 10),  # within: returns, still reviewed
    SelectionCounts(5, 5, 10, 10),  # automatic again
)


def test_monitor_matches_the_sqlite_store_and_is_audited(store, tmp_path):
    postgres = PostgresAssessmentRepository(store.database)
    sqlite = SqliteAssessmentRepository(tmp_path / "monitor.sqlite3")

    observed = [_monitored(postgres, counts) for counts in _OBSERVED]
    expected = [_monitored(sqlite, counts)[0] for counts in _OBSERVED]

    assert [review for review, _ in observed] == expected == [True, True, False]
    rows = store.admin_execute(
        "SELECT sequence, window_json, control_json, completed_json "
        "FROM recommender_monitor_observations ORDER BY sequence"
    )
    assert [row[0] for row in rows] == [1, 2, 3]
    with closing(sqlite3.connect(tmp_path / "monitor.sqlite3")) as connection:
        local = connection.execute(
            "SELECT sequence, window_json, control_json, completed_json "
            "FROM recommender_monitor_observations ORDER BY sequence"
        ).fetchall()
    assert rows == local
    last = observed[-1][1].assessment_id
    metadata = store.admin_execute(
        "SELECT metadata_json FROM recommender_audit WHERE assessment_id = %s",
        (last,),
    )[0][0]
    assert json.loads(metadata)["monitor_sequence"] == 3
    types = [event["type"] for event in store.events()]
    assert types.count("recommender_monitor.observed") == 3
    assert types.count("policy.registered") == 2  # monitor and recommender


def test_failed_monitored_build_leaves_no_observation(store):
    def build(require_review):
        raise ValueError("synthetic failure")

    with pytest.raises(ValueError, match="synthetic failure"):
        PostgresAssessmentRepository(store.database).save_monitored_recommendation(
            _MONITOR, _RECOMMENDER.version, _OBSERVED[0], build, _AUDIT
        )
    assert store.count("recommender_monitor_observations") == 0
    assert store.count("audit_events") == 0


def test_rag_decision_and_retained_answer_survive_reopening(store):
    record = _record(policy=_RAG_POLICY)
    case = ReviewCase(record.review_case_id, record.assessment_id, _NOW, _RAG_CONTENT)
    PostgresAssessmentRepository(store.database).save(record, case)

    assert (
        PostgresAssessmentRepository(store.reopen()).get(record.assessment_id) == record
    )
    assert PostgresReviewCaseRepository(store.reopen()).get(case.case_id) == case
    (snapshot,) = store.admin_execute(
        "SELECT snapshot_json FROM policies WHERE policy_id = 'rag-ask-review'"
    )[0]
    assert json.loads(snapshot)["kind"] == "rag"
    assert "Synthetic" not in json.dumps(store.events())


def test_recommender_and_rag_routes_use_postgres(store, tmp_path):
    settings = _settings(
        store,
        tmp_path,
        recommender_upstream_base_url="http://recommender.test",
        recommender_hmac_key="synthetic-test-material-of-at-least-32-bytes",
        rag_upstream_base_url="http://rag.test",
        rag_release_key="synthetic-test-material-of-at-least-32-bytes",
    )
    application = create_app(settings)
    state = application.state
    assert isinstance(state.recommender_assessments, PostgresAssessmentRepository)
    assert state.rag is not None
    assert state.decision_explainer is not None


def test_recommendation_is_explained_from_postgres_until_purged(store):
    record, case = _recommendation()
    expiring = store.reopen(retention=timedelta(0))
    PostgresAssessmentRepository(expiring).save(record, case, _AUDIT)
    explainer = ExplainDecision(
        PostgresAssessmentRepository(store.database),
        PostgresReviewCaseRepository(store.database),
        PostgresAssessmentRepository(store.database),
    )

    explained = explainer.execute(record.assessment_id)
    assert explained.applied_parameters["min_protected_share"] == 0.3
    assert [row.final_score for row in explained.evidence.ranking] == [0.9]

    store.database.purge_expired()
    purged = explainer.execute(record.assessment_id)
    assert purged.evidence is None
    assert purged.assessment == record


# Stored records against their events (H-I01, 2026-12-04)


def _every_record_type(store):
    record = _save_suspended(store.database)
    PostgresReviewResolutionRepository(store.database).save(_resolution(record))
    deliveries, identifiers = _delivered(store)
    sample = _sample(identifiers)
    deliveries.save(sample)
    deliveries.save_review(sample.sample_id, identifiers[0], {"outcome": "confirm"})
    _monitored(PostgresAssessmentRepository(store.database), _OBSERVED[0])
    return record


def _verify_records(store):
    audit = PostgresDatabase(store.audit_url)
    return verify_audit(
        PostgresAuditEventRepository(audit).events(),
        (),
        PostgresAuditedRecordRepository(audit).records(),
    )


def test_records_of_every_type_match_their_events(store):
    _every_record_type(store)

    report = _verify_records(store)

    assert report.valid
    types = {event["type"] for event in store.events()}
    assert types >= {
        "policy.registered",
        "assessment.recorded",
        "review_case.opened",
        "review.resolved",
        "recommendation.audited",
        "recommender_monitor.observed",
        "qa.delivery.prepared",
        "qa.sample.created",
        "qa.sample.reviewed",
    }


@pytest.mark.parametrize(
    ("table", "statement", "failure"),
    [
        (
            "assessments",
            "UPDATE assessments SET verdict = 'allow', reason_codes_json = '[]' "
            "WHERE verdict = 'suspend'",
            "record differs from its audit event",
        ),
        (
            "policies",
            "UPDATE policies SET snapshot_json = snapshot_json || ' '",
            "record differs from its audit event",
        ),
        (
            "recommender_audit",
            "UPDATE recommender_audit SET metadata_json = '{}'",
            "record differs from its audit event",
        ),
        (
            "review_resolutions",
            "DELETE FROM review_resolutions",
            "audit event without record",
        ),
        (
            "review_resolutions",
            "UPDATE review_resolutions SET rubric_labels_json = '[]'",
            "record differs from its audit event",
        ),
        (
            "recommender_monitor_observations",
            "UPDATE recommender_monitor_observations SET control_json = '{}'",
            "record differs from its audit event",
        ),
        (
            "qa_samples",
            "UPDATE qa_samples SET snapshot_json = snapshot_json || ' '",
            "record differs from its audit event",
        ),
    ],
)
def test_privileged_record_edit_is_detected(store, table, statement, failure):
    _every_record_type(store)
    store.admin_execute(
        sql.SQL("ALTER TABLE {} DISABLE TRIGGER USER").format(sql.Identifier(table))
    )
    store.admin_execute(statement)

    report = _verify_records(store)

    assert report.failure == failure
    assert verify_chain(PostgresAuditEventRepository(store.database).events()).valid


def test_record_without_event_is_detected(store):
    record = _save_suspended(store.database)
    store.admin_execute(
        "INSERT INTO assessments SELECT %s, created_at, policy_id, policy_version, "
        "'allow', '[]' FROM assessments WHERE assessment_id = %s",
        (str(uuid4()), record.assessment_id),
    )

    assert _verify_records(store).failure == "record without audit event"


def test_cli_verify_reports_an_edited_decision(store, tmp_path, monkeypatch, capsys):
    _save_suspended(store.database)
    checkpoints = tmp_path / "checkpoints.jsonl"
    audit = store.audit_url
    assert _run_cli(monkeypatch, audit, checkpoints, "checkpoint-audit") == 0
    capsys.readouterr()
    store.admin_execute("ALTER TABLE assessments DISABLE TRIGGER USER")
    store.admin_execute("UPDATE assessments SET verdict = 'allow'")

    assert _run_cli(monkeypatch, audit, checkpoints, "verify-audit") == 1
    assert json.loads(capsys.readouterr().out)["failure"] == (
        "record differs from its audit event"
    )
    assert _run_cli(monkeypatch, audit, checkpoints, "checkpoint-audit") == 1
    assert len(FileCheckpointRepository(checkpoints).load()) == 1
