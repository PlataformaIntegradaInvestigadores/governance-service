# ADR 0011: Review case list for the supervision inbox

## Status

Accepted on 2026-12-02. Supersedes the "there is no case list" consequence of
ADR 0003. Case views stay unaudited, as ADR 0003 states.

## Context

The `/admin` review module (centinela-front, AB#251/252) needs an inbox:
supervisors could only open a case by its ID. The front published a proposed
contract in `docs/admin-review.md` and worked against a local stub until the
service offered it. A list must not widen access to protected content.

## Decision

- `GET /api/v1/review-cases/` returns case metadata only: ID, case type,
  creation and expiry times, state, policy ID and version, and reason codes.
  It never returns retained pairs, recommendation lists, RAG blocks, modified
  content, justifications or supervisor identities.
- The route needs the same admin token as the case view (ADR 0005) and answers
  with `Cache-Control: no-store`.
- `status` filters by `pending` (default), `expired`, `approve`, `modify` or
  `reject`. A pending case whose window has closed lists as `expired`, the
  same rule as the case view. `case_type` filters by `qa`, `recommendation`
  or `rag`.
- The case type comes from the stored policy snapshot of the assessment, not
  from the retained content. The PostgreSQL adapter therefore lists without
  opening or decrypting `protected_content`.
- Results are ordered by deadline, which is creation time plus the review
  window, with the case ID as tie-breaker. `limit` is 1 to 100 (default 25).
  The opaque `cursor` encodes the position of the last listed case; a cursor
  that does not decode to a timezone-aware position is a 422
  `INVALID_REQUEST`.

## Alternatives

- Reading each case through the detail use case (what the front stub did):
  it decrypts every retained content to classify it and costs one query per
  case.
- Offset pagination: simpler, but pages shift when cases are resolved while a
  supervisor browses.
- Filtering in SQL: needed at scale, but the state depends on the clock and
  the configured window; kept in the use case while the case count is small.

## Consequences

- The use case filters all stored summaries in memory for each request. The
  code marks this with a `shortcut:` comment; move the filters into the query
  once the store holds more than a few thousand cases.
- Listing requests are not audited, like case views.
- A tampered policy snapshot can mislabel a case type in the list; the case
  view still verifies the snapshot digest before showing content.
