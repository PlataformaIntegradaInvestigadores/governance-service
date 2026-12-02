# Policy Card: recommender fairness monitor, reco-monitor-draft-1

| Field | Value |
| --- | --- |
| Policy ID | `recommender-monitor` (file name) |
| Version | `reco-monitor-draft-1` |
| Policy file | `policies/recommender-monitor.draft-1.json` |
| Content SHA-256 | `e4a31cb99ab21b43678a74b8fcf7acdd1bc51181c7028cbdc99070fd34ae4b20` |
| Status | Draft, pending merge (`feature/recommender-fairness-monitor` `20c57e6`, PR #17). Optional: active only when `GOVERNANCE_RECOMMENDER_MONITOR_POLICY_PATH` is set |
| Applies to | Responses allowed under [`reco-draft-3`](recommender-fairness.draft-3.md) with fairness enabled at the required strength |
| Upstream | `ethical-recommender-service` ([model card](../models/ethical-recommender.md)) |

## Purpose

Watch group-level disparity across windows of recommendations and raise the
control level when it persists. The monitor never lowers a per-response
retention or denial.

## Parameters

| Parameter | Value | Meaning | Origin |
| --- | --- | --- | --- |
| `window` | 100 | Eligible responses per window | Author's criterion, 2026-11-13 |
| `min_selected_per_group` | 30 | Below this count per group the window is "not evaluable" | Author's criterion, 2026-11-13 |
| `di_min` | 0.8 | Lowest accepted disparate impact (four-fifths rule) | Approved by the thesis director 2026-11-19 |
| `spd_range` | [−0.1, 0.1] | Accepted statistical parity difference, two-sided | Approved by the thesis director 2026-11-19 |
| `reference` | `pool` | Selection rate measured against the candidates retrieved for each request | Thesis tutoring decision 2026-11-23 |
| `population_share` | 0.1278… | Protected share in the whole population; recorded for a population-based diagnosis, not used with `pool` | Upstream artifacts |
| `escalate_after` | 3 | Consecutive out-of-range windows before mandatory review | Author's criterion, 2026-11-13 |
| `return_after` | 3 | Consecutive in-range windows before returning to the previous level | Same |

## Decisions

| Condition | Effect | Reason code |
| --- | --- | --- |
| Window in range | No change | none |
| Three consecutive out-of-range windows | Escalate to mandatory review; the triggering request is retained | `FAIRNESS_MONITOR_REVIEW` |
| Three consecutive in-range windows after escalation | Return to the previous level; the completing request is still retained | `FAIRNESS_MONITOR_REVIEW` |
| Not enough selections per group | "Not evaluable"; no transition | none |
| Monitor policy or storage unavailable | Deny an otherwise eligible response | `RECOMMENDATION_DENIED` |

Transitions are recorded with the policy version. A policy version change
starts a fresh window and keeps the current control level.

## Evaluation

Scenarios S-R08–S-R11 and a reference implementation with test vectors in
the thesis evaluation protocol.

## Limits

- With a small pool and a quota, over-representation can also leave the SPD
  range and escalate. The thesis reports it separately.
- Disparity measures do not establish causal discrimination.
- Draft values; no institutional approval.
