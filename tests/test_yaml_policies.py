import hashlib
import sqlite3
from pathlib import Path

import pytest

from app.application.record_rag_assessment import RecordRagAssessment
from app.core.config import Settings
from app.domain.qa import InvalidPolicyError, PolicyVersionConflictError
from app.infrastructure.fairness_monitor_policy import load_monitor_policy
from app.infrastructure.json_policy_repository import (
    PolicyFileRepository,
    RagPolicyFileRepository,
)
from app.infrastructure.policy_files import load_qa_sampling_policy, read_policy_data
from app.infrastructure.recommender_response import load_recommender_policy
from app.infrastructure.sqlite_assessment_repository import SqliteAssessmentRepository
from app.main import create_qa_assessor

_POLICIES = Path(__file__).resolve().parents[1] / "policies"
_QA_JSON = _POLICIES / "search-qa-review.draft-1.json"
_QA_YAML = _QA_JSON.with_suffix(".yaml")
_SAMPLE_JSON = _POLICIES / "qa-retrospective-sampling.v1.json"
_SAMPLE_YAML = _SAMPLE_JSON.with_suffix(".yaml")
_GENERATED = {
    "status": "success",
    "qa_pairs": [{"question": "Synthetic question", "answer": "Synthetic answer"}],
    "source_docs": [{"article_id": "synthetic-article"}],
}


def test_active_yaml_policy_has_the_same_values_and_hash_as_legacy_json(tmp_path):
    settings = Settings(_env_file=None)
    assert settings.qa_policy_path == _QA_YAML.relative_to(_POLICIES.parent)
    assert (
        PolicyFileRepository(_QA_YAML).load() == PolicyFileRepository(_QA_JSON).load()
    )
    database = tmp_path / "assessments.sqlite3"
    original = create_qa_assessor(_QA_JSON, database).execute(_GENERATED)
    migrated = create_qa_assessor(_QA_YAML, database).execute(_GENERATED)

    with sqlite3.connect(database) as connection:
        policies = connection.execute(
            "SELECT snapshot_json, sha256 FROM policies"
        ).fetchall()

    assert migrated.assessment == original.assessment
    assert len(policies) == 1
    snapshot, digest = policies[0]
    assert digest == hashlib.sha256(snapshot.encode()).hexdigest()
    reopened = SqliteAssessmentRepository(database)
    assert reopened.get(original.assessment_id) == original
    assert reopened.get(migrated.assessment_id) == migrated


def test_conflicting_yaml_version_preserves_existing_decision_after_reopening(tmp_path):
    database = tmp_path / "assessments.sqlite3"
    original = create_qa_assessor(_QA_JSON, database).execute(_GENERATED)
    changed = tmp_path / "changed.yml"
    changed.write_text(
        _QA_YAML.read_text(encoding="utf-8").replace("3", "4"), encoding="utf-8"
    )

    with pytest.raises(PolicyVersionConflictError, match="without a new version"):
        create_qa_assessor(changed, database).execute(_GENERATED)

    assert SqliteAssessmentRepository(database).get(original.assessment_id) == original
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM assessments").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM policies").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM review_cases").fetchone() == (
            1,
        )


@pytest.mark.parametrize(
    "text",
    [
        "policy_id: test\nversion: v1\nversion: v2\nexpected_pairs: 3\n",
        "policy_id: test\nversion: v1\nexpected_pairs: true\n",
        "policy_id: test\nversion: v1\nexpected_pairs: '3'\n",
        "policy_id: &value test\nversion: *value\nexpected_pairs: 3\n",
        "policy_id: !unexpected test\nversion: v1\nexpected_pairs: 3\n",
        "policy_id: test\nversion: v1\nexpected_pairs: 3\n---\nother: 4\n",
        "- invalid root\n",
        "1: non-string key\n",
    ],
)
def test_yaml_rejects_invalid_or_ambiguous_documents(tmp_path, text):
    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(InvalidPolicyError, match="Invalid policy file"):
        PolicyFileRepository(path).load()


def test_sampling_migration_preserves_selection_and_rejects_unquoted_version(tmp_path):
    settings = Settings(_env_file=None)
    assert settings.qa_sampling_policy_path == _SAMPLE_YAML.relative_to(
        _POLICIES.parent
    )
    original = load_qa_sampling_policy(_SAMPLE_JSON)
    migrated = load_qa_sampling_policy(_SAMPLE_YAML)
    population = tuple(f"synthetic-assessment-{item}" for item in range(137))
    assert migrated == original
    assert migrated.select(population, 7) == original.select(population, 7)
    assert len(migrated.select(population, 7)) == 14

    invalid = tmp_path / "sampling.yaml"
    invalid.write_text("version: 1\npercent: 10\nminimum: 10\n", encoding="utf-8")
    with pytest.raises(InvalidPolicyError, match="Invalid sampling policy"):
        load_qa_sampling_policy(invalid)


_ROOT = _POLICIES.parent
_TWINS = (
    "rag-ask-review.draft-1",
    "recommender-fairness.draft-1",
    "recommender-fairness.draft-3",
    "recommender-monitor.draft-1",
)


def _loader(stem):
    if stem.startswith("rag-"):
        return lambda path: RagPolicyFileRepository(path).load()
    if stem.startswith("recommender-monitor"):
        return load_monitor_policy
    return load_recommender_policy


@pytest.mark.parametrize("stem", sorted(_TWINS))
def test_migrated_yaml_policy_loads_the_same_policy_as_its_json_twin(stem):
    load = _loader(stem)

    assert load(_POLICIES / f"{stem}.yaml") == load(_POLICIES / f"{stem}.json")


def test_every_yaml_policy_is_listed_with_its_hash_and_matches_its_json_twin():
    listed = dict(
        reversed(line.split("  "))
        for line in (_POLICIES / "SHA256SUMS.txt").read_text("utf-8").splitlines()
    )
    yaml_files = sorted(_POLICIES.glob("*.yaml"))

    assert sorted(listed) == [path.name for path in yaml_files]
    for path in yaml_files:
        assert listed[path.name] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert read_policy_data(path) == read_policy_data(path.with_suffix(".json"))


def test_default_settings_use_the_yaml_policies():
    settings = Settings(_env_file=None)

    assert settings.recommender_policy_path == Path(
        "policies/recommender-fairness.draft-3.yaml"
    )
    assert settings.rag_policy_path == Path("policies/rag-ask-review.draft-1.yaml")
    assert (_ROOT / "policies/recommender-monitor.draft-1.yaml").is_file()


@pytest.mark.parametrize(
    ("stem", "replacement"),
    [
        ("recommender-fairness.draft-3", ("lambda: 0.8", "lambda: '0.8'")),
        ("recommender-fairness.draft-3", ("mode: prefix", "mode: prefix\nmode: fair")),
        ("recommender-monitor.draft-1", ("window: 100", "window: '100'")),
        ("recommender-monitor.draft-1", ("window: 100", "window: &w 100\nreturn: *w")),
        ("rag-ask-review.draft-1", ("allow_complete: false", "allow_complete: 'no'")),
    ],
)
def test_migrated_loaders_keep_strict_validation_for_yaml(tmp_path, stem, replacement):
    path = tmp_path / f"{stem}.yaml"
    text = (_POLICIES / f"{stem}.yaml").read_text(encoding="utf-8")
    path.write_text(text.replace(*replacement), encoding="utf-8")

    with pytest.raises(ValueError, match=r"validation error|Invalid policy file"):
        _loader(stem)(path)


def test_rag_yaml_and_json_share_one_stored_snapshot(tmp_path):
    database = tmp_path / "assessments.sqlite3"
    records = [
        RecordRagAssessment(
            RagPolicyFileRepository(_POLICIES / f"rag-ask-review.draft-1.{suffix}"),
            SqliteAssessmentRepository(database),
        ).execute(None)
        for suffix in ("json", "yaml")
    ]

    reopened = SqliteAssessmentRepository(database)
    assert [reopened.get(record.assessment_id) for record in records] == records
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM policies").fetchone() == (1,)
