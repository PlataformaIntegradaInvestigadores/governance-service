import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.application.explain_decision import ExplainDecision
from app.core.config import Settings
from app.domain.resolution import ProtectedContentUnavailableError
from app.domain.review import RetainedQaContent, RetainedQaPair
from app.infrastructure.sqlite_assessment_repository import (
    SqliteAssessmentRepository,
    SqliteReviewCaseRepository,
)
from app.main import create_app, create_qa_assessor

_ADMIN = {"X-Admin-Token": "synthetic-admin-session"}
_VERIFIER = "http://search.test/internal/auth/validate-admin-token/"
_NO_APPLIED = SimpleNamespace(applied_parameters=lambda _: None)
_PRIVATE_ANSWER = "Synthetic retained answer text"
_PRIVATE_QUESTION = "Synthetic retained question text"
_SOURCE = "synthetic-article"
_BODY = {
    "status": "success",
    "qa_pairs": [{"question": _PRIVATE_QUESTION, "answer": _PRIVATE_ANSWER}],
    "source_docs": [{"article_id": _SOURCE}],
}


@pytest.fixture
def setup(tmp_path):
    settings = Settings(
        _env_file=None,
        database=tmp_path / "decisions.sqlite3",
        admin_verifier_base_url="http://search.test",
    )
    policy_path = tmp_path / "policy.json"
    policy = {"policy_id": "synthetic-qa", "version": "1", "expected_pairs": 2}
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    assessor = create_qa_assessor(policy_path, settings.database)
    return SimpleNamespace(
        policy_path=policy_path,
        settings=settings,
        assessor=assessor,
        client=TestClient(create_app(settings)),
    )


def _url(assessment_id):
    return f"/api/v1/assessments/{assessment_id}/explanation"


def test_explanation_uses_original_decision_after_policy_change_and_reopen(
    setup, respx_mock
):
    record = setup.assessor.execute(_BODY)
    setup.policy_path.write_text(
        json.dumps({"policy_id": "synthetic-qa", "version": "2", "expected_pairs": 8}),
        encoding="utf-8",
    )
    reopened = TestClient(create_app(setup.settings))
    respx_mock.get(_VERIFIER).respond(204)
    resolved = reopened.post(
        f"/api/v1/review-cases/{record.review_case_id}/resolution",
        headers=_ADMIN,
        json={"outcome": "reject", "justification": "Synthetic resolution"},
    )
    assert resolved.status_code == 201

    result = reopened.get(_url(record.assessment_id), headers=_ADMIN)

    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == {
        "assessment_id": record.assessment_id,
        "review_case_id": record.review_case_id,
        "created_at": record.created_at.isoformat(),
        "case_type": "qa",
        "verdict": "suspend",
        "reason_codes": ["HUMAN_REVIEW_REQUIRED", "PARTIAL_GENERATION"],
        "policy": {
            "policy_id": "synthetic-qa",
            "version": "1",
            "parameters": {"expected_pairs": 2, "allow_complete": False},
        },
        "applied_parameters": None,
        "evidence": {"pair_count": 1, "source_article_ids": [_SOURCE]},
    }
    assert _PRIVATE_QUESTION not in result.text
    assert _PRIVATE_ANSWER not in result.text
    assert "Synthetic resolution" not in result.text


def test_explanation_remains_available_for_a_decision_without_a_case(setup, respx_mock):
    record = setup.assessor.execute({"status": "error", "qa_pairs": []})
    respx_mock.get(_VERIFIER).respond(204)

    result = setup.client.get(_url(record.assessment_id), headers=_ADMIN)

    assert result.status_code == 200
    assert result.json()["verdict"] == "deny"
    assert result.json()["reason_codes"] == ["UPSTREAM_GENERATION_FAILED"]
    assert result.json()["review_case_id"] is None
    assert result.json()["evidence"] is None


def test_authentication_required_before_reading_any_decision(setup, respx_mock):
    record = setup.assessor.execute(_BODY)
    respx_mock.get(_VERIFIER).respond(403)

    anonymous = setup.client.get(_url(record.assessment_id))
    rejected = setup.client.get(_url(record.assessment_id), headers=_ADMIN)

    assert anonymous.status_code == 401
    assert anonymous.headers["www-authenticate"] == "X-Admin-Token"
    assert anonymous.json()["code"] == "AUTHENTICATION_REQUIRED"
    assert rejected.status_code == 403
    assert rejected.json()["code"] == "ADMIN_TOKEN_REJECTED"
    assert rejected.headers["cache-control"] == "no-store"
    assert _SOURCE not in anonymous.text
    assert _SOURCE not in rejected.text


def test_unknown_and_invalid_ids_have_generic_errors(setup, respx_mock):
    respx_mock.get(_VERIFIER).respond(204)
    unknown = setup.client.get(_url(uuid4()), headers=_ADMIN)
    malformed = setup.client.get(_url("synthetic-invalid-id"), headers=_ADMIN)

    assert unknown.status_code == 404
    assert unknown.json()["code"] == "ASSESSMENT_NOT_FOUND"
    assert malformed.status_code == 422
    assert malformed.json()["code"] == "INVALID_REQUEST"
    assert "synthetic-invalid-id" not in malformed.text
    assert malformed.headers["cache-control"] == "no-store"


def test_unavailable_explanation_hides_driver_details(setup, respx_mock):
    respx_mock.get(_VERIFIER).respond(204)
    record = setup.assessor.execute(_BODY)

    def unavailable(_assessment_id):
        raise sqlite3.OperationalError(_PRIVATE_ANSWER)

    setup.client.app.state.decision_explainer = SimpleNamespace(execute=unavailable)
    without_store = TestClient(
        create_app(
            Settings(_env_file=None, admin_verifier_base_url="http://search.test")
        )
    )

    for client in (setup.client, without_store):
        result = client.get(_url(record.assessment_id), headers=_ADMIN)
        assert result.status_code == 503
        assert result.json()["code"] == "EXPLANATION_UNAVAILABLE"
        assert result.headers["cache-control"] == "no-store"
        assert _PRIVATE_ANSWER not in result.text


def _purged(_case_id):
    raise ProtectedContentUnavailableError("Content removed by retention")


# SQLite drops the case row; PostgreSQL keeps it and purges only the content.
@pytest.mark.parametrize("get_case", [lambda _: None, _purged])
def test_removed_case_leaves_decision_and_omits_evidence(setup, respx_mock, get_case):
    respx_mock.get(_VERIFIER).respond(204)
    record = setup.assessor.execute(_BODY)
    setup.client.app.state.decision_explainer = ExplainDecision(
        SimpleNamespace(get=lambda _: record),
        SimpleNamespace(get=get_case),
        _NO_APPLIED,
    )

    result = setup.client.get(_url(record.assessment_id), headers=_ADMIN)

    assert result.status_code == 200
    assert result.json()["review_case_id"] == record.review_case_id
    assert result.json()["evidence"] is None
    assert _SOURCE not in result.text


def test_inconsistent_links_never_expose_a_different_case(setup, respx_mock):
    respx_mock.get(_VERIFIER).respond(204)
    record = setup.assessor.execute(_BODY)
    case = SqliteReviewCaseRepository(setup.settings.database).get(
        record.review_case_id
    )
    for returned_record, returned_case in (
        (replace(record, assessment_id=str(uuid4())), case),
        (record, replace(case, assessment_id=str(uuid4()))),
        (record, replace(case, case_id=str(uuid4()))),
    ):
        setup.client.app.state.decision_explainer = ExplainDecision(
            SimpleNamespace(get=lambda _, value=returned_record: value),
            SimpleNamespace(get=lambda _, value=returned_case: value),
            _NO_APPLIED,
        )
        result = setup.client.get(_url(record.assessment_id), headers=_ADMIN)
        assert result.status_code == 503
        assert result.json()["code"] == "EXPLANATION_UNAVAILABLE"
        assert _SOURCE not in result.text


_ROOT = Path(__file__).resolve().parents[1]
_RECOMMENDER = "http://recommender.test/api/v1/recommend"
_POLICY = _ROOT / "policies/recommender-fairness.draft-1.json"
_CASES = {
    case["id"]: case
    for case in json.loads(
        (_ROOT / "tests/fixtures/recommender-reference.json").read_text(
            encoding="utf-8"
        )
    )["cases"]
}


@pytest.fixture
def recommender(tmp_path):
    settings = Settings(
        _env_file=None,
        database=tmp_path / "decisions.sqlite3",
        admin_verifier_base_url="http://search.test",
        recommender_upstream_base_url="http://recommender.test",
        recommender_hmac_key="k" * 32,
        recommender_policy_path=_POLICY,
    )
    return SimpleNamespace(settings=settings, client=TestClient(create_app(settings)))


def _assessment_ids(database):
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            "SELECT assessment_id FROM assessments ORDER BY created_at"
        ).fetchall()
    return [row[0] for row in rows]


def test_retained_recommendation_explains_policy_applied_rerank_and_ranking(
    recommender, respx_mock
):
    case = _CASES["RR03"]
    upstream = case["upstream_response"]
    respx_mock.post(_RECOMMENDER).respond(200, json=upstream)
    respx_mock.get(_VERIFIER).respond(204)
    assert (
        recommender.client.post(
            "/api/v1/governed/recommender/recommend", json=case["request"]
        ).status_code
        == 202
    )
    (assessment_id,) = _assessment_ids(recommender.settings.database)

    result = TestClient(create_app(recommender.settings)).get(
        _url(assessment_id), headers=_ADMIN
    )

    assert result.status_code == 200
    body = result.json()
    assert body["case_type"] == "recommendation"
    assert body["verdict"] == "suspend"
    assert body["reason_codes"] == ["FAIRNESS_DISABLED"]
    assert body["policy"]["policy_id"] == "recommender-fairness"
    assert body["policy"]["version"] == json.loads(_POLICY.read_bytes())["version"]
    assert set(body["policy"]["parameters"]) == {
        "mode",
        "baseline",
        "max_weight",
        "max_per_institution",
        "min_protected_share",
        "max_relevance_floor",
        "protected_attribute",
        "require_rejection_justification",
    }
    assert body["applied_parameters"] == {
        "fairness_mode": upstream["parameters"]["rerank"]["fairness_mode"],
        "lambda_": upstream["parameters"]["rerank"]["lambda_"],
        "max_per_institution": upstream["parameters"]["rerank"]["max_per_institution"],
        "min_protected_share": upstream["parameters"]["rerank"]["min_protected_share"],
        "relevance_floor": upstream["parameters"]["rerank"]["relevance_floor"],
    }
    profiles = upstream["recommendations"]
    assert body["evidence"]["ranking"][0] == {
        "rank": profiles[0]["rank"],
        "baseline_rank": profiles[0]["baseline_rank"],
        "relevance_norm": profiles[0]["relevance_norm"],
        "institution_novelty": profiles[0]["institution_novelty"],
        "final_score": profiles[0]["final_score"],
        "selection_reason": profiles[0]["selection_reason"],
    }
    assert len(body["evidence"]["ranking"]) == len(profiles)
    for profile in profiles:
        assert profile["author_id"] not in result.text
        assert profile["institution"] not in result.text
        if profile["name"]:
            assert profile["name"] not in result.text


def test_permitted_recommendation_keeps_applied_rerank_without_evidence(
    recommender, respx_mock
):
    case = _CASES["RR01"]
    upstream = case["upstream_response"]
    respx_mock.post(_RECOMMENDER).respond(200, json=upstream)
    respx_mock.get(_VERIFIER).respond(204)
    assert (
        recommender.client.post(
            "/api/v1/governed/recommender/recommend", json=case["request"]
        ).status_code
        == 200
    )
    (assessment_id,) = _assessment_ids(recommender.settings.database)

    body = recommender.client.get(_url(assessment_id), headers=_ADMIN).json()

    assert body["verdict"] == "allow"
    assert body["review_case_id"] is None
    assert body["evidence"] is None
    assert (
        body["applied_parameters"]["lambda_"]
        == upstream["parameters"]["rerank"]["lambda_"]
    )


def test_unrecorded_or_malformed_recommendation_details_fail_closed(
    recommender, respx_mock
):
    respx_mock.post(_RECOMMENDER).respond(200, json=_CASES["RR03"]["upstream_response"])
    respx_mock.get(_VERIFIER).respond(204)
    recommender.client.post(
        "/api/v1/governed/recommender/recommend", json=_CASES["RR03"]["request"]
    )
    (assessment_id,) = _assessment_ids(recommender.settings.database)
    repository = SqliteAssessmentRepository(recommender.settings.database)
    record = repository.get(assessment_id)
    case = SqliteReviewCaseRepository(recommender.settings.database).get(
        record.review_case_id
    )
    unrecorded = ExplainDecision(
        repository, SimpleNamespace(get=lambda _: case), _NO_APPLIED
    ).execute(assessment_id)
    assert unrecorded.applied_parameters is None
    malformed = [
        (replace(case, content=replace(case.content, response_json="[]")), None),
        (
            replace(
                case,
                content=replace(
                    case.content, response_json='{"recommendations":[{"rank":"1"}]}'
                ),
            ),
            None,
        ),
        (case, {"lambda_": [0.5]}),
        (
            replace(case, content=RetainedQaContent((RetainedQaPair("Q", "A"),), ())),
            None,
        ),
    ]
    for returned_case, applied in malformed:
        recommender.client.app.state.decision_explainer = ExplainDecision(
            repository,
            SimpleNamespace(get=lambda _, value=returned_case: value),
            SimpleNamespace(applied_parameters=lambda _, value=applied: value),
        )
        result = recommender.client.get(_url(assessment_id), headers=_ADMIN)
        assert result.status_code == 503
        assert result.json()["code"] == "EXPLANATION_UNAVAILABLE"


def test_stored_rerank_must_be_an_object(tmp_path):
    database = tmp_path / "decisions.sqlite3"
    repository = SqliteAssessmentRepository(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO recommender_audit VALUES (?, ?)",
            ("synthetic", json.dumps({"rerank": [1]})),
        )
        connection.execute(
            "INSERT INTO recommender_audit VALUES (?, ?)",
            ("without-rerank", json.dumps({"status": 200})),
        )

    with pytest.raises(ValueError, match="malformed"):
        repository.applied_parameters("synthetic")
    assert repository.applied_parameters("without-rerank") is None
    assert repository.applied_parameters("unknown") is None


def test_retained_rag_explains_positions_and_sources_without_text(tmp_path, respx_mock):
    policy_path = tmp_path / "rag.json"
    policy_path.write_text(
        json.dumps({"policy_id": "rag-ask-review", "version": "draft-1"}),
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        database=tmp_path / "decisions.sqlite3",
        admin_verifier_base_url="http://search.test",
        rag_upstream_base_url="http://rag.test",
        rag_policy_path=policy_path,
        rag_release_key="synthetic-rag-release-key-material-0001",
    )
    blocks = [
        {"cite_id": "doc-7", "title": "Synthetic first title", "text": "Secret one"},
        {"cite_id": "doc-9", "title": "Synthetic second title", "text": "Secret two"},
    ]
    respx_mock.post("http://rag.test/ask").respond(
        200,
        json={
            "query": "Synthetic private query",
            "answer_text": "Synthetic private answer [2] [5].",
            "blocks": blocks,
            "used_refs_report": "",
            "timing_ms": {"search": 1, "rerank": 1, "generate": 1, "total": 3},
        },
    )
    respx_mock.get(_VERIFIER).respond(204)
    client = TestClient(create_app(settings))
    assert (
        client.post(
            "/api/v1/governed/rag/ask", json={"query": "Synthetic private query"}
        ).status_code
        == 202
    )
    (assessment_id,) = _assessment_ids(settings.database)

    result = TestClient(create_app(settings)).get(_url(assessment_id), headers=_ADMIN)

    assert result.status_code == 200
    body = result.json()
    assert body["case_type"] == "rag"
    assert body["reason_codes"] == ["RAG_CITATION_WITHOUT_BLOCK"]
    assert body["policy"] == {
        "policy_id": "rag-ask-review",
        "version": "draft-1",
        "parameters": {"allow_complete": False},
    }
    assert body["applied_parameters"] is None
    assert body["evidence"] == {
        "cited_positions": [2],
        "unresolved_positions": ["5"],
        "sources": [
            {"position": 1, "cite_id": "doc-7", "title": "Synthetic first title"},
            {"position": 2, "cite_id": "doc-9", "title": "Synthetic second title"},
        ],
    }
    for private in ("Secret one", "Secret two", "Synthetic private"):
        assert private not in result.text
