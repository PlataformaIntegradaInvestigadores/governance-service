# ADR 0013: Audited records checked against their events

## Status

Accepted on 2026-12-04 for the PostgreSQL store. Refines the threat model of
ADR 0008 (row "Edit of a domain table without its event") and builds on
ADR 0010 and ADR 0012.

## Context

An independent attack run against the PostgreSQL store (2026-12-04) found two
gaps:

- H-I01: a superuser who disables the triggers can change
  `assessments.verdict` and `reason_codes_json`. The chain stays valid because
  no event is touched, and the decision explanation reads the edited row. ADR
  0008 relied on digest checks on read, but the verdict has no digest of its
  own.
- H-I02: a tampered ciphertext in `protected_content` raises
  `ReviewCaseIntegrityError`. The case detail fails closed, but with a generic
  500 and no code.

Every domain row is written in the same transaction as the event that
describes it, and that event already holds the row's key fields, its metadata
and the digests of its content.

## Decision

- `verify-audit` and `checkpoint-audit` verify the chain first. If it is
  valid, they compare each domain record with the event that created it:

  | Event | Record | Fields compared |
  |---|---|---|
  | `policy.registered` | `policies` | key, `sha256` (recomputed from the snapshot) |
  | `assessment.recorded` | `assessments` | key, `created_at`, policy, `policy_sha256`, `verdict`, `reason_codes`, `review_case_id` |
  | `review_case.opened` | `review_cases` | key, `assessment_id`, `created_at`, `content_sha256` |
  | `review.resolved` | `review_resolutions` | key, case, outcome, times, supervisor and digests |
  | `recommendation.audited` | `recommender_audit` | key, `metadata_sha256` (recomputed) |
  | `recommender_monitor.observed` | `recommender_monitor_observations` | sequence, versions, digest of the observation |
  | `qa.delivery.prepared` | `qa_deliveries` | key, `prepared_at`, `response_sha256`, `content_retained` |
  | `qa.sample.created` | `qa_samples` | key, digest of the snapshot |
  | `qa.sample.reviewed` | `qa_sample_reviews` | key, `decision_sha256`, `resolved_at` |

- A record that differs from its event, a record without an event and an event
  without a record each fail the run with exit code 1, the sequence when there
  is one and a fixed message. `checkpoint-audit` writes no checkpoint then.
- The domain layer owns the comparison (`verify_audit`, `AuditedRecord`); the
  PostgreSQL adapter only shapes rows like the event data. Both commands run
  with the read-only audit role.
- `ReviewCaseIntegrityError` maps to 500 `INTEGRITY_CHECK_FAILED`, with
  `trace_id`, `Cache-Control: no-store` and no detail. The decision
  explanation keeps 503 `EXPLANATION_UNAVAILABLE`.

## Threat model after this decision

| Change | Detected by |
|---|---|
| Superuser edits a domain record (for example, a verdict) | `verify-audit`: record differs from its event |
| Superuser deletes a domain record | `verify-audit`: event without record |
| Superuser inserts a domain record | `verify-audit`: record without event |
| Superuser edits the record and its event, then recomputes the chain | Checkpoint mismatch, as in ADR 0008 |
| Superuser alters a ciphertext | 500 `INTEGRITY_CHECK_FAILED` on read |
| Runtime role appends a well-formed event and its records | Not detected (H-I03) |

## Alternatives

- Check each record against its event on every read: detects tampering
  online, but adds a chain read to each request and still needs the offline
  check for deleted records. Rejected; detection stays offline, as in ADR 0008.
- Add a digest of the whole row to every table: needs a migration of every
  table and still misses deleted rows.
- Sign events with a key held outside the database: would address H-I03, but
  adds key management to the service. Out of scope for this thesis; recorded
  as a limit.

## Consequences

- Tampering with a domain record is detected at the next `verify-audit` or
  `checkpoint-audit`, not when the record is read. Between two runs, the
  explanation can show an edited verdict.
- The runtime role can still append well-formed events and records through the
  service code paths (H-I03). The chain proves that history did not change,
  not that each event was legitimate.
- `verify-audit` keeps the key and data of every event in memory while it
  compares. shortcut: the whole index is held at once; stream by event type
  if the chain grows past what the audit job's memory allows.
- A new event type needs its row in `RECORD_KEYS` and in the adapter's
  queries. A type not listed is not compared.
