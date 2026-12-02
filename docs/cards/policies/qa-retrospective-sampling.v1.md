# Policy Card: Q&A retrospective sampling, v1

| Field | Value |
| --- | --- |
| Policy ID | `qa-retrospective-sampling` (file name; the file has no ID field) |
| Version | `1` |
| Policy file | `policies/qa-retrospective-sampling.v1.json` |
| Content SHA-256 | `c11534de6c3c9d97725f045fffbf046a1be97f7aadef9a674690fd28f053e2a4` |
| Status | Draft, on `develop` (PR #14) |
| Applies to | Q&A outputs already delivered under [`search-qa-review`](search-qa-review.draft-1.md) |
| Upstream | `search-service` Q&A generator ([model card](../models/search-qa-generator.md)) |
| Contract | [`qa-samples-v1`](../../contracts/qa-samples-v1.md) |

## Purpose

Post-delivery human review (AB#323). A supervisor examines a sample of
delivered outputs and confirms, flags or corrects them. The review is linked
to the original decision and never modifies it.

## Parameters

| Parameter | Value | Meaning | Origin |
| --- | --- | --- | --- |
| `percent` | 10 | Share of delivered outputs drawn for review | Author's criterion, recorded 2026-11-13 |
| `minimum` | 10 | Lower bound of the sample per run | Same |

The sample is random with a recorded seed, not chosen by hand.

## Human oversight

Administrator account, asynchronous. Results are append-only records linked
to the original assessment.

## Evaluation

Scenario S-Q21 of the thesis evaluation protocol.

## Limits

- Covers Q&A only. The recommender and RAG cases have no retrospective
  sampling policy on this branch.
- A sample finds defects after delivery; it cannot prevent them.
- Draft values; no institutional approval.
