# Policy Card: search Q&A review, draft-1

| Field | Value |
| --- | --- |
| Policy ID | `search-qa-review` |
| Version | `draft-1` |
| Policy file | `policies/search-qa-review.draft-1.json` |
| Content SHA-256 | `5d812756f4cb09745c1aee26c536da376eb3bce4879da105c4dc4f0081649b28` |
| Status | Draft, on `develop` (PR #14) |
| Governed route | `POST /api/v1/governed/qa/generate` |
| Upstream | `search-service` Q&A generator ([model card](../models/search-qa-generator.md)) |
| Contract | [`search-generate-qa.v1`](../../contracts/search-generate-qa.v1.md) |
| Decision record | ADR 0003, ADR 0004, ADR 0005 |

## Purpose

Keep generated question-answer pairs from reaching the requester until a
supervisor has reviewed them. The policy checks structure and source
identifiers. It does not judge factual accuracy; the supervisor does.

## Parameters

| Parameter | Value | Meaning | Origin |
| --- | --- | --- | --- |
| `expected_pairs` | 3 | Pair count the upstream contract produces | Observed contract of the assistant |
| `allow_complete` | absent (`false`) | A complete, sourced response is still retained for review | Thesis default: review before release |

## Decisions

| Condition | Verdict | Reason code |
| --- | --- | --- |
| Expected pairs with complete source identifiers, `allow_complete` false | Retain (202) | `HUMAN_REVIEW_REQUIRED` |
| Same, in a version with `allow_complete` true | Allow (200) | `COMPLETE_GENERATION_ALLOWED` |
| Fewer pairs than expected | Retain | `PARTIAL_GENERATION` |
| Pairs without a verifiable source identifier | Retain | `SOURCE_EVIDENCE_INCOMPLETE` |
| Upstream error carried in a 200 body | Deny (403) | `UPSTREAM_GENERATION_FAILED` |
| No valid pairs | Deny | `NO_VALID_PAIRS` |
| More pairs than expected | Deny | `UNEXPECTED_PAIR_COUNT` |
| Body outside the contract | Deny | `INVALID_UPSTREAM_RESPONSE` |
| Upstream unavailable, timeout, policy or storage failure | Deny | generic `QA_DENIED` |

## Human oversight

Asynchronous only. A retained case is resolved by the administrator account
through `/api/v1/review-cases` within `GOVERNANCE_REVIEW_WINDOW_MINUTES`
(default 1440). An unresolved case expires and is denied. Modify, reject and
approve-with-risk-code require a justification; every rejection requires one
(thesis tutoring decision of 2026-11-23). Delivered outputs are sampled
afterwards under [`qa-retrospective-sampling.v1`](qa-retrospective-sampling.v1.md).

## Fairness and explanation

Fairness rules do not apply: the case generates text and selects no people.
The supervisor sees the reason codes, the query and the retained pairs with
their source identifiers and the source text sent in the request. The decision explanation contract exposes the policy parameters
and the pair count.

## Records

Each decision stores its ID, time, policy identity and snapshot checksum,
verdict and reason codes. Generated text, source identifiers and the request
context exist only in the protected review case.

## Evaluation

Independent scenarios S-Q01–S-Q22 of the thesis evaluation protocol (frozen
2026-11-30), run locally against synthetic doubles. Staging evaluation is
pending.

## Limits

- Structural checks only; a sourced answer can still be wrong.
- Source identifiers are pooled per response, not attributed to each pair.
- One shared administrator account; individual reviewers are not identified.
- Draft values; no institutional approval.
