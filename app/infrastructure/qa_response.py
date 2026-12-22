from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.application.assess_generation import assess_generation
from app.domain.qa import (
    Assessment,
    GenerationObservation,
    GenerationStatus,
    QaPolicy,
    Verdict,
)
from app.domain.review import RetainedQaContent, RetainedQaPair, SubmittedDocument

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _QaPair(BaseModel):
    model_config = ConfigDict(strict=True)

    question: NonEmptyText
    answer: NonEmptyText


class _SourceDocument(BaseModel):
    model_config = ConfigDict(strict=True)

    article_id: str | int | None = None


class _QaResponse(BaseModel):
    model_config = ConfigDict(strict=True)

    status: NonEmptyText
    qa_pairs: list[_QaPair]
    source_docs: list[_SourceDocument] = Field(default_factory=list)
    error: str | None = None


def assess_qa_response(payload: object, policy: QaPolicy) -> Assessment:
    """Assess caller-supplied evidence without releasing or persisting its content."""
    try:
        response = _QaResponse.model_validate(payload)
        if response.status == "success":
            status = GenerationStatus.SUCCESS
        elif response.status == "partial" or response.status.startswith("partial:"):
            status = GenerationStatus.PARTIAL
        elif response.status == "error" or response.status.startswith("error:"):
            status = GenerationStatus.ERROR
        else:
            raise ValueError("Unknown generation status")
    except (ValidationError, ValueError):
        return Assessment(
            Verdict.DENY,
            policy.policy_id,
            policy.version,
            ("INVALID_UPSTREAM_RESPONSE",),
        )

    observation = GenerationObservation(
        status=status,
        pair_count=len(response.qa_pairs),
        sources_complete=bool(response.source_docs)
        and all(
            source.article_id is not None and str(source.article_id).strip()
            for source in response.source_docs
        ),
        has_error=bool(response.error),
    )
    return assess_generation(observation, policy)


# search-service reads these aliases in this order (`normalize_docs_for_qa`).
_ID_FIELDS = ("scopus_id", "article_id", "doc_id", "id")
_TEXT_FIELDS = ("abstract", "text", "content")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _first(document: dict, fields: tuple[str, ...]) -> object:
    return next((document[name] for name in fields if document.get(name)), None)


def _submitted_documents(
    request: dict, article_ids: tuple[str, ...]
) -> tuple[SubmittedDocument, ...]:
    """The request's text for each reported source; malformed entries are skipped."""
    documents = request.get("documents")
    if documents is None:
        documents = request.get("data")
    found: dict[str, SubmittedDocument] = {}
    for document in documents if isinstance(documents, list) else ():
        if not isinstance(document, dict):
            continue
        article_id = str(_first(document, _ID_FIELDS) or "").strip()
        text = _text(_first(document, _TEXT_FIELDS))
        if article_id in article_ids and text:
            found.setdefault(
                article_id,
                SubmittedDocument(article_id, _text(document.get("title")), text),
            )
    return tuple(found.values())


def retain_qa_content(payload: object, request: object = None) -> RetainedQaContent:
    """Keep only what a reviewer needs: output, sources and the request behind them.

    The request never changes the verdict: unusable context is left out instead of
    failing the assessment.
    """
    response = _QaResponse.model_validate(payload)
    article_ids = tuple(
        str(source.article_id).strip()
        for source in response.source_docs
        if source.article_id is not None and str(source.article_id).strip()
    )
    submitted = request if isinstance(request, dict) else {}
    return RetainedQaContent(
        tuple(RetainedQaPair(pair.question, pair.answer) for pair in response.qa_pairs),
        article_ids,
        _text(submitted.get("query")) or None,
        _submitted_documents(submitted, article_ids),
    )
