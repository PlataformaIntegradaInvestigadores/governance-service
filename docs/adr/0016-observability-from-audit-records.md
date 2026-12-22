# 0016. Observe governance through audit records and defer metrics

## Status

Accepted on 2026-12-22 (AB#213). Service metrics, structured logs and a
dashboard (AB#270, AB#271, AB#272) are deferred to future work.

## Context

The initial design planned Prometheus metrics at `/internal/metrics`, JSON logs,
and a scrape job and dashboard in the `observability` repository to measure the
evaluation indicators. The staging evaluation of 2026-12-15 to 2026-12-21
obtained those indicators from audit records and from latency measured outside
the service. The service has no metrics endpoint and writes no application logs.

## Decision

Use what the service already records:

- PostgreSQL stores each decision, review case, resolution and delivery with its
  UTC time. Their audit events also carry the request trace ID (ADR 0008).
- Error and denial responses return a code and the trace ID, without internal
  detail.
- `GET /health` shows that the process responds. `GET /status` shows which
  governed cases are configured. Neither checks the database or the upstreams.
- `verify-audit`, `checkpoint-audit` and `purge-expired` write a JSON result to
  standard output. `verify-audit` exits with 1 when the chain is broken.
- Latency is measured from a client that compares governed and direct routes.

Add no metrics endpoint, log format or dashboard in this version.

## Alternatives

- Implement the initial design now. It adds a dependency, an internal route to
  protect and a change in another repository, and no current indicator needs it.
- Derive metrics from the audit store with a scheduled job. It would repeat
  queries that the evaluation already runs once per measurement.

## Consequences

- Indicators are computed on demand. There is no live view and no alert when
  denials, pending cases or latency grow.
- Latency by stage (policy, upstream, storage) is unknown; only the total seen by
  the client is measured.
- A failure before the decision is stored leaves no audit event. The client gets
  a trace ID that cannot be looked up in the service.
- Continuous operation with real users needs this decision reviewed. The first
  additions should be denial and error counts, pending cases and latency by
  stage, without protected content in labels or logs.
