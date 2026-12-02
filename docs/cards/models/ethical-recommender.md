# Model Card: ethical collaborator recommender

| Field | Value |
| --- | --- |
| Service | `ethical-recommender-service`, `POST /api/v1/recommend` |
| Revision | `d502b65`, contract and artifacts frozen by the service owner until mid-December 2026 (`develop` at `7dd1612` adds only CI changes) |
| Governing policies | [`reco-draft-3`](../policies/recommender-fairness.draft-3.md), [`reco-draft-2`](../policies/recommender-fairness.draft-1.md), [`reco-monitor-draft-1`](../policies/recommender-monitor.draft-1.md) |
| Owner | Recommender service owner (separate thesis) |

## Model

| Stage | Component |
| --- | --- |
| Representation | Author embeddings from `sentence-transformers/all-MiniLM-L6-v2` (reported by `/health`), computed offline from author profiles |
| Candidate pool | Nearest authors to the team; 100 candidates per request in the evaluation setting |
| Rerank | `final_score = λ · relevance_norm + (1 − λ) · institution_novelty`, with an institutional cap and a low-visibility quota |
| Reference configuration (R1) | λ = 0.8, cap 3, quota 0.2, relevance floor 0.5, mode `prefix` |
| Output | Ranked list with `baseline_rank`, `selection_reason`, institution, low-visibility flag and fairness metrics |

`low_visibility` marks authors at or below the first quartile in articles and
in co-authors.

## Intended use

Suggest collaborators for a research team while limiting institutional
concentration and giving visibility to less visible researchers.

## Out of scope

Hiring, funding or evaluation of individuals.

## Known risks

- A configuration with λ = 1.0 and no cap reproduces the affinity-only
  baseline; governance delivers it only with a notice.
- The upstream ignores unknown request keys, so governance audits the applied
  parameters, not the request.
- With the reference configuration, local measurements by the service owner
  retained none of 300 requests per response, while disparity depended on the
  reference (pool or population).

## Evaluation by governance

Per-response rules, window monitoring of disparate impact and statistical
parity difference with the pool as reference, and ten reference cases for the
reviewer. The thesis compares the original and reranked lists for the same
requests.

## Limits

Embedding quality and recommendation relevance are evaluated by the service
owner, not here. Evaluation in the thesis uses synthetic artifacts.
