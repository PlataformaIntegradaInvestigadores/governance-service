import base64
import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.application.resolve_review import ReviewCases
from app.core.config import Settings
from app.domain.qa import Assessment, QaPolicy, RecordedAssessment, Verdict
from app.domain.rag import RagBlock, RagPolicy, RagTiming, RetainedRagContent
from app.domain.recommender import RecommenderPolicy
from app.domain.resolution import (
    CaseType,
    ReviewCaseSummary,
    ReviewOutcome,
    ReviewResolution,
)
from app.domain.review import (
    RetainedQaContent,
    RetainedQaPair,
    RetainedRecommendation,
    ReviewCase,
)
from app.domain.supervision import Supervisor
from app.infrastructure.sqlite_assessment_repository import (
    SqliteAssessmentRepository,
    SqliteReviewCaseRepository,
    SqliteReviewResolutionRepository,
)
from app.main import create_app

WINDOW = timedelta(hours=24)
T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
ANA = Supervisor("U000000001", "Ana Reviewer")
TOKEN = "synthetic-access-token"  # noqa: S105 - test value, never a real credential
AUTH = {"X-Admin-Token": TOKEN}
VERIFIER_URL = "http://search.test/internal/auth/validate-admin-token/"
RETAINED_ANSWER = "Synthetic retained answer"
JUSTIFICATION_TEXT = "Synthetic justification text"

QA_POLICY = QaPolicy("search-qa-review", "draft-1", 3)
RAG_POLICY = RagPolicy("rag-ask-review", "draft-1")
RECO_POLICY = RecommenderPolicy(
    "reco-draft-3", 0.3, 2, 0.3, 0.5, "rerank", "retain", "protected", "unknown", True
)
QA_CONTENT = RetainedQaContent((RetainedQaPair("Q", RETAINED_ANSWER),), ("a-1",))
RAG_CONTENT = RetainedRagContent(
    "query",
    f"{RETAINED_ANSWER} [1]",
    (RagBlock("1", "Title", "Block"),),
    RagTiming(1, 1, 1, 3),
)
RECO_CONTENT = RetainedRecommendation(
    '{"recommendations":[{"rank":1}]}', (1,), "approve", True
)
KINDS = {
    CaseType.QA: (QA_POLICY, QA_CONTENT),
    CaseType.RAG: (RAG_POLICY, RAG_CONTENT),
    CaseType.RECOMMENDATION: (RECO_POLICY, RECO_CONTENT),
}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def database(tmp_path):
    return tmp_path / "governance.sqlite3"


@pytest.fixture
def clock():
    return Clock(T0 + timedelta(hours=1))


@pytest.fixture
def reviews(database, clock):
    return ReviewCases(
        SqliteAssessmentRepository(database),
        SqliteReviewCaseRepository(database),
        SqliteReviewResolutionRepository(database),
        WINDOW,
        clock,
    )


def open_case(database, case_id, created_at, kind=CaseType.QA, reasons=("HUMAN",)):
    policy, content = KINDS[kind]
    record = RecordedAssessment(
        f"assessment-{case_id}",
        created_at,
        policy,
        Assessment(Verdict.SUSPEND, policy.policy_id, policy.version, reasons),
        case_id,
    )
    case = ReviewCase(case_id, record.assessment_id, created_at, content)
    SqliteAssessmentRepository(database).save(record, case)


def resolve(database, case_id, outcome, at=T0):
    expired = outcome is ReviewOutcome.EXPIRED
    SqliteReviewResolutionRepository(database).save(
        ReviewResolution(
            f"resolution-{case_id}",
            case_id,
            outcome,
            at,
            at + WINDOW,
            None if expired else ANA,
            None if expired else JUSTIFICATION_TEXT,
        )
    )


def ids(page):
    return [item.summary.case_id for item in page.items]


# Store


def test_summaries_hold_metadata_of_every_kind_without_content(database):
    open_case(database, "c-rag", T0 + timedelta(minutes=2), CaseType.RAG)
    open_case(database, "c-qa", T0, CaseType.QA, ("HUMAN", "PARTIAL_GENERATION"))
    open_case(database, "c-reco", T0 + timedelta(minutes=1), CaseType.RECOMMENDATION)
    resolve(database, "c-qa", ReviewOutcome.REJECT)

    summaries = SqliteReviewCaseRepository(database).summaries()

    assert summaries == (
        ReviewCaseSummary(
            "c-qa",
            T0,
            CaseType.QA,
            "search-qa-review",
            "draft-1",
            ("HUMAN", "PARTIAL_GENERATION"),
            ReviewOutcome.REJECT,
        ),
        ReviewCaseSummary(
            "c-reco",
            T0 + timedelta(minutes=1),
            CaseType.RECOMMENDATION,
            "recommender-fairness",
            "reco-draft-3",
            ("HUMAN",),
            None,
        ),
        ReviewCaseSummary(
            "c-rag",
            T0 + timedelta(minutes=2),
            CaseType.RAG,
            "rag-ask-review",
            "draft-1",
            ("HUMAN",),
            None,
        ),
    )
    assert RETAINED_ANSWER not in repr(summaries)


def test_summaries_order_by_time_even_with_mixed_offsets(database):
    open_case(database, "late", T0 + timedelta(hours=1))
    quito = timezone(timedelta(hours=-5))
    open_case(database, "early", (T0 + timedelta(minutes=30)).astimezone(quito))
    open_case(database, "b", T0)
    open_case(database, "a", T0)

    listed = [item.case_id for item in SqliteReviewCaseRepository(database).summaries()]

    assert listed == ["a", "b", "early", "late"]


def test_summaries_of_an_empty_store_are_empty(database):
    assert SqliteReviewCaseRepository(database).summaries() == ()


def test_summary_requires_a_timezone_aware_time():
    with pytest.raises(ValueError, match="timezone-aware"):
        ReviewCaseSummary(
            "c", datetime(2026, 12, 1), CaseType.QA, "p", "1", (), None  # noqa: DTZ001
        )


# Use case


def test_list_defaults_to_pending_cases_soonest_deadline_first(
    database, reviews, clock
):
    open_case(database, "newer", T0 + timedelta(minutes=5))
    open_case(database, "older", T0)
    open_case(database, "overdue", T0 - WINDOW)
    open_case(database, "rejected", T0 + timedelta(minutes=1))
    resolve(database, "rejected", ReviewOutcome.REJECT)

    page = reviews.list_cases()

    assert ids(page) == ["older", "newer"]
    assert [item.status for item in page.items] == ["pending", "pending"]
    assert page.items[0].expires_at == T0 + WINDOW
    assert page.next_after is None


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("expired", ["overdue", "recorded-expiry"]),
        ("approve", ["approved"]),
        ("modify", []),
        ("reject", ["rejected"]),
    ],
)
def test_list_filters_by_state(database, reviews, status, expected):
    open_case(database, "overdue", T0 - WINDOW)
    open_case(database, "recorded-expiry", T0 - WINDOW + timedelta(minutes=1))
    resolve(database, "recorded-expiry", ReviewOutcome.EXPIRED)
    open_case(database, "approved", T0)
    resolve(database, "approved", ReviewOutcome.APPROVE)
    open_case(database, "rejected", T0 + timedelta(minutes=1))
    resolve(database, "rejected", ReviewOutcome.REJECT)
    open_case(database, "pending", T0 + timedelta(minutes=2))

    assert ids(reviews.list_cases(status)) == expected


def test_list_filters_by_case_type(database, reviews):
    open_case(database, "qa", T0, CaseType.QA)
    open_case(database, "rag", T0 + timedelta(minutes=1), CaseType.RAG)
    open_case(database, "reco", T0 + timedelta(minutes=2), CaseType.RECOMMENDATION)

    assert ids(reviews.list_cases(case_type=CaseType.RAG)) == ["rag"]
    assert ids(reviews.list_cases(case_type=CaseType.RECOMMENDATION)) == ["reco"]


def test_list_pages_with_a_position_until_no_case_remains(database, reviews):
    for minute, case_id in enumerate(["c1", "c2", "c3", "c4", "c5"]):
        open_case(database, case_id, T0 + timedelta(minutes=minute))
    open_case(database, "done", T0 + timedelta(minutes=10))
    resolve(database, "done", ReviewOutcome.APPROVE)

    first = reviews.list_cases(limit=2)
    second = reviews.list_cases(limit=2, after=first.next_after)
    third = reviews.list_cases(limit=2, after=second.next_after)

    assert (ids(first), ids(second), ids(third)) == (["c1", "c2"], ["c3", "c4"], ["c5"])
    assert first.next_after == (T0 + timedelta(minutes=1), "c2")
    assert third.next_after is None


def test_exactly_full_last_page_has_no_next_position(database, reviews):
    open_case(database, "c1", T0)
    open_case(database, "c2", T0 + timedelta(minutes=1))

    assert reviews.list_cases(limit=2).next_after is None


def test_list_rejects_a_nonpositive_limit(reviews):
    with pytest.raises(ValueError, match="Limit must be positive"):
        reviews.list_cases(limit=0)


def test_list_is_empty_without_cases(reviews):
    page = reviews.list_cases()
    assert page.items == ()
    assert page.next_after is None


# HTTP route


@pytest.fixture
def api(database, reviews, respx_mock):
    settings = Settings(
        _env_file=None, admin_verifier_base_url="http://search.test", database=database
    )
    application = create_app(settings)
    application.state.review_cases = reviews
    verifier = respx_mock.get(VERIFIER_URL).respond(204)
    return TestClient(application), verifier


def assert_error(response, status_code, code):
    assert response.status_code == status_code
    assert response.json() == {"code": code, "trace_id": response.headers["X-Trace-ID"]}
    assert response.headers["Cache-Control"] == "no-store"


def test_route_lists_metadata_without_content_or_caching(api, database):
    client, _ = api
    open_case(database, "c-rag", T0 + timedelta(minutes=1), CaseType.RAG)
    open_case(database, "c-qa", T0, CaseType.QA, ("HUMAN", "PARTIAL_GENERATION"))

    response = client.get("/api/v1/review-cases/", headers=AUTH)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "items": [
            {
                "case_id": "c-qa",
                "case_type": "qa",
                "created_at": T0.isoformat(),
                "expires_at": (T0 + WINDOW).isoformat(),
                "status": "pending",
                "policy": {"policy_id": "search-qa-review", "version": "draft-1"},
                "reason_codes": ["HUMAN", "PARTIAL_GENERATION"],
            },
            {
                "case_id": "c-rag",
                "case_type": "rag",
                "created_at": (T0 + timedelta(minutes=1)).isoformat(),
                "expires_at": (T0 + timedelta(minutes=1) + WINDOW).isoformat(),
                "status": "pending",
                "policy": {"policy_id": "rag-ask-review", "version": "draft-1"},
                "reason_codes": ["HUMAN"],
            },
        ],
        "next_cursor": None,
    }


def test_route_hides_resolution_justification(api, database):
    client, _ = api
    open_case(database, "c-qa", T0)
    resolve(database, "c-qa", ReviewOutcome.REJECT)

    response = client.get("/api/v1/review-cases/?status=reject", headers=AUTH)

    assert [item["case_id"] for item in response.json()["items"]] == ["c-qa"]
    assert JUSTIFICATION_TEXT not in response.text
    assert RETAINED_ANSWER not in response.text
    assert ANA.display_name not in response.text


def test_route_filters_and_pages_with_an_opaque_cursor(api, database):
    client, _ = api
    for minute in range(3):
        open_case(database, f"qa-{minute}", T0 + timedelta(minutes=minute))
    open_case(database, "rag", T0 + timedelta(minutes=5), CaseType.RAG)
    url = "/api/v1/review-cases/?case_type=qa&limit=2"

    first = client.get(url, headers=AUTH).json()
    cursor = first["next_cursor"]
    second = client.get(f"{url}&cursor={cursor}", headers=AUTH).json()

    assert [item["case_id"] for item in first["items"]] == ["qa-0", "qa-1"]
    assert [item["case_id"] for item in second["items"]] == ["qa-2"]
    assert second["next_cursor"] is None
    assert "=" not in cursor


def _cursor(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "query",
    [
        "status=open",
        "status=EXPIRED",
        "case_type=chat",
        "limit=0",
        "limit=101",
        "limit=many",
        "cursor=",
        "cursor=" + "x" * 513,
        "cursor=%25%25%25",
        "cursor=" + _cursor("not json"),
        "cursor=" + _cursor("[1, 2, 3]"),
        "cursor=" + _cursor("[1, 2]"),
        "cursor=" + _cursor('["2026-12-01T12:00:00", "naive"]'),
        "cursor=" + _cursor('["2026-12-01T12:00:00+00:00", 7]'),
        "cursor=" + _cursor('["yesterday", "c"]'),
        "cursor=%FF%FE",
    ],
)
def test_invalid_list_parameters_are_rejected_without_echo(api, database, query):
    client, _ = api
    open_case(database, "c-qa", T0)

    response = client.get(f"/api/v1/review-cases/?{query}", headers=AUTH)

    assert_error(response, 422, "INVALID_REQUEST")
    assert "c-qa" not in response.text


def test_cursor_bytes_that_are_not_utf8_are_rejected(api):
    client, _ = api
    cursor = base64.urlsafe_b64encode(b"\xff\xfe").decode()
    assert_error(
        client.get(f"/api/v1/review-cases/?cursor={cursor}", headers=AUTH),
        422,
        "INVALID_REQUEST",
    )


def test_list_requires_an_authorized_supervisor(api, database):
    client, verifier = api
    open_case(database, "c-qa", T0)

    assert_error(client.get("/api/v1/review-cases/"), 401, "AUTHENTICATION_REQUIRED")
    verifier.respond(403)
    denied = client.get("/api/v1/review-cases/", headers=AUTH)
    assert_error(denied, 403, "ADMIN_TOKEN_REJECTED")
    assert "c-qa" not in denied.text


def test_list_is_unavailable_without_a_database(respx_mock):
    settings = Settings(_env_file=None, admin_verifier_base_url="http://search.test")
    client = TestClient(create_app(settings))
    respx_mock.get(VERIFIER_URL).respond(204)
    assert_error(
        client.get("/api/v1/review-cases/", headers=AUTH),
        503,
        "SUPERVISION_NOT_CONFIGURED",
    )


def test_list_survives_reopening_the_store(database, clock):
    open_case(database, "c-qa", T0)
    resolve(database, "c-qa", ReviewOutcome.APPROVE)

    reopened = ReviewCases(
        SqliteAssessmentRepository(database),
        SqliteReviewCaseRepository(database),
        SqliteReviewResolutionRepository(database),
        WINDOW,
        clock,
    )

    assert ids(reopened.list_cases("approve")) == ["c-qa"]


def test_storage_failure_propagates_instead_of_an_empty_list(api, database):
    client, _ = api
    open_case(database, "c-qa", T0)
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE review_resolutions")

    with pytest.raises(sqlite3.OperationalError, match="review_resolutions"):
        client.get("/api/v1/review-cases/", headers=AUTH)
