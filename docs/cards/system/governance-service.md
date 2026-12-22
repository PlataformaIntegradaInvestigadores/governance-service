# System Card: governance-service

| Field | Value |
| --- | --- |
| System | `governance-service`, Component E of Centinela V3 |
| Revision read | `ce5d8a4` (`develop`, 2026-12-21) |
| Status | Prototype deployed in staging. Policies are drafts, not approved institutional policies |
| Owner | Component E team |

## Purpose

Decide whether the output of three AI services is delivered, held for human
review or denied, and keep evidence of each decision. The
[README](../../../README.md) shows the architecture and the request sequence.

## Governed cases

| Case | Policy Cards | Model Card |
| --- | --- | --- |
| Q&A | [review](../policies/search-qa-review.draft-1.md), [retrospective sampling](../policies/qa-retrospective-sampling.v1.md) | [Q&A generator](../models/search-qa-generator.md) |
| RAG | [review](../policies/rag-ask-review.draft-1.md) | [RAG ask](../models/rag-ask.md) |
| Recommendations | [fairness, draft 3](../policies/recommender-fairness.draft-3.md), [monitor](../policies/recommender-monitor.draft-1.md); superseded: [draft 1](../policies/recommender-fairness.draft-1.md) | [ethical recommender](../models/ethical-recommender.md) |

## People

- The requester receives the output, a pending review ticket or a denial.
- The administrator sees the retained case, resolves it and reads explanations.
  The platform has one administrator role, so a resolution identifies the role
  and not a person.

## Interactions between components

- The gateway decides which requests reach this service. Governance does not
  cover a route the gateway sends elsewhere.
- `search-service` is a governed upstream and also validates the administrator
  token. If it is down, governed Q&A is denied and no case can be reviewed.
- PostgreSQL holds decisions, cases and audit events. If a write fails, the
  output is not delivered.
- The fairness monitor can only raise the control of a recommendation. It is
  active only when its policy path is configured.

## Data

- Retained content is encrypted with AES-256-GCM and deleted after a
  configurable period, 30 days by default. Audit events keep metadata and
  digests.
- Test cases in this repository use synthetic data.

## Known risks and limits

- Structural checks do not prove that a source supports a statement. That
  judgment belongs to the reviewer.
- A database superuser can disable the append-only triggers. The hash chain
  reveals changes only up to the last external checkpoint.
- Holders of the runtime credentials can append well-formed false events.
- In this revision, a case that expires without a resolution attempt leaves no
  audit event.
- Explanations report rules, parameters and evidence. They do not attribute the
  output to features of the upstream model.

## Evaluation

- Automated tests cover the expected and failure paths of each route.
- The staging evaluation of 2026-12-15 to 2026-12-21 covered Q&A and RAG. No
  valid recommender request was run there, and an AI assistant helped the person
  who resolved the cases.

## Updating this card

Change it in the pull request that adds or removes a governed case, a policy or
an external dependency.
