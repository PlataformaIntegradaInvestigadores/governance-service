# Model Card: search Q&A generator

| Field | Value |
| --- | --- |
| Service | `search-service`, `LLMSearchViewSet.generate_qa` |
| Revision read | `origin/develop` `dbaba36` (2026-11-30); contract observed at `385c7fb` |
| Internal route | `POST /api-se/v1/llm-search/generate-qa/` |
| Governing policies | [`search-qa-review.draft-1`](../policies/search-qa-review.draft-1.md), [`qa-retrospective-sampling.v1`](../policies/qa-retrospective-sampling.v1.md) |
| Owner | `search-service` maintainers; governance does not change the model |

## Model

| Item | Value |
| --- | --- |
| Generator | Small language model served by Ollama, default `qwen2.5:1.5b` (`OLLAMA_QA_MODEL`) |
| Pipeline | `QAGenerationPipeline`: context compression, then generation of three question-answer pairs, with up to three correction attempts |
| Decoding | Temperature 0.0; up to 200 tokens for compression and 600 for generation |
| Prompt | Spanish instruction to synthesize the supplied documents into exactly three pairs as XML blocks |
| Input | Query and documents chosen by the client |

Values come from the code defaults and `.env.example`. The deployed model is
whatever `OLLAMA_QA_MODEL` names in the environment; the evaluation manifest
records it.

## Intended use

Help a researcher explore search results with three questions and answers
grounded in the documents shown. Not a source of record: every pair must be
checked against its documents.

## Out of scope

Decisions about people, citation-grade summaries, or questions about documents
the client did not supply.

## Known risks

- A small model can state figures or causal claims the documents do not
  support.
- Instructions embedded in a document can steer the output.
- Source identifiers are per response, not per pair.

These risks are why the governing policy retains output for review.

## Evaluation by governance

Structural checks only (pair count, source identifiers, upstream error). Twelve
synthetic reference cases with expected reviewer decisions support the human
review. No accuracy benchmark of the model is reported here.

## Limits

This card documents the model as governance consumes it. Training data and
model-level evaluation belong to the model provider.
