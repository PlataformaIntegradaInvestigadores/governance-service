# ADR 0014: Request context and rubric labels in review cases

## Status

Accepted on 2026-12-21 for both stores. Refines ADR 0001 (what a Q&A case
retains) and ADR 0003 (what a resolution records). Builds on ADR 0008,
ADR 0010 and ADR 0013.

## Context

The staging evaluation of 2026-12-15 to 2026-12-21 found three gaps in the
reviewer's evidence:

- A Q&A case keeps the pairs and the source identifiers, but not the query. The
  reviewer cannot judge whether a question is relevant to it (OBS-V6-03).
- When a source is not in the corpus, the reviewer sees only its identifier,
  although the requester sent its text to the generator.
- The review rubric uses closed codes per pair or paragraph. They could only be
  written inside the justification, which is encrypted and purged.

A RAG case already retains its query and block texts (ADR 0009).

## Decision

- A suspended Q&A case also retains the trimmed `query` and, for each source
  the generator reported, the title and text that the request carried
  (`submitted_documents`). Documents that the generator did not report are not
  stored. Allowed and denied requests store none of it.
- The context never affects the verdict. A missing or malformed query or
  document is left out, and the case is still opened.
- The submitted text comes from the requester. The service does not compare it
  with the corpus, so the contract and the panel present it as unverified. The
  generator can read a compressed version of it.
- The context belongs to the protected content: it is sealed with the case,
  covered by its digest and purged with it. It is returned only by the
  supervisor case view, never to the requester, the listing, the explanation or
  the audit events.
- A resolution of a Q&A or RAG case accepts optional `rubric_labels`: a position
  and at least one code (`claim` R, P, N or I; `question` Q1 to Q3, Q&A only;
  `defect` G1 to G4). Positions are unique and refer to the retained pairs or
  paragraphs, not to a correction. Labels that do not fit return 422
  `INVALID_RUBRIC_LABELS` and store nothing.
- Labels do not change any rule. They neither imply an outcome nor replace a
  required justification. They are part of the final resolution, so repeating a
  request with other labels returns 409.
- Migration `0004_rubric_labels` adds the nullable `rubric_labels_json` column.
  Labels hold closed codes and positions without text, so they are not sealed.
  The `review.resolved` event carries the same labels, and `verify-audit`
  compares them.

## Alternatives

- Store the whole request: simpler, but it keeps documents and fields that no
  reviewer needs.
- Add the missing sources to the corpus: it would mix unverified text from
  requesters with curated articles.
- Fetch the text from search-service: it has no record of these sources.
- Seal the labels like the justification: they would disappear with retention,
  and aggregate analysis would need the content key.
- Derive the outcome from the labels: it would automate the human decision.

## Consequences

- Cases and resolutions stored earlier keep their bytes and digests. They show
  a null query, no submitted documents and no labels. Events written earlier
  have no `rubric_labels` field, which `verify-audit` reads as no labels.
- Protected content now includes user queries and source text. The retention
  period and the encryption of ADR 0010 apply; SQLite still stores it in clear
  and stays for synthetic data.
- Deploying needs `python -m app.cli migrate` with the migrator role before the
  service starts. An earlier version refuses a database that has `0004`.
- A client that sends `rubric_labels` needs this version: earlier ones reject
  the unknown field with 422. Deploy the service before the panel.
- The V6 evaluation measured `ce5d8a4`, without these changes.
