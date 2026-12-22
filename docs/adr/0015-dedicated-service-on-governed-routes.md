# 0015. Govern selected routes from a dedicated service

## Status

In effect since the first governed route. Written on 2026-12-22 for AB#213 to
record a decision that the code and the gateway already follow. ADR 0004, 0006
and 0009 define the enforcement for each governed case.

## Context

Three services of other teams return AI-generated or ranked output:
`search-service`, `rag-service` and `ethical-recommender-service`. Their output
needs a policy decision, human review and an audit record before delivery.
Their maintainers keep ownership of the models and code. All services run with
Docker Compose on one host, behind `gateway-service`.

## Decision

Run governance as its own service with its own database. The gateway sends only
the governed routes to it and answers 404 for other spellings of those routes.
The service calls the upstream, evaluates the response, records the decision and
then delivers, retains or denies. Every other route keeps its direct path.

The service depends on the upstream HTTP contracts, versioned under
`docs/contracts/`, and does not read their databases or models.

## Alternatives

- Logic inside the gateway. It holds only nginx configuration, and review cases,
  encryption and an audit store would couple governance to routing.
- A library embedded in each service. It changes the code of every team and lets
  policy versions diverge between services.
- A sidecar per service. It adds deployment units without a benefit on a single
  Docker Compose host.
- Interposing on all traffic. A governance failure would stop the whole
  platform.

## Consequences

- A governance outage denies the governed routes and leaves the others working.
- Governed requests take one more network hop. The staging evaluation of
  2026-12-15 measured only the entry path, not a full assessed request.
- Coverage depends on the gateway configuration. A caller inside the Docker
  network can still reach an upstream directly; the service cannot prevent it.
- A new governed route needs a contract, a policy, an adapter here and a gateway
  change.
- An upstream contract change can turn valid responses into denials until the
  adapter is updated.
