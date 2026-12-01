# Policy Card: recommender fairness, reco-draft-2 (file draft-1)

| Field | Value |
| --- | --- |
| Policy ID | `recommender-fairness` (file name) |
| Version | `reco-draft-2` |
| Policy file | `policies/recommender-fairness.draft-1.json` |
| Content SHA-256 | `c25e48f9bae37217ba07acfe41284bfaffd1a460b891eb506b5e1d981a97221c` |
| Status | Superseded draft, pending merge (`feature/recommender-fairness-monitor` `20c57e6`, PR #17) |
| Upstream | `ethical-recommender-service` ([model card](../models/ethical-recommender.md)) |
| Superseded by | [`reco-draft-3`](recommender-fairness.draft-3.md) |

## Purpose

First per-response fairness policy of the recommender. Kept so that decisions
recorded under it remain explainable.

## Difference from reco-draft-3

All parameters are equal except `baseline`:

| Parameter | reco-draft-2 | reco-draft-3 |
| --- | --- | --- |
| `baseline` | `retain`: the exact baseline without fairness is retained with `FAIRNESS_DISABLED` | `permit_with_notice`: delivered with `BASELINE_WITHOUT_FAIRNESS` |

The other parameters and their meaning are in the reco-draft-3 card.

## Limits

- The file name (`draft-1`) differs from the version inside it
  (`reco-draft-2`). Decisions record the version inside the file.
- Draft values; no institutional approval.
