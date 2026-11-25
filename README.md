# anon — Document Anonymizer

Creates visually identical replicas of client financial documents (PDF, XLSX, CSV) with private investor
data replaced by consistent fictitious values, so they can be used safely with AI tools during testing.

## Documents

| Document | Contents |
| --- | --- |
| [docs/spec.md](docs/spec.md) | Requirements, scope and decisions |
| [docs/design.md](docs/design.md) | Detailed design: CLI, architecture, data model, detection, fakes, rewriters, review, verification, security, roadmap |

## Data safety

Client originals, vaults and work files never live in this repository. They live under the data root
(`~/anon-data` by default). Only a client's `output/` folder is safe to open with AI tools.
