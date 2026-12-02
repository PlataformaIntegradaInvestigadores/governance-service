# Policy Card: recommender fairness, reco-draft-3

| Field | Value |
| --- | --- |
| Policy ID | `recommender-fairness` (file name) |
| Version | `reco-draft-3` |
| Policy file | `policies/recommender-fairness.draft-3.json` |
| Content SHA-256 | `9f29514827675d3bfd75b44f15cd1d25dfc6293670c1c8758c25b7cd843f235b` |
| Status | Draft, pending merge (`feature/recommender-fairness-monitor` `20c57e6`, PR #17); default policy of that branch |
| Governed route | `POST /api/v1/governed/recommender/recommend` |
| Upstream | `ethical-recommender-service` `POST /api/v1/recommend` ([model card](../models/ethical-recommender.md)) |
| Contract | `ethical-recommender-recommend.v1` (PR #17) |
| Decision record | ADR 0006, ADR 0007 (PR #17) |
| Previous version | [`reco-draft-2`](recommender-fairness.draft-1.md) |

## Purpose

Check each collaborator recommendation list against per-response fairness
rules before release, and retain lists that do not meet them for human review.
The policy audits the parameters the upstream reports as applied
(`parameters.rerank`), not the request, because the upstream ignores unknown
request keys.

## Parameters

| Parameter | Value | Meaning | Origin |
| --- | --- | --- | --- |
| `lambda` | 0.8 | Highest accepted relevance weight λ in `final_score = λ · relevance + (1 − λ) · institution novelty`. A higher λ weakens fairness | Upstream reference configuration R1 |
| `max_per_institution` | 3 | Institutional cap per list | Approved by the thesis director 2026-11-19 |
| `min_low_visibility_share` | 0.2 | Required share of low-visibility researchers (applied as `min_protected_share`) | Approved by the thesis director 2026-11-19; deficit reported |
| `relevance_floor` | 0.5 | Highest accepted relevance floor; a higher floor can exclude the protected group | Upstream R1 |
| `mode` | `prefix` | Required rerank mode: the quota holds on every prefix of the list | Upstream R1 |
| `baseline` | `permit_with_notice` | The exact unfair baseline (mode `none`, no cap, λ = 1.0) is delivered with a notice and kept out of window monitoring | Thesis director decision 2026-11-19 |
| `protected_attribute` | `low_visibility` | Upstream flag: at or below the first quartile in articles and in co-authors | Upstream `visibility_table` |
| `unknown_institution` | `UNKNOWN` | Institution value treated as missing | Upstream contract |
| `require_rejection_justification` | `true` | Every rejection needs a justification | Thesis tutoring decision |

## Decisions

| Condition | Verdict | Reason code |
| --- | --- | --- |
| Rules met | Allow (200) | none; informational notices in `X-Governance-Notices` |
| Exact baseline without fairness | Allow with notice | `BASELINE_WITHOUT_FAIRNESS` |
| Fairness disabled outside the baseline exception | Retain (202) | `FAIRNESS_DISABLED` |
| Applied parameters weaker than the policy | Retain | `FAIRNESS_WEAKENED` |
| Profiles above the cap at a known institution, not covered by the upstream's reported cap relaxations | Retain | `INSTITUTION_CONCENTRATION` |
| Low-visibility quota not met | Retain | `LOW_VISIBILITY_QUOTA_UNMET` |
| A profile without metadata (no name, institution `UNKNOWN`) | Retain as insufficient data | `PROTECTED_ATTRIBUTE_UNKNOWN` |
| Cap relaxation or quota shortfall reported by the upstream with the reference parameters | Allow with notice | `INSTITUTION_CAP_RELAXED_REPORTED`, `LOW_VISIBILITY_SHORTFALL_REPORTED` |
| Upstream metrics inconsistent with the list | Deny (403) | `UPSTREAM_INCONSISTENT` |
| Body outside the contract | Deny | `UPSTREAM_CONTRACT_INVALID` |
| Unexpected status, timeout or unreachable upstream | Deny | `UPSTREAM_ERROR` |

Denials reach the requester as 403 `RECOMMENDATION_DENIED` with a trace ID;
policy or storage failures also deny. Upstream 404 and 422 keep their status
and body.

## Human oversight

Asynchronous. The case includes a proposed `review_plan`. The administrator
may follow it or choose another outcome or a nonempty subset of ranks with a
justification; the resolution records `proposed_outcome` and
`departed_from_plan`. Released lists keep their original ranks, report the
Jaccard divergence and omit profile names.

## Fairness

Per-response rules above. Window rules (disparate impact and statistical
parity difference) belong to [`reco-monitor-draft-1`](recommender-monitor.draft-1.md).
These measures describe statistical disparity; they do not establish causal
discrimination.

## Explanation

The decision explanation contract exposes the policy parameters, the applied
parameters and, per rank, `baseline_rank`, `relevance_norm`,
`institution_novelty`, `final_score` and `selection_reason`, without names.

## Evaluation

Scenarios S-R01–S-R16 of the thesis evaluation protocol and ten reference
cases, run locally against synthetic doubles. Staging evaluation is pending.

## Limits

- The policy trusts the upstream's reported parameters and metrics, checked
  only for internal consistency.
- The 0.8 disparate-impact reference and the cap and quota values still need
  justification from the literature in the thesis.
- Draft values; no institutional approval.
