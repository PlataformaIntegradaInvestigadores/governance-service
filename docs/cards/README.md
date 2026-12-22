# Policy, Model and System Cards

Human-readable documentation for every versioned governance policy, every
governed upstream model and the service as a whole (AB#217, AB#218). A card describes what a policy or
model does, who decided its values, how it is evaluated and what it does not
guarantee. A card does not change runtime behavior: the service reads only the
policy files in `policies/`.

## Sources

- Model Cards follow Mitchell et al., "Model Cards for Model Reporting",
  FAT* 2019, pp. 220–229, DOI 10.1145/3287560.3287596: short documents that
  accompany a model and state intended use, evaluation conditions and limits.
- Policy Cards follow the idea in Mavračić, "Policy Cards: Machine-Readable
  Runtime Governance for Autonomous AI Agents", arXiv:2510.24383 (2025,
  preprint): a deployment-layer description of the rules, obligations and
  evidence that apply at runtime. Here the machine-readable part is the policy
  file itself; the card is its documentation.

## Layout

| Path | Content |
| --- | --- |
| `policies/<policy file stem>.md` | One Policy Card per file in `policies/` |
| `models/<model>.md` | One Model Card per governed upstream |
| `system/governance-service.md` | The System Card: cases, people, interactions and limits |

A policy card can exist before its policy file reaches this branch. Cards for
policies developed on other branches carry the source commit and become
checked when the file is merged.

## Card header

Each card starts with a metadata table. The rows `Policy file` and
`Content SHA-256` are machine-checked by `tests/test_cards.py`:

- every `policies/*.json` file has a Policy Card with the same stem;
- the card's `Content SHA-256` equals the SHA-256 of the policy's canonical
  JSON (keys sorted, separators `,` and `:`, UTF-8, no ASCII escaping), so a
  content change without a card update fails the test;
- every Model Card linked from a Policy Card exists;
- the System Card links every Policy Card and Model Card, and its links exist.

The canonical hash ignores formatting and line endings. It documents the file
contents; it is not the snapshot checksum that the service stores with each
decision. YAML policy files (AB#236) are documented by the card of the JSON
file with the same stem until the YAML loader is merged.

## Status vocabulary

- **Draft:** values chosen for the prototype or the thesis evaluation, not an
  approved institutional policy.
- **Pending merge:** the file exists on a feature branch, not on `develop`.

## Updating a card

Change the card in the same pull request as the policy or model it describes.
A new policy version gets a new card; the previous card stays as history.
