# Document Anonymizer — Specification (draft v0.3)

> Requirements summary. The detailed design is in [design.md](design.md).

## 1. Purpose

Produce **visually identical replicas** of client financial documents (PDF, XLSX, CSV, later DOCX/EML)
in which private identifying data is replaced with consistent fictitious values. The replicas are used
as test input for an internal document-analysis system.

### 1.1 Threat model

- Developers already have access to originals. The goal is **not** to protect data from developers.
- The goal is to ensure that documents developers feed into third-party AI tools (Claude Desktop,
  DeepSeek, ChatGPT, coding assistants, …) contain **no private client data**.
- Consequences:
  - Output must be clean in *every layer an AI tool may read*: visible text, text layer, metadata,
    hidden/invisible text, annotations, form fields, attachments, file names.
  - Vault and originals must never live where AI tools read (code repo, AI-indexed folders).
  - The only external service that sees originals is the OpenAI API under the org's Zero Data
    Retention agreement.
  - Strong anti-re-identification (e.g. perturbing amounts) is **out of scope**.

### 1.2 Non-goals

- Ground-truth translation (no expected-result files exist for originals).

- Changing public information: fund/GP/manager names, custodians, banks, administrators, issuers,
  tickers/ISIN/CUSIP, their public addresses and contact details.
- Changing amounts, quantities, prices, investment names.

## 2. Scope of replacement

| Category | Examples | Default |
|---|---|---|
| Individual investors | names, initials, signatures | **replace** |
| Investing entities (private) | "Smith Family Trust", "JS Holdings LLC" | **replace** (derived from fake surname where applicable) |
| Account / investor IDs | custodian account #, LP investor ID, IBAN, bank acct, masked `****1234` | **replace** (format- & checksum-preserving) |
| Tax / government IDs | SSN, TIN, EIN of private entities, passport | **replace** |
| Private contact data | home address, personal email, phone | **replace** |
| DOB | | **replace** |
| Public entities & their data | fund, GP, administrator, bank, their addresses | keep |
| Investment data | investment names, amounts, units, NAV, dates | keep |
| GP/administrator staff names | "Investor Relations: Jane Doe" | keep |
| Signatures & handwriting | signature images, ink strokes, initials by hand, PDF digital-signature fields | **remove completely** (no replacement) |

Decision is driven by **role + public/private**, not entity type alone: "Smith" in
"Smith Capital Partners IV" (public fund) is kept; "Smith" as an LP is replaced.

## 3. Architecture

```
originals ─▶ Adapter ─▶ Document IR ─▶ Detect ─▶ Resolve ─▶ Policy ─▶ Review ─▶ Rewrite ─▶ Verify ─▶ output
                                         ▲          │                  │
                                         └──── Client Vault ◀──────────┘
                                         ▲
                              Global Public-Entity KB (no PII, shared across clients)
```

### 3.0 Client initialization

A developer may work on several clients. Before any document of a client is processed, the developer
initializes that client's vault by name (`anon init <client>`), then selects it (`anon use <client>`).
Every command runs against exactly one client vault.

### 3.1 Workspace layout (outside the code repo)

```
~/anon-data/                       # configurable; never inside a repo or AI-indexed folder
  clients/<client_id>/
    originals/                     # read-only input
    output/                        # anonymized replicas (the ONLY folder safe for AI tools)
    vault.db                       # encrypted per-client mapping vault
    review/                        # pending review queue state
    reports/                       # per-document anonymization + verification reports
    secret.key                     # per-client HMAC secret for deterministic fakes
  global/
    public_entities.db             # shared allowlist of public entities (no private data)
    templates.db                   # learned per-issuer layout hints (no private data)
```

The code repo ships a `.gitignore` and AI-tool ignore/deny rules for these paths as a backstop.

### 3.2 Document IR

Common span representation produced by every adapter:

```python
class Span(BaseModel):
    doc_id: str
    text: str
    locator: PdfLoc | CellLoc | CsvLoc | ...   # page+bbox+font+char range / sheet+cell+offset / row+col
    style: FontInfo | None                     # font name, size, color, embedded subset glyph coverage
    source: Literal["text", "ocr", "metadata", "annotation", "form", "filename", ...]
```

### 3.3 Adapters / rewriters

| Format | Extraction | Rewrite strategy | Fidelity notes |
|---|---|---|---|
| PDF (text, ~90%) | Own content-stream interpreter on pikepdf (MPL-2.0) | **Primary:** content-stream text substitution (rewrite string operands of `Tj`/`TJ`, keeping font, position, render mode). **Fallback:** true redaction (images/graphics untouched) + re-insert text with same font/size/baseline | Fake values generated within embedded subset glyph coverage and width-matched (§3.7). Text extraction order of output must match original |
| PDF (scanned, ~10%) | Local OCR (Tesseract / ocrmypdf), never sent as images | Inpaint region with sampled background, render fake text in a similar font with matched size/skew/blur/noise; replace any existing invisible OCR text layer too | Visually close, not pixel-exact |
| XLSX | Direct OOXML parsing (sharedStrings, sheet XML, comments, headers/footers, docProps, pivot caches, defined names, sheet names) | **ZIP/XML-level surgery** — do NOT round-trip through openpyxl (it drops charts/images) | Preserve cell types: numeric account numbers stay numeric, leading zeros preserved |
| CSV | stdlib `csv` with dialect sniffing | Byte-level span replacement | Encoding, quoting, line endings unchanged |
| File names | — | Rename using the same map | |

### 3.3.1 Signature & handwriting removal

Signatures are removed, not replaced. The LLM sees text only, so detection is local:

- **Text PDFs:** image XObjects and vector ink paths located near signature cues ("Signature", "Signed",
  "By:", signature lines); PDF signature fields / `/Sig` dictionaries (these embed signer names and
  certificates) are stripped entirely; ink annotations removed.
- **Scanned PDFs:** handwriting regions near the same cues (OCR confidence + stroke heuristics).
- Removal = delete the object (text PDFs) or fill with sampled background (scanned), leaving the
  signature line/label intact.
- Every removal candidate is shown in review until detection is trusted; reviewer can add a region
  manually.

### 3.4 Detection (layered)

1. **Vault match** — known entities/aliases for this client (exact, normalized, fuzzy).
2. **Public KB match** — known public entities → keep.
3. **Deterministic detectors** — regex + checksums: IBAN (mod-97), Luhn, ABA routing, SSN/EIN/TIN
   patterns, email, phone, masked account patterns.
4. **Spreadsheet column classification** — classify each column once from header + samples.
5. **LLM classification** (OpenAI, Structured Outputs) on text chunks with page context and the list of
   already-known entities. Output per span: `type`, `role`, `public|private`, `confidence`, `reason`.
6. **Template hints** — for known issuer layouts (e.g. a given administrator's capital-call notice),
   prior knowledge of which fields hold private data. Reduces LLM calls and review load.

### 3.5 Entity resolution

- Cluster mentions: `John A. Smith` / `SMITH, JOHN` / `J. Smith` / `Mr. Smith` → one entity.
- Normalize identifiers: `1234-5678-90`, `1234567890` (numeric cell), `****7890` → one account.
- Token-level mapping for surnames/given names so derived forms stay consistent:
  `Smith Family Trust` → `Carter Family Trust`; `john.smith@gmail.com` → `daniel.carter@gmail.com`;
  initials `J.S.` → `D.C.`.
- Uncertain merges (possible alias) go to review.

### 3.6 Policy engine

Per-client YAML overriding global defaults:

```yaml
categories:
  person.investor: replace
  person.public_staff: keep
  signature: remove
  entity.investing_private: replace
  account_number: replace
  tax_id: replace
  address.private: replace
  contact.private: replace
  dob: replace
  entity.public: keep
  investment: keep
  amount: keep
  date: keep
thresholds:
  auto_accept: 0.90
  review_below: 0.90
  ignore_below: 0.20
```

Recall over precision: a missed private span is worse than an extra review item.

### 3.7 Fake value generation

- **Deterministic:** `seed = HMAC(client_secret, normalized_original)` → identical fakes across runs,
  and a lost/rebuilt vault reproduces the same mapping.
- **Format-preserving:** same length, character pattern, separators, prefix structure; valid checksums
  (IBAN, Luhn, ABA) so the system under test parses them as real.
- **Masked consistency:** `****7890` renders the fake's last 4.
- **Visual fit (PDF):**
  - Candidate fakes restricted to characters present in the embedded (often subset) font.
  - Choose the candidate whose rendered advance width is closest to the original (±3% target).
  - Residual width difference absorbed with minimal character spacing (`Tc`) / horizontal scaling (`Tz`).
- **Coherence:** city/state/ZIP consistent; plausible culture/gender for names.
- **Collision rules:** fake ≠ any real value in the client corpus; injective mapping.

### 3.8 Human review

- Queue items: below-threshold detections, detector disagreements, possible alias merges,
  policy = `review`, signature/handwriting removal candidates, stamps or logos with private names.
- Local Streamlit app: span shown on rendered page crop / cell neighborhood, with proposed fake.
- Actions: accept, reject, change type/role, mark public (→ global KB), merge/split entities,
  **add missed span** (propagates corpus-wide), promote decision to a rule.
- Decisions persist in the client vault (rules) or global KB (public entities) → review load decreases.

### 3.9 Verification (hard gate)

A document is written to `output/` only if all pass:

1. **Leak scan** — every original private value and its normalized variants from the vault searched in
   all output layers (text, metadata, annotations, forms, attachments, file name). Zero hits.
2. **Re-detection** — detectors re-run on output; any private-looking span that is not a known fake →
   fail / review.
3. **Visual diff (PDF)** — render original and output at 150 dpi; pixels outside replaced bboxes must
   be identical; inside, bbox overflow check.
4. **Structural diff** — text extraction order/page count/sheet structure unchanged apart from
   replacements.

Each document gets a report (replaced / kept / reviewed-by / checks).

### 3.10 Ground-truth translation

Out of scope: there are no expected-result files for originals.

## 4. Mapping vault (per client)

Encrypted SQLite (SQLCipher). Tables:
`entities`, `aliases`, `fakes`, `tokens` (name-token map), `occurrences`, `decisions`/`rules`,
`documents` (hash, status), `audit_log`.

- Strictly one vault per client; no cross-client lookups.
- Document hashing → unchanged documents are not reprocessed.
- Single operator per client: the vault is local to one developer's machine; no sync/locking needed.
- Distribution of output documents (e.g. via Google Drive) is out of scope.

The global public-entity KB starts empty and is built incrementally from review decisions
("mark public").

## 5. OpenAI usage

- Org/project under ZDR; verify eligible endpoints. No Files API, vector stores, assistants, or stored
  responses (`store=false`).
- Send extracted text only, chunked by page with minimal context; spreadsheet columns as header + samples.
- Model configurable; regression set of synthetic documents to evaluate model changes.
- Response caching keyed by chunk hash (local, inside client workspace).

## 6. Development hygiene

- Originals are never opened with AI coding assistants (including the one used to build this tool).
- Development and tests use **synthetic fixtures** generated by the project
  (fake statements, capital-call notices, spreadsheets) that mimic real layouts.
- Repo includes ignore/deny rules for data paths.

## 7. Stack

Python 3.12, uv · Pydantic · pikepdf (MPL-2.0) for PDF parsing and rewriting, pypdfium2 for rendering (phase 4) ·
ocrmypdf/Tesseract · lxml for OOXML · stdlib csv · Faker + custom generators · `openai` SDK ·
SQLCipher/SQLAlchemy · Typer CLI · Streamlit review UI · pytest + image-diff for fidelity tests.

## 8. Phases

1. **Foundation** — workspace, IR, client vault, deterministic fake generators, CLI, synthetic fixtures.
2. **Text PDFs + XLSX + CSV** — extraction, detection (regex + LLM), resolution, content-stream rewrite,
   OOXML rewrite, leak scan. *(covers the bulk of the corpus)*
3. **Review UI** — Streamlit queue, rules, global public KB.
4. **Fidelity hardening** — subset-aware width-matched fakes, visual/structural diff gates.
5. **Scanned PDFs** — local OCR, inpainting, text-layer replacement.
6. **Scale** — template hints, batch processing per client, cost tracking; DOCX/EML adapters.

## 9. Decisions

- One developer per client; output distribution out of scope.
- Fund manager / GP / administrator staff names are kept.
- Signatures and handwriting are removed completely.
- Public-entity list and templates are built incrementally.
- No ground truth to translate.
- Each developer may handle several clients; a client vault is initialized by name before processing.
