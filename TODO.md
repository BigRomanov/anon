# TODO

Remaining work. The phase plan and exit criteria are in [docs/design.md](docs/design.md) (roadmap section).

## Phase 4 · Fidelity hardening (in progress on `phase4-fidelity`)

- [x] Fix the intermittent `test_xlsx_keeps_chart_and_untouched_parts` failure: a fake name token could equal a
      real name not yet mapped (Williamson → Shepherd while a real "Shepherd Family Trust" existed). Fake tokens
      now avoid every word of every known alias. Entities and documents are processed in insertion order, not by
      clock time and random id.
- [ ] `test_fallback_font_when_subset_cannot_draw_any_fake` failed once and has not reproduced since (400 secrets,
      150 hash seeds, ~25 full-suite runs). If it recurs, keep the full pytest output.
- [ ] A real name in a document ingested later can still equal a fake token mapped earlier. The leak scan
      catches it and the document fails, but nothing remaps the token. Decide whether to remap automatically
      or send it to review.
- [ ] Confirm the exit criterion: visual diff passes on all text-PDF fixtures.
- [ ] Commit the phase 4 work (including `src/anon/render.py`, `tests/fixtures/fidelity.py`, `tests/test_fidelity.py`).
- [ ] Known limitation: pdfium does not carry `Tz` from the page into a Form XObject, so a form that inherits a
      non-default `Tz` can fail the visual diff and go to review. Decide whether to work around it or keep documenting it.

## Phase 5 · Scanned PDFs

- [ ] Local OCR (ocrmypdf/Tesseract).
- [ ] Inpainting of replaced regions.
- [ ] Matched text rendering of fakes on the page image.
- [ ] Replace the OCR text layer.
- [ ] Signature fill.
- [ ] Review action "Draw removal region": mark a signature or stamp area by hand.
- [ ] Exit: zero leaks on scanned fixtures; reviewer accepts visual quality.

## Phase 6 · Scale and new formats

- [ ] Issuer templates (template hints for private fields in known issuer layouts).
- [ ] Batch runs per client.
- [ ] LLM cost tracking.
- [ ] DOCX adapter.
- [ ] EML adapter.
- [ ] Exit: DOCX and EML fixtures pass all gates.

## Open-source release

- [x] Add MIT license.
- [x] Add GitHub remote (`origin`).
- [ ] Merge phase branches into `main` (it currently holds only the spec and design docs).
- [x] Replace the personal email with the GitHub no-reply address in commit history and `pyproject.toml`.
- [ ] Review wording in `docs/spec.md` that refers to the original internal context ("internal document-analysis
      system", "the org's Zero Data Retention agreement").
- [ ] Decide whether to keep `.claude/settings.json` tracked.
- [ ] First push to GitHub.
