# ADR 0012: Recommendations and RAG on the PostgreSQL store

## Status

Accepted on 2026-12-02 for the PostgreSQL store. Builds on ADR 0006, ADR 0008,
ADR 0009 and ADR 0010. Closes the consequence of ADR 0008 that left the
recommender storage to be ported.

## Context

With `GOVERNANCE_DATABASE_URL`, only Q&A and review used PostgreSQL. Governed
recommendations, RAG and decision explanations still required the SQLite file,
so staging could not run every case on the audited store. The recommender also
keeps two records that Q&A does not have: pseudonymized decision evidence
(`recommender_audit`, which holds the applied re-ranking parameters) and the
fairness monitor's observations.

## Decision

- Migration `0003_recommender_audit` adds `recommender_audit` and
  `recommender_monitor_observations`. Both are append-only, with the same
  triggers as the other tables and no `UPDATE`, `DELETE` or `TRUNCATE` grant for
  the runtime role.
- RAG needs no new table. Its policy snapshot keeps the `kind: rag`
  discriminator, and its retained text is sealed in `protected_content` like
  any other review case (ADR 0010).
- `recommender_audit` is not encrypted. It holds HMAC identifiers, counts and
  the applied parameters, not profile content. The row keeps the SHA-256 of
  its canonical JSON, and the `recommendation.audited` event carries the same
  digest, so an edited row is detected on read and in the chain.
- The monitor's sequence is assigned by the service as `max + 1` under the
  writer lock of ADR 0008. The runtime role therefore needs no sequence grant.
  Each observation appends a `recommender_monitor.observed` event with its
  digest and whether it required review.
- The monitor's state transition is shared code (`next_observation`), so SQLite
  and PostgreSQL store the same rows for the same inputs.
- A purged case no longer blocks an explanation: the decision is explained
  without evidence, as when SQLite has no case.

## Alternatives

- Store `recommender_audit` in `protected_content`: retention would erase the
  applied parameters that the explanation must keep. Rejected.
- An identity column for the monitor sequence: needs a sequence grant for the
  runtime role in `centinela-ops`. Rejected, the writer lock already
  serializes inserts.

## Consequences

- `GOVERNANCE_DATABASE_URL` alone now serves Q&A, recommendations, RAG and
  explanations. The SQLite file stays for synthetic local tests.
- Existing databases need `python -m app.cli migrate` before the new version
  starts; the runtime refuses a schema without `0003`.
- The `centinela-ops` grants do not change: default privileges already give
  the runtime role `SELECT` and `INSERT` on new tables.
