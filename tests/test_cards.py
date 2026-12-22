import hashlib
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POLICIES = ROOT / "policies"
POLICY_CARDS = ROOT / "docs" / "cards" / "policies"
MODEL_CARDS = ROOT / "docs" / "cards" / "models"
SYSTEM_CARD = ROOT / "docs" / "cards" / "system" / "governance-service.md"
FIELD = re.compile(r"^\| (?P<name>[^|]+?) \| `(?P<value>[^`]+)`", re.MULTILINE)
LINK = re.compile(r"\]\((?P<target>[^)#]+\.md)\)")


def card_fields(card: Path) -> dict[str, str]:
    text = card.read_text(encoding="utf-8")
    return {match["name"]: match["value"] for match in FIELD.finditer(text)}


def canonical_sha256(policy: Path) -> str:
    content = json.loads(policy.read_text(encoding="utf-8"))
    canonical = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


POLICY_FILES = sorted(POLICIES.glob("*.json"))
CARDS = sorted(POLICY_CARDS.glob("*.md"))


@pytest.mark.parametrize("policy", POLICY_FILES, ids=lambda path: path.name)
def test_every_policy_file_has_a_card_with_its_content_hash(policy: Path) -> None:
    card = POLICY_CARDS / f"{policy.stem}.md"
    assert card.is_file(), f"missing Policy Card for {policy.name}"

    fields = card_fields(card)

    assert fields["Policy file"] == f"policies/{policy.name}"
    assert fields["Content SHA-256"] == canonical_sha256(policy)


@pytest.mark.parametrize("card", CARDS, ids=lambda path: path.name)
def test_every_policy_card_names_its_file_and_links_existing_cards(card: Path) -> None:
    fields = card_fields(card)
    targets = [match["target"] for match in LINK.finditer(card.read_text("utf-8"))]

    assert fields["Policy file"] == f"policies/{card.stem}.json"
    assert re.fullmatch(r"[0-9a-f]{64}", fields["Content SHA-256"])
    assert any(target.startswith("../models/") for target in targets)
    assert all((card.parent / target).resolve().is_file() for target in targets)


def test_system_card_links_every_policy_and_model_card() -> None:
    text = SYSTEM_CARD.read_text(encoding="utf-8")
    linked = {
        (SYSTEM_CARD.parent / match["target"]).resolve()
        for match in LINK.finditer(text)
    }

    assert all(target.is_file() for target in linked)
    assert {*CARDS, *MODEL_CARDS.glob("*.md")} <= linked


def test_card_hash_detects_a_content_change(tmp_path: Path) -> None:
    original = tmp_path / "policy.json"
    original.write_text('{"version": "a", "limit": 1}', encoding="utf-8")
    reformatted = tmp_path / "reformatted.json"
    reformatted.write_text('{\r\n  "limit": 1,\r\n  "version": "a"\r\n}', "utf-8")
    changed = tmp_path / "changed.json"
    changed.write_text('{"version": "a", "limit": 2}', encoding="utf-8")

    assert canonical_sha256(original) == canonical_sha256(reformatted)
    assert canonical_sha256(original) != canonical_sha256(changed)
