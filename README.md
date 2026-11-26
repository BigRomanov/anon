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

## Development

```bash
uv sync                                         # install dependencies
uv run pytest                                   # run the test suite (uses an in-memory keychain)
uv run anon init acme-family-office             # create a client workspace and encrypted vault
uv run anon clients                             # list clients; * marks the active one
uv run anon use acme-family-office              # switch the active client
uv run anon ingest ~/Downloads/acme/*.pdf       # copy originals into the client workspace
uv run anon detect                              # detect and resolve entities (needs OPENAI_API_KEY, or --no-llm)
uv run anon review                              # list items that need a decision
uv run anon review accept --all                 # or accept/reject individual ids
uv run anon apply                               # rewrite, verify, write passing files to output/
uv run anon run                                 # detect + apply in one step
cd tests && uv run python -m fixtures.synth /tmp/synthetic   # build synthetic sample documents
```

Develop and test only with synthetic documents. Never open real client files with AI tools.
