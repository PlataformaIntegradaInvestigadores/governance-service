# Policy Card: RAG ask review, draft-1

| Field | Value |
| --- | --- |
| Policy ID | `rag-ask-review` |
| Version | `draft-1` |
| Policy file | `policies/rag-ask-review.draft-1.json` |
| Content SHA-256 | `493357f6ce708fe4b757c90923371db1b5b0d62cf7904d2896a78ead29dd1b97` |
| Status | Draft, pending merge (`feature/governed-rag-ask` `4effe11`, no PR) |
| Governed route | `POST /api/v1/governed/rag/ask` |
| Upstream | `rag-service` `POST /ask` ([model card](../models/rag-ask.md)) |
| Contract | `rag-ask.v1` (`e53f754`) |

## Purpose

Retain retrieval-augmented answers for human review before release, and mark
citations that do not point to a retrieved block.

## Parameters

| Parameter | Value | Meaning | Origin |
| --- | --- | --- | --- |
| `allow_complete` | `false` | A structurally complete answer is still retained for review | Thesis default: review before release |

## Decisions

From the contract. `[n]` points to `blocks[n - 1]`.

| Condition | Verdict | Reason code |
| --- | --- | --- |
| Invalid or empty generator output | Deny (403) | `UPSTREAM_CONTRACT_INVALID` |
| Answer cites a position without a block | Retain (202) | `RAG_CITATION_WITHOUT_BLOCK` |
| No blocks and no citations | Deny | `RAG_NO_SOURCES` |
| Blocks present, answer without citations | Retain | `RAG_CITATIONS_MISSING` |
| Valid structural correspondence | Retain | `RAG_REVIEW_REQUIRED` |
| Same, in a version with `allow_complete` true | Allow (200) | `RAG_STRUCTURALLY_COMPLETE` |
| `stream: true` | 422 | `RAG_STREAMING_UNSUPPORTED` |

Upstream error bodies are discarded. Governance generates its own
`used_refs_report`.

## Human oversight

Asynchronous, administrator account. A correction must cite only resolvable
positions. Rejecting, modifying or approving with a citation defect requires
a justification. The case keeps the original answer; the correction is stored
separately.

## Fairness and explanation

Fairness rules do not apply. The explanation exposes cited and unresolved
positions and the source titles; the supervisor reads the fragment text in the
protected case.

## Evaluation

Scenarios S-G01–S-G11 and twelve reference cases of the thesis evaluation
protocol, written from the contract.

## Limits

- Structural correspondence only: whether a fragment supports a claim is a
  human judgment.
- The upstream can truncate the prompt, so a returned block may not have been
  read by the generator.
- Draft values; no institutional approval.
