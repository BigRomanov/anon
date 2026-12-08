# Document Anonymizer — Design Document

2026-11-25 · Draft for review · Online version: https://claude.ai/artifact/K9Rzn9NMkpmUX1RM6Mc6yC

## 1. Overview

The anonymizer turns a client's original financial documents into visually identical replicas. Private investor data in the replicas is replaced with fictitious values, consistent across all of that client's documents. It runs locally on a developer's machine, one client vault at a time, and uses the OpenAI API (Zero Data Retention) only to classify text.

### 1.1 Purpose

The replicas are test input for an internal document-analysis system. The closer a replica is to its original, in pixels and in its text layer, the more the test results are worth.

### 1.2 Threat model

- **Protected against:** private client data reaching third-party AI tools (Claude Desktop, DeepSeek, ChatGPT, coding assistants) when developers work with documents.
- **Not protected against:** developers themselves. They already handle originals.
- **Out of scope:** re-identification by a determined attacker, distributing output documents (e.g. via Google Drive), ground-truth translation.
- **Consequence:** output must be clean in every layer an AI tool can read: visible text, text layer, metadata, hidden text, annotations, form fields, attachments, file names.

### 1.3 Scope of replacement

| Category | Examples | Action |
| --- | --- | --- |
| Individual investors | names, initials | Replace |
| Private investing entities | "Smith Family Trust", "JS Holdings LLC" | Replace, derived from the fake name |
| Account and investor IDs | custodian account, LP investor ID, IBAN, masked \*\*\*\*1234 | Replace, format and checksum preserved |
| Tax and government IDs | SSN, TIN, EIN of private entities, passport | Replace |
| Private contact data | home address, personal email, phone | Replace |
| Date of birth |  | Replace |
| Signatures and handwriting | signature images, ink strokes, digital-signature fields | Remove completely |
| Public entities | funds, GPs, managers, administrators, custodians, banks, their staff and addresses | Keep |
| Investment data | investment names, tickers, ISIN, CUSIP, amounts, units, NAV, dates | Keep |

The decision follows the role and whether the item is public, not the entity type. "Smith" inside the public fund "Smith Capital Partners IV" is kept. "Smith" as a limited partner is replaced.

### 1.4 Inputs

| Format | Share | Phase |
| --- | --- | --- |
| Text PDF | about 90% of PDFs | 2 |
| Scanned PDF | about 10% of PDFs | 5 |
| XLSX | — | 2 |
| CSV | — | 2 |
| DOCX, EML | — | 6 |

A client has several hundred documents across several investing entities and many investments.

## 2. Developer workflow and CLI

Every operation runs against exactly one client vault, created with `anon init <client>` before any document is processed. A developer can hold vaults for several clients on one machine and switch between them.

### 2.1 Typical session

1. `anon init acme-family-office` creates the client workspace, an encrypted vault, a per-client secret and a default `policy.yaml`.
2. `anon use acme-family-office` sets the active client. Every command prints the active client first; `--client` overrides it per call.
3. `anon ingest ~/Downloads/acme/*.pdf` copies files into `originals/`, hashes them and registers them in the vault.
4. `anon detect` extracts, detects and resolves entities, then fills the review queue.
5. `anon review` opens the local review app in the browser.
6. `anon apply` rewrites every approved document, runs the verification gates and writes passing files to `output/`.
7. `anon status` shows each document's state and any failed gate.

`anon run` chains detect and apply for documents whose review queue is empty.

### 2.2 Commands

| Command | What it does |
| --- | --- |
| `anon init <client>` | Create workspace, vault, secret, policy |
| `anon clients` | List clients on this machine, marking the active one |
| `anon use <client>` | Set the active client |
| `anon ingest <paths>` | Copy and register originals |
| `anon detect [docs]` | Extract, detect, resolve, queue for review |
| `anon review` | Open the review app (local Streamlit, 127.0.0.1 only) |
| `anon review list` | Print the queue and failed documents |
| `anon review accept\|reject [ids] [--entity E] [--all]` | Accept the proposal, or keep the original |
| `anon review public\|private <entity> [--global]` | Mark an entity public (optionally on the global list) or private |
| `anon review type <entity> <type> [--role R]` | Change type or role; policy and fakes are recomputed |
| `anon review merge <source> <target>` / `split <entity> <alias>` | Join entities, or separate a wrongly merged alias |
| `anon review fake <entity> <value>` | Set a fake by hand, checked for format, checksum, collisions and font fit |
| `anon review add <text> --type T` | Add a missed value; every occurrence in the client's documents is found |
| `anon review override <doc> visual_diff\|structural_diff [--page N]` | Accept a failed visual or structural check for this exact output |
| `anon rules list\|add\|remove` | Client rules and the global public-entity list |
| `anon apply [docs]` | Rewrite, verify, write to output |
| `anon run [docs]` | Detect and apply in one step |
| `anon status` | Document states and gate results |
| `anon verify [docs]` | Re-run verification gates on existing output |
| `anon map show [entity]` | Show the original-to-fake map for this client |

### 2.3 Document states

`ingested` → `detected` → `needs_review` → `approved` → `rewritten` → `verified`, or `failed` at any gate. A failed document goes back to `needs_review` with the reason attached.

A review decision that changes the map (a new alias, a new rule, an entity marked public) marks earlier verified documents as `stale`. `anon apply` re-processes them so all output stays consistent with the current map.

### 2.4 Client isolation

- Each document belongs to exactly one client. If an ingested file's hash already exists in another client's vault, ingest refuses it.
- No command reads two client vaults at once. Only the global public-entity list and templates are shared, and they hold no private data.
- New documents for an existing client reuse its vault, so a returning account number gets the same fake as before.

## 3. Architecture

The pipeline has eight stages around one per-client vault. Only the detection stage talks to OpenAI, and only with extracted text. Every format plugs in through an adapter (read) and a rewriter (write) that share one Document IR, so the stages in between are format-agnostic.

```mermaid
flowchart LR
    originals[/"originals/"/] --> Extract
    subgraph pipeline [" "]
        direction LR
        Extract["Extract<br/>spans + locators"] --> Detect["Detect<br/>regex, rules, LLM"]
        Detect --> Resolve["Resolve<br/>aliases to entities"]
        Resolve --> Policy["Policy<br/>decide per span"]
        Policy --> Review["Review<br/>human decisions"]
        Review --> Generate["Generate fakes<br/>format + width fit"]
        Generate --> Rewrite["Rewrite<br/>edit file in place"]
        Rewrite --> Verify["Verify<br/>leak gate + diffs"]
    end
    Detect <-->|page text only| OpenAI["OpenAI API (ZDR)"]
    Vault[("Client vault<br/>encrypted, one per client")]
    Detect -.- Vault
    Resolve -.- Vault
    Review -.- Vault
    Generate -.- Vault
    Verify -.- Vault
    KB[("Global public-entity list<br/>no private data")]
    Detect -.- KB
    Review -.- KB
    Verify --> output[/"output/: safe for AI tools"/]
```

Dashed lines are reads and writes to the client vault and the global public-entity list.

### 3.1 Stages

| Stage | Input | Output |
| --- | --- | --- |
| Extract | original file | Document IR spans with locators and font info |
| Detect | spans | candidate detections with type, role, public/private, confidence |
| Resolve | detections | entities with aliases, linked to the vault |
| Policy | entities | replace, keep, remove or review per occurrence |
| Review | queued items | human decisions and new rules |
| Generate | approved entities | fake values, fitted to font and width |
| Rewrite | original + replacement plan | candidate output file |
| Verify | candidate output | pass, or fail with reasons |

### 3.2 Package layout

```
anon/
  cli.py                 Typer entry point
  workspace.py           client init, paths, active client
  ir.py                  Span, locators, font info
  adapters/              pdf_text, pdf_scan, xlsx, csv, metadata
  detect/                vault_match, public_kb, regex, validators,
                         columns, llm, signatures
  resolve/               normalize, cluster
  policy/                engine, defaults.yaml
  fakes/                 generators, checksums, fit
  rewrite/               pdf_stream, pdf_overlay, pdf_scan, xlsx_ooxml, csv
  verify/                leak, redetect, visual, structural
  vault/                 models, store, crypto
  kb/                    public_entities, templates
  review/                Streamlit app
tests/
  fixtures/              synthetic document generators
```

### 3.3 Data workspace

All client data lives under a data root outside the code repo, `~/anon-data` by default.

```
~/anon-data/
  clients/<client>/
    originals/       read-only input
    output/          anonymized replicas, the only folder safe for AI tools
    work/            extraction cache, LLM response cache, candidate files
    reports/         per-document report
    vault.db         encrypted vault
    policy.yaml      client overrides
  global/
    public_entities.json   public rules only, shared by all clients
    document_index.json    sha256 -> client, blocks cross-client ingest
  config.toml        data root, active client
```

The vault key and the per-client secret are stored in the macOS Keychain, not on disk.

## 4. Data model

Two structures carry the system (implemented in `src/anon/ir.py` and `src/anon/vault/store.py`): the Document IR, which says where text sits in a file, and the vault, which says what each private value maps to. Both are Pydantic models; the vault persists in encrypted SQLite (SQLCipher).

### 4.1 Document IR

```python
class FontInfo(BaseModel):
    name: str                  # PDF base font, e.g. ABCDEF+Helvetica
    size: float
    color: tuple[float, ...]
    glyphs: set[str]           # characters the embedded subset can render
    widths: dict[str, float]   # advance width per character

class PdfLoc(BaseModel):
    page: int
    bbox: tuple[float, float, float, float]
    stream_ref: int            # content stream object
    op_index: int              # Tj / TJ operator inside the stream
    char_range: tuple[int, int]

class CellLoc(BaseModel):
    part: str                  # xl/worksheets/sheet1.xml, xl/sharedStrings.xml, ...
    sheet: str | None
    cell: str | None           # A1 reference
    char_range: tuple[int, int]
    value_type: Literal["string", "number", "formula", "inline"]

class CsvLoc(BaseModel):
    row: int
    col: int
    byte_range: tuple[int, int]

class Span(BaseModel):
    id: str
    doc_id: str
    text: str
    loc: PdfLoc | CellLoc | CsvLoc | MetaLoc | OcrLoc
    font: FontInfo | None
    source: Literal["text", "ocr", "metadata", "annotation",
                    "form", "attachment", "filename"]
    context: str               # surrounding text sent to detectors
```

### 4.2 Vault tables

| Table | Holds | Key fields |
| --- | --- | --- |
| `entities` | one row per real-world private thing | id, type, role, status (active, public, ignored) |
| `aliases` | every surface form seen | entity_id, surface, normalized, first_seen_doc |
| `tokens` | name parts mapped one to one | original_token, fake_token, kind (given, surname) |
| `fakes` | fake value per entity and per derived form | entity_id, form (full, masked, email, initials), value |
| `occurrences` | where each alias appears | entity_id, doc_id, span locator, action |
| `rules` | reviewer decisions that apply going forward | pattern, scope, action, author, created_at |
| `documents` | registered originals | doc_id, sha256, path, format, state, gate results |
| `audit_log` | every change to the map | timestamp, actor, change |

### 4.3 Entity types

`person`, `investing_entity`, `account_id`, `tax_id`, `address`, `email`, `phone`, `dob`, `signature`. Each has a role (`investor`, `beneficiary`, `public_staff`, ...) and a public or private flag.

The `tokens` table is what keeps derived names consistent. If "Smith" maps to "Carter", then "Smith Family Trust", "J. Smith" and "john.smith@gmail.com" all derive from "Carter".

## 5. Detection and entity resolution

Detectors run cheapest and most certain first, and every detection carries a confidence. The LLM decides role and public versus private, which regex cannot. Results from all layers are merged per span before policy runs.

### 5.1 Detector layers

| Order | Detector | Finds | Confidence |
| --- | --- | --- | --- |
| 1 | Vault match | known aliases of this client, exact, normalized and fuzzy | 0.99 exact, lower for fuzzy |
| 2 | Public KB match | known public entities, marked keep | 0.99 |
| 3 | Rules | reviewer rules ("Meridian" is always a fund) | 0.99 |
| 4 | Regex and validators | IBAN (mod-97), card (Luhn), ABA routing, SSN, EIN, email, phone, masked accounts | 0.95 with valid checksum, 0.6 pattern only |
| 5 | Column classifier | spreadsheet columns by header and samples | per column, from LLM |
| 6 | LLM span classifier | names, entities, addresses, unlabeled IDs, role, public/private | from LLM, calibrated |
| 7 | Template hints | private fields for known issuer layouts (later phase) | from template history |
| 8 | Signature detector | signature images, ink paths, `/Sig` fields | heuristic, always reviewed at first |

### 5.2 LLM classification

- **Unit:** one page of a PDF, or one sheet region of a spreadsheet, with the previous and next page's first lines as context.
- **Prompt carries:** the replace/keep policy in plain words, the client's known private entities (canonical names only), known public entities seen in this document, and the page text with span ids.
- **Response:** Structured Outputs against a fixed JSON schema, one item per detected span.

```json
{
  "spans": [
    {
      "span_id": "p2-s14",
      "text": "John A. Smith",
      "type": "person",
      "role": "investor",
      "is_public": false,
      "same_as": "ent_0007",
      "confidence": 0.93,
      "reason": "Addressee of capital call notice"
    }
  ]
}
```

- **Caching:** responses are cached by hash of the prompt in the client's `work/` folder, so re-runs cost nothing.
- **Spreadsheets:** the column classifier sends the header and up to 10 distinct sample values per column. A column classified as `account_id` with high confidence is replaced in full without per-cell calls.

### 5.3 Merging detections

- Overlapping detections on the same characters are merged; the longest span with the highest confidence wins.
- Disagreement between layers (regex says account number, LLM says reference ID) sends the span to review.
- Recall over precision: anything private-looking that no layer confirmed as public goes to review rather than being dropped.

### 5.4 Entity resolution

- **Normalization:** case, whitespace, punctuation, name order ("SMITH, JOHN" becomes "john smith"), digits-only form for IDs.
- **Clustering:** a new mention joins an entity on exact normalized match, or on fuzzy match plus a compatible type. Initials, honorifics and middle names are handled by name-part matching.
- **Masked IDs:** "\*\*\*\*7890" links to the account whose last four digits match, if exactly one exists in the client vault; otherwise it goes to review.
- **Uncertain merges** (two Smiths, one account number differing by a digit) go to review as merge or split questions.

## 6. Fake value generation

A fake is generated once per entity, stored in the vault, and reused everywhere. It is deterministic, keeps the original's format and checksums, and for PDFs is chosen to fit the original's font and width.

### 6.1 Determinism

- Seed = HMAC-SHA256(client secret, entity type + normalized original).
- The same original always yields the same candidates, so a rebuilt vault reproduces the same map.
- The vault stays the source of truth: once a fake is stored, it is reused even if generator code changes.

### 6.2 Format preservation

| Type | Rule |
| --- | --- |
| Account numbers | same length, same pattern of digits, letters and separators, same prefix where it encodes the institution |
| IBAN | same country and bank code, new account part, valid mod-97 check digits |
| Card numbers | same issuer prefix and length, valid Luhn digit |
| ABA routing | valid checksum; kept if the bank is public and the number is its public routing number |
| SSN, EIN, TIN | same format, from ranges never issued (e.g. SSN area 900–999) |
| Masked forms | rendered from the fake: "\*\*\*\*7890" becomes "\*\*\*\*" + the fake's last four |
| Numeric cells | stay numeric, same number of digits, leading zeros kept where the cell format shows them |
| Dates of birth | random date within plus or minus 2 years, same format |

### 6.3 Names and entities

- Given names and surnames map token by token through the `tokens` table, with the same culture and gender (Faker locales).
- Investing entities are rebuilt from mapped tokens: "Smith Family Trust" becomes "Carter Family Trust", "JS Holdings LLC" becomes "DC Holdings LLC".
- Emails and initials are rebuilt from the fake name, with the original domain kept if it is public (gmail.com) and replaced if it is private.
- Addresses are generated as a coherent set: street, city, state and ZIP that agree with each other, in the same country.

### 6.4 Fitting the PDF font

This is what keeps PDF replicas visually identical.

1. Find which characters the embedded font can really draw. The ToUnicode map is not enough: many producers map all of ASCII but embed only the glyphs they used. The TrueType or CFF program is read with fontTools, and a code counts only if its glyph exists and has an outline.
2. Generate up to 40 candidates from the seed that use only drawable characters and are free in the vault.
3. Measure each candidate with the font's own widths, in every font the value appears in (a name set in bold in one place and regular in another).
4. Pick the candidate with the smallest worst-case width difference. On the synthetic set this is typically under 1 %.
5. Absorb the remaining difference with horizontal scaling (`Tz`, 97 % to 103 %), then character spacing (`Tc`, at most 0.3 pt per character).
6. Anything left over is put back with a kerning adjustment after the fake, so text after it on the same line stays exactly where it was. If the fake is wider than its box and the extra ink touches other text, the visual diff gate catches it.
7. If no candidate can be drawn with the subset at all, the fake is chosen for the fallback font instead (7.2).

The chosen name becomes the entity's fake everywhere; tokens are fitted when first mapped, against every occurrence known by then.

### 6.5 Collision rules

- A fake never equals any real value in the client vault.
- Two originals never share a fake.
- Fake surnames never collide with names of public entities in the KB.

## 7. Format rewriters

Each rewriter edits the original file in place and changes nothing except the planned spans. No format is regenerated from scratch, and no output goes through a library that re-serializes the whole file.

### 7.1 Text PDF: content-stream substitution (primary)

- Locate the `Tj`, `TJ`, `'` or `"` operator that draws the span, through the `PdfLoc` from extraction. The interpreter tracks the full text state (font, `Tc`, `Tw`, `Tz`, `TL`, `Ts`, text and graphics matrices), including the state a Form XObject inherits from where it is drawn.
- Split the operator into segments. Unchanged text keeps its original bytes, kerning and spacing, so it renders exactly as before. Each replaced range becomes its own `TJ`, encoded with the font's own codes (the reverse of the ToUnicode map), fitted as in 6.4, followed by the compensating kerning number. `Tz` and `Tc` are set just for that segment and restored after it.
- `'` and `"` are rewritten as their equivalent `T*` (and `Tw`/`Tc`) followed by the segments.
- Font, position, colour, render mode and the ToUnicode map stay untouched, so the page extracts as before, with the new characters.
- Works for text inside Form XObjects, under rotated or scaled matrices, and on rotated pages.
- The output is saved with a deterministic `/ID`, so the same original and map always give the same bytes. Overrides rely on this.

### 7.2 Text PDF: fallback font

Used when the embedded subset cannot draw any acceptable fake.

- The fake is chosen against the metrics of a standard PDF font (Helvetica, Times or Courier, matched to the original's family and weight), so no font program needs embedding.
- Inside the same text object the segment switches to that font (`Tf`), draws the fitted fake, and switches back. Baseline, size, colour and render mode are unchanged.
- The font is added to the page or form resources with its `/Widths`.
- Every fallback is listed in the document report.
- Characters outside Windows-1252 cannot use the fallback; the document fails with the reason and goes to review.

### 7.3 Other PDF layers

| Layer | Treatment |
| --- | --- |
| Info dictionary and XMP metadata | replace mapped values; clear author, creator and producer if private |
| Annotations and comments | replace text; remove ink annotations |
| Form fields | replace values and regenerate appearance streams |
| Bookmarks, page labels | replace text |
| Embedded files | anonymize recursively if a supported format, otherwise remove |
| Invisible text (render mode 3), hidden layers | treated like visible text |
| Signature fields (`/Sig`) | removed with their certificates |
| Earlier revisions (incremental updates) | dropped: output is always saved as a full rewrite with garbage collection |

### 7.4 Scanned PDF

1. Run OCR locally (ocrmypdf with Tesseract) to get words with bounding boxes.
2. Detect on the OCR text as for text PDFs.
3. For each replaced word, fill its box with the local background (median of a margin ring), then render the fake text.
4. Match the rendering: font picked from a small bundled set by x-height and stroke weight, same size and skew, then blur and noise to match the scan.
5. Replace or regenerate the invisible OCR text layer, if the original has one.
6. Signatures: fill with background; the label and line stay.

Scanned replicas look close to the original but are not pixel-identical.

### 7.5 XLSX: OOXML surgery

The file is unzipped, the XML parts edited with lxml, and re-zipped with the original entry order and compression. openpyxl is not used for writing because it drops charts, images and other parts it does not model.

Parts covered: `sharedStrings.xml` (including rich-text runs), sheet XML (inline strings, numbers, formula literals, headers and footers), `workbook.xml` (sheet names, defined names), comments and threaded comments, pivot cache records, chart caches, drawings and text boxes, `docProps/core.xml` and `app.xml`.

A sheet name that holds a private value is renamed everywhere it is referenced. Legacy `.xls` files are out of scope for now and are rejected at ingest.

### 7.6 CSV

Encoding, byte-order mark, delimiter, quoting and line endings are detected and kept. Replacements are made at byte offsets, so every unchanged byte is identical.

### 7.7 File names

Output files are renamed through the same map: `Smith_1234567890_Q3.pdf` becomes `Carter_4821093756_Q3.pdf`.

### 7.8 Signature removal in text PDFs

Signatures are removed, never replaced. Candidates are image objects and vector ink paths near cues such as "Signature", "Signed" or "By:", plus ink annotations and `/Sig` fields. The image or path is deleted from the content stream; the label and signature line stay, so the page layout is unchanged.

## 8. Human review

A local Streamlit app shows every item the pipeline is not sure about, in context, and records the reviewer's decision in the client vault. Decisions can become rules, so each client needs less review as more of its documents are processed.

### 8.1 What goes to the queue

- Detections with confidence below the threshold (0.90 by default).
- Disagreement between detector layers.
- Possible alias merges or splits.
- Signature and handwriting removal candidates, until detection is trusted.
- Fakes that do not fit the font within tolerance, and spans that fell back to overlay.
- Documents that failed a verification gate, with the reason.
- Items whose policy is set to `review`.

### 8.2 Screen layout

- **Left:** the queue, grouped by entity so one decision clears all occurrences of it.
- **Centre:** the page crop or cell neighbourhood with the span highlighted, and a preview of the replacement rendered in place.
- **Right:** the proposed type, role, public/private flag, fake value and the detector reasons.

### 8.3 Reviewer actions

| Action | Effect |
| --- | --- |
| Accept | apply the proposed action and fake |
| Keep original (reject) | keep the original text at these occurrences; the gates treat it as approved there |
| Change type or role | re-run policy and fake generation for the entity |
| Mark public | keep it everywhere, and optionally add it to the global public-entity list |
| Mark private | replace it everywhere (undo of a wrong public reading) |
| Merge / split | join two entities or separate a wrongly merged alias; split-off occurrences return to review |
| Edit fake | set the fake value by hand; it is checked for format, checksum, collisions and fit |
| Add missed span | type the text the detectors missed; every occurrence in the client's corpus is found and replaced |
| Draw removal region | mark a signature or stamp area by hand (not built yet: planned with the scanned-PDF fill in phase 5) |
| Make rule | turn the decision into a client rule, or a global rule for public entities |

Decisions are per entity. An entity that still has a pending occurrence keeps every new occurrence pending
too, so a confident vault match in a later document never pre-empts the reviewer. Previews of fakes are
computed without writing to the vault, so a value the reviewer then rejects leaves no mapping behind.

Editing a name fake changes the name tokens, so every name sharing those words changes with it (the
person, their trust and their email stay consistent).

The app only listens on 127.0.0.1, has telemetry off and shows original values. It should be opened in a
browser profile without AI extensions, since those can read the page.

### 8.4 Rules

Rules are matched before the LLM runs (detector layer 3). A rule has a pattern (exact text, normalized text or regex), a scope (this client or global) and an action:

- `public`: keep the text everywhere; matching entities become public at once.
- `private`: replace the text everywhere as the given type; documents already detected are rescanned.
- `allow`: the text is not sensitive here (for example "Purchase Price" when Price is an investor's surname). Detections inside it are dropped and the re-detection gate ignores it. Known private values (vault matches) still win, and the leak scan has no override.

Global rules may only mark things public, and only names, organizations and addresses; any rule that replaces private data stays per client. The global list is `global/public_entities.json`.

## 9. Verification gates

A file reaches `output/` only if it passes all four gates; otherwise it stays in `work/` and returns to review with the reason. The leak scan is the gate that protects against AI-tool exposure, so it has no override.

| Gate | Check | Pass condition | Override |
| --- | --- | --- | --- |
| 1. Leak scan | search every layer of the output (text, OCR layer, metadata, annotations, forms, attachments, file name, raw bytes of decompressed streams) for every private alias in the client vault, in original and normalized forms | zero hits | none |
| 2. Re-detection | run regex detectors and the LLM classifier on the output | every private-looking span is a known fake | reviewer, per span |
| 3. Visual diff | render original and output pages at 150 dpi with pdfium | no changed pixels outside the replaced regions (plus 1 pt) and removed signatures (plus 2 pt) | reviewer, per page, for this exact output |
| 4. Structural diff | compare page count, extracted text order, sheet structure, cell types | identical except for replaced values | reviewer, per document |

Gate 1 also searches for digits-only forms of account numbers and for name tokens on their own, so "Smith" left inside a sentence is caught even when "John Smith" was replaced. A token hit inside a span kept as public ("Smith Capital Partners IV") is allowed.

A pixel counts as changed only if it differs by more than 96 (of 255) from every pixel within one pixel of it in the other render. Renderers place glyph origins on a sub-pixel grid, so a value that summed in a different order can shift a glyph's anti-aliasing by a fraction of a pixel; that noise stays below about 70. New or missing ink, or anything moved by more than 0.5 pt, is far above it.

A reviewer override is stored with the SHA-256 of the failed output file. If the map changes, the output changes and the override no longer applies.

Each document gets a JSON report in `reports/<doc_id>.json`: counts of replaced, kept and removed occurrences, the replaced entities with their fakes (never original values), how many items a reviewer decided, the fitting summary (regions, how many were scaled, fallbacks, overflows) and each gate's result.

Known renderer difference: pdfium does not carry `Tz` from the page into a Form XObject, while the PDF specification and other viewers do. The rewriter follows the specification, so a form that inherits a non-default `Tz` can fail the visual diff and go to a reviewer.

## 10. Security and OpenAI usage

Originals leave the machine only as extracted text sent to the OpenAI API under Zero Data Retention. Everything else (files, images, OCR, the vault) stays local, and the data root is kept away from AI tools by layout and by ignore rules.

### 10.1 OpenAI

- The API key belongs to an OpenAI project covered by the organization's ZDR approval. Before go-live, confirm which endpoints that approval covers.
- Calls use the Responses API with `store=false`, or Chat Completions. No Files API, vector stores, assistants, batch uploads or fine-tuning.
- Only text is sent: page text with span ids, spreadsheet headers and samples. Never file bytes or page images.
- The model name is configuration. A fixed regression set of synthetic documents is run before any model change.
- Every request is logged locally (client, document, token count, cost), not its content.

### 10.2 Keeping data away from AI tools

- The data root defaults to `~/anon-data`, outside any repo. `anon init` refuses a data root inside a git repository.
- The code repo ships ignore and deny rules for the data root for common AI tools (`.gitignore`, `.claudeignore`, Claude Code permission deny rules, Cursor ignore), as a backstop.
- Only `output/` is meant for AI tools. Developers are told never to point an AI tool at `originals/`, `work/` or the vault.
- Development of this tool, including with AI coding assistants, uses synthetic fixtures only.

### 10.3 Local protection

- The vault is SQLCipher-encrypted; its key and the per-client HMAC secret live in the macOS Keychain.
- `work/` caches (extraction, LLM responses) contain original text and are deleted by `anon clean` once a client is done.
- Logs and reports never print original values: they show entity ids and fakes.

## 11. Testing, milestones and risks

The tool is built and tested on synthetic documents only. Six phases deliver the bulk of the corpus (text PDFs, XLSX, CSV) by phase 2, with review and fidelity hardening next.

### 11.1 Testing

- **Synthetic fixtures:** generators that produce statements, capital-call notices, distribution notices, K-1-style forms and holdings spreadsheets with fake "original" data. PDFs use subset-embedded TrueType and Type0/CID fonts, TJ kerning arrays, form fields, metadata and signatures; spreadsheets include charts, pivots, comments and numeric account columns.
- **Planted-value tests:** every fixture records its private values, so tests assert the leak gate catches each one and that no public value was changed.
- **Generator properties:** fakes always pass their checksum, keep their pattern and are stable for the same seed.
- **Fidelity tests:** visual diff and structural diff run on every fixture in CI.
- **Detection quality:** a labelled fixture set measures recall and precision per entity type; recall for private types must stay at or above 0.99 before a model or prompt change ships.

### 11.2 Milestones

```mermaid
flowchart TD
    P1["<b>Phase 1 · Foundation</b><br/>Workspace, anon init/use, encrypted vault, deterministic fake generators, synthetic fixtures, CLI<br/><i>Exit: fixtures build; every generator passes checksum and stability tests</i>"]
    P2["<b>Phase 2 · Text PDF, XLSX, CSV</b><br/>Extraction, regex + LLM detection, resolution, PDF/XLSX/CSV rewriters, signature and metadata removal<br/><i>Exit: zero leaks and structural diff pass on all text-PDF, XLSX and CSV fixtures</i>"]
    P3["<b>Phase 3 · Review</b><br/>Streamlit review queue, reviewer actions, client rules, global public-entity list<br/><i>Exit: a full synthetic client processed end to end through review</i>"]
    P4["<b>Phase 4 · Fidelity hardening</b><br/>Subset-aware width fitting, overlay fallback, visual diff gate<br/><i>Exit: visual diff passes on all text-PDF fixtures</i>"]
    PILOT{{"<b>Pilot:</b> first real client, text PDFs and spreadsheets (about 90% of the corpus)"}}
    P5["<b>Phase 5 · Scanned PDFs</b><br/>Local OCR, inpainting, matched text rendering, OCR text layer, signature fill<br/><i>Exit: zero leaks on scanned fixtures; reviewer accepts visual quality</i>"]
    P6["<b>Phase 6 · Scale and new formats</b><br/>Issuer templates, batch runs per client, cost tracking, DOCX and EML adapters<br/><i>Exit: DOCX and EML fixtures pass all gates</i>"]
    P1 --> P2 --> P3 --> P4 --> PILOT --> P5 --> P6
```

Each phase ends when its exit criterion passes on the synthetic fixtures. Real client documents are first processed at the pilot.

### 11.3 Risks

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Unusual PDF encodings (CID fonts without ToUnicode, per-glyph positioning) | substitution fails, overlay shows | fallback overlay; reviewed; fixture coverage for each case |
| LLM misses a private span | leak into output | layered detectors, leak gate on all known aliases, re-detection gate, recall target 0.99 |
| Subset fonts too small to build a fitting name | fake looks off or needs review | larger candidate pool; spacing and scaling adjustments; manual edit |
| Scanned replicas look different from originals | weaker tests on scanned docs | matched font, blur and noise; scans are 10% of the corpus |
| Review load on a new client | slow first client | entity-grouped queue; rules and public list reduce load over time |

### 11.4 Decisions for the reviewer

- [x] PDF library: resolved by avoiding AGPL entirely. Parsing and rewriting use pikepdf (MPL-2.0) with our own content-stream interpreter; rendering for the visual diff will use pypdfium2 (Apache-2.0).
- [ ] Are all developers on macOS? Keychain storage assumes so.
- [ ] Review threshold of 0.90: accept as the starting value?
- [ ] Dates of birth: shift within plus or minus 2 years, or keep year and change day and month?
- [ ] Personal email domains: keep public domains (gmail.com) and replace private ones?
- [ ] Legacy `.xls` files rejected at ingest: acceptable, or convert them first?
- [ ] Scanned replicas close but not pixel-identical: acceptable?
