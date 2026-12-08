# anon

Make visually identical copies of financial documents with the private data swapped for consistent,
realistic fakes.

Give `anon` a client's statements, capital call notices and spreadsheets. It returns copies that look the
same page for page: same fonts, same layout, same amounts, same funds. Investor names, trusts, account
numbers, addresses, emails and signatures are replaced with fictitious values. Copies like these can be
used for testing, demos and AI tools without exposing the people in them.

> **Status: alpha.** Text PDFs, XLSX and CSV work end to end. Scanned PDFs, DOCX and EML are not supported
> yet. The tool has been developed and tested on synthetic documents only. See [TODO.md](TODO.md).

## What it does

- **Replaces only what is private.** Investors, their family members, trusts and holding entities,
  account and investor IDs, tax IDs, bank details, addresses, emails and phone numbers are replaced.
  Fund, GP, manager, administrator and bank names, tickers, ISIN/CUSIP, amounts and dates stay as they are.
  The decision depends on an entity's role, not its type: "Smith" in "Smith Capital Partners IV" is kept,
  and "Smith" as a limited partner is replaced.
- **Keeps fakes consistent.** One original always maps to the same fake, across every document of a client.
  If "Smith" becomes "Carter", then "Smith Family Trust", "J. Smith" and `john.smith@gmail.com` become
  "Carter Family Trust", "D. Carter" and `daniel.carter@gmail.com`.
- **Keeps formats valid.** IBANs keep their country and bank code and get valid check digits, card numbers
  pass Luhn, SSNs come from ranges that are never issued, and masked values like `****7890` follow the fake.
- **Keeps PDFs pixel-faithful.** Text is replaced inside the original content stream. The tool does not
  draw boxes over the old text or regenerate the page. Fakes use only glyphs the embedded font subset can
  draw (or a standard fallback font when none fit), and they are chosen and fitted to the original's
  printed width, so nothing on the line moves.
  Signatures are removed.
- **Cleans every layer.** The visible text, text layer, metadata, annotations, form fields, attachments and
  file names are all rewritten.
- **Verifies before it writes.** A file reaches `output/` only after it passes four gates:

  | Gate | Check |
  | --- | --- |
  | Leak scan | no private value from the vault appears in any layer of the output |
  | Re-detection | everything that looks private in the output is a known fake |
  | Visual diff | rendered pages are identical outside the replaced regions |
  | Structural diff | same pages, text order, sheets and cell types |

- **Keeps a human in the loop.** Uncertain detections go to a review queue: a local Streamlit app or the
  terminal. Reviewer decisions can become client rules or entries in a global list of public entities.

## How it works

```
originals → extract → detect (regex + optional LLM) → resolve entities → review → generate fakes → rewrite → verify → output/
```

Each client has its own workspace and an encrypted vault (SQLCipher). The vault holds the map from original
to fake, and its key and a per-client HMAC secret are stored in the OS keychain. Fakes are seeded from that
secret, so a client's map can be rebuilt reproducibly and can't be guessed without the secret.

The full design is in [docs/design.md](docs/design.md) and the requirements are in [docs/spec.md](docs/spec.md).

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/BigRomanov/anon.git
cd anon
uv sync
```

## Usage

```bash
uv run anon init acme-family-office             # create a client workspace and encrypted vault
uv run anon use acme-family-office              # make it the active client (anon clients lists them)
uv run anon ingest ~/Downloads/acme/*.pdf       # copy originals into the client workspace
uv run anon detect                              # detect and resolve entities (--no-llm for regex only)
uv run anon review                              # open the review app on 127.0.0.1
uv run anon apply                               # rewrite, verify, write passing files to output/
```

Other useful commands:

```bash
uv run anon run                                 # detect, then apply every document that needs no review
uv run anon status                              # document counts per state
uv run anon review list                         # review from the terminal
uv run anon review accept --all                 # accept or reject by id or --entity; see anon review --help
uv run anon review override <doc> visual_diff   # accept a reviewed visual difference for this exact output
uv run anon rules list                          # client rules and the global public-entity list
uv run anon map                                 # inspect the original-to-fake map
uv run anon verify                              # re-run the leak scan on files already in output/
```

### Configuration

| Variable | Purpose |
| --- | --- |
| `ANON_DATA_ROOT` | where client workspaces live (default `~/anon-data`; must be outside any git repository) |
| `OPENAI_API_KEY` | enables the LLM classifier in `anon detect` |
| `ANON_OPENAI_MODEL` | model used by the LLM classifier (default `gpt-5`) |

## Data safety

- Originals, vaults and work files live under the data root, never in this repository. `anon init` refuses
  a data root inside a git repository.
- Only a client's `output/` folder is meant to be shared or opened with AI tools.
- The review app shows original values. Open it in a browser profile without AI extensions.
- With the LLM classifier on, page text (never file bytes or page images) is sent to the OpenAI API. Use
  `--no-llm` if that's not acceptable for your data, or use an account with a zero-data-retention agreement.
- Logs and reports show entity ids and fakes, never original values.

The verification gates catch mistakes, but they don't guarantee anonymization. Review the output before you
share it.

## Development

```bash
uv run pytest                                               # test suite (uses an in-memory keychain)
cd tests && uv run python -m fixtures.synth /tmp/synthetic  # build synthetic sample documents
```

Develop and test with synthetic documents only. Never open real client files with AI tools.

## License

[MIT](LICENSE)
