from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from app.domain.qa import InvalidPolicyError, QaPolicy
from app.domain.rag import RagPolicy
from app.infrastructure.policy_files import read_policy_data


class _VersionedPolicyDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    policy_id: str
    version: str
    allow_complete: bool = False


class _PolicyDocument(_VersionedPolicyDocument):
    expected_pairs: int


_Policy = TypeVar("_Policy", QaPolicy, RagPolicy)


def _load_policy(
    path: Path,
    document_type: type[_VersionedPolicyDocument],
    policy_type: type[_Policy],
) -> _Policy:
    payload = read_policy_data(path)
    try:
        document = document_type.model_validate(payload)
        return policy_type(**document.model_dump())
    except (ValidationError, ValueError) as error:
        raise InvalidPolicyError(f"Invalid policy file: {path.name}") from error


class PolicyFileRepository:
    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> QaPolicy:
        return _load_policy(self._path, _PolicyDocument, QaPolicy)


class RagPolicyFileRepository:
    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> RagPolicy:
        return _load_policy(self._path, _VersionedPolicyDocument, RagPolicy)


JsonPolicyRepository = PolicyFileRepository
JsonRagPolicyRepository = RagPolicyFileRepository
