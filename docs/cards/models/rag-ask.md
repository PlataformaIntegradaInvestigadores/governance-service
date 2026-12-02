# Model Card: RAG ask

| Field | Value |
| --- | --- |
| Service | `rag-service`, `POST /ask` |
| Revision read | `6a04b09` (`develop`, 2026-11-30), the revision named by contract `rag-ask.v1` |
| Governing policy | [`rag-ask-review.draft-1`](../policies/rag-ask-review.draft-1.md) |
| Owner | `rag-service` has no active maintainer; the contract is taken from its code |

## Model

| Stage | Component (code default) |
| --- | --- |
| Language detection | fastText `lid.176.ftz` |
| Dense retrieval | FAISS inner-product index over sentence embeddings, `intfloat/multilingual-e5-small` unless the index metadata names another model |
| Reranking | Cross-encoder `cross-encoder/ms-marco-MiniLM-L-6-v2`, combined score 0.7 cross-encoder + 0.3 dense |
| Context | Top 6 blocks, up to 7000 input characters and 900 per block |
| Generator | Ollama, default `gemma3:4b`, temperature 0.2, up to 768 new tokens |
| Corpus | Scopus export of Centinela publications (`scopusdata.csv`) |

The deployed values are the environment settings; the evaluation manifest
records them with the corpus version.

## Intended use

Answer a researcher's question with a short text that cites retrieved
publications as `[n]`.

## Out of scope

Authoritative answers without reading the cited sources; questions outside the
corpus; streaming answers while review is required.

## Known risks

- Citations to positions without a retrieved block; the upstream's own report
  drops them silently.
- Prompt truncation can leave a returned block unread by the generator.
- Error bodies can contain exception details; governance discards them.

## Evaluation by governance

Structural correspondence between citations and blocks, then human review.
Twelve synthetic reference cases support the reviewer.

## Limits

No retrieval or answer-quality benchmark of the model is reported here.
