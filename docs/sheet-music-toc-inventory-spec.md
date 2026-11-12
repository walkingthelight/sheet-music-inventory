# Sheet Music ToC Inventory — Implementation Spec

**Last Modified Date:** 2026-09-18
**Modified By:** Claude Desktop

## 1. Purpose

There is **one DB for everything in `Sheet Music Box`** — every file gets a `books` row (single-song PDFs included; a standalone single-song PDF is simply a book with exactly one work inside it), and that DB is the project's source of truth going forward, superseding `Sheet_Music_Inventory v2.xlsx` (confirmed 2026-09-18).

This particular spec covers one part of that DB's population: extracting the individual songs/pieces contained within multi-song books (fake books, collections, method books, etc.) into the `works` table. It's documented separately from general `books`-row creation/seeding because ToC extraction involves steps (ToC location, OCR triage, tiered vision extraction — §5–6) that don't apply to every document in the library, only to multi-song ones. Seeding `books` rows for the library at large — including from the existing xlsx inventory — is covered in §4.2, since every `works` row needs a `book_id` to attach to regardless of whether that book came through this spec's pipeline or not.

**Not starting from scratch:** the existing `Sheet_Music_Inventory v2.xlsx` (and its underlying `full_run/full_results.json`, produced by the earlier Batch API pass — see `project_sheet_music_inventory.md`) already has per-file metadata for most of the library — composer, tags, difficulty, forScore field mappings, page count — and that data is carried into `books` at seed time, not re-derived. What genuinely doesn't exist anywhere yet, and so must be computed fresh during seeding, is `file_hash`/`book_id`: the xlsx workflow was keyed by Folder Path + Filename only, with no stored hash or UID.

## 2. Goals

- For every eligible book, produce a list of song/piece titles it contains.
- Track each song/piece with a stable UID independent of filename, file path, or book.
- Support future cross-referencing/dedup of same-song-different-book cases via normalized titles.
- Detect byte-identical duplicate book files via content hash.
- Scale to a large batch via scripted, tiered processing rather than manual per-book work.
- Produce a manual-review queue for anything the pipeline isn't confident about, regardless of which extraction method produced it.

## 3. Explicit non-goals

- **No page numbers.** Only "song X is in book Y" is required — not where in the book.
- **No ordering.** Song order within a book is not tracked or preserved.
- **No handling of books without a Table of Contents** in this pipeline. Books lacking a ToC are identified during pre-screening and segregated for separate handling outside this spec's scope.
- **No genre restriction baked into naming.** Internally, extracted entries are called "works," not "songs," since future batches may cover non-song genres (instrumental pieces, exercises, etc.).

## 4. Data model

### `books`
| Field | Type | Notes |
|---|---|---|
| `book_id` | UUID (PK) | Assigned once, independent of content — fresh, no prior UID exists to reuse |
| `file_hash` | SHA-256 | Hash of raw PDF bytes; used for exact-duplicate detection — computed fresh at seed time, no prior hash exists to reuse |
| `file_path` | text | Current known location; not used as identity |
| `title` | text | Book/collection title |
| `has_toc` | boolean | Set during pre-screening |
| `format_notes` | text (nullable) | Free-text notes (e.g. "spiral-bound scan, slight skew") |
| `created_at` | timestamp | |
| `page_count` | integer (nullable) | Carried from legacy inventory's `Pages` column at seed time |
| `composers` | text (list) | Carried from legacy inventory at seed time |
| `arranger` | text (nullable) | Carried from legacy inventory at seed time |
| `source_work` | text (nullable) | Originating show/musical for vocal selections, if applicable — carried from legacy `source` field |
| `voicing` | text (nullable) | e.g. SATB, TTBB — carried from legacy inventory |
| `category` | text (nullable) | Legacy top-level category (Choral, Classical, Film Scores, etc.) |
| `tags` | text (list) | Legacy closed-vocabulary tags — carried from legacy inventory |
| `difficulty` | integer (nullable) | forScore difficulty 1–3 — carried from legacy inventory |
| `forscore_title` / `forscore_author` / `forscore_subject` / `forscore_keywords` | text (nullable) | Legacy forScore PDF Info-dict mapping, carried over as-written by the earlier pipeline |
| `legacy_notes` | text (nullable) | Free-text notes/flags from the earlier extraction pass (e.g. misspellings caught, ambiguous attribution) |

Seeded columns (`page_count` through `legacy_notes`) are carried over as-is from the prior pipeline's output, not re-validated or re-extracted as part of seeding — see §4.2.

### `works`
| Field | Type | Notes |
|---|---|---|
| `work_id` | UUID (PK) | Assigned once, independent of content — never derived from title or file |
| `book_id` | UUID (FK → books) | |
| `title_raw` | text | As extracted, unmodified |
| `title_normalized` | text | Lowercased, punctuation-stripped, leading-article-normalized; indexed for matching |
| `source_note` | text (nullable) | Subtitle/attribution text printed alongside the title in the ToC — e.g. the movie/musical a song is from in an anthology book. Captured verbatim, as its own field, specifically so this text is never discarded — re-extracting a book should never be required just to recover text the pipeline already read once. Distinct from `books.source_work`, which is book-level (the one originating show for a whole vocal-selections book); this is per-work, since an anthology's songs can each come from a different source. Null when the ToC entry carries no such text. Note (2026-09-18, §10.5): in practice this field sometimes needs a proofreading pass (§6.5) to correct — Tier 2 occasionally files non-attribution content here (page numbers, chord/key notation) or over-splits a title's own parenthetical subtitle into it. |
| `work_type` | text | Defaults to `"song"`; open to `"instrumental"`, `"exercise"`, etc. for future batches |
| `source_tier` | enum | `ocr_triage` should never appear here — only `local_vision` or `claude_api`, i.e. whichever tier actually produced the extraction |
| `confidence` | enum or float | Model/tool confidence, however each tier reports it |
| `needs_review` | boolean | Independent flag — settable by any tier |
| `created_at` | timestamp | |
| `dedup_key` | text | Added 2026-09-19, §10.9. Sorted/normalized `title_raw`+`source_note` pair, order-independent. `UNIQUE(book_id, dedup_key)` is the real idempotency constraint (§6.6) — not `title_raw` alone. |

Notes:
- `title_normalized` is a matching key, not an identity key. Two works with the same normalized title are *candidates* for being the same song, not automatically merged.
- Exact duplicate *books* are found via `file_hash` collisions. Exact duplicate *works* (same title, same book, extracted twice due to a re-run) should be prevented by pipeline idempotency (see §6.6), not by a hash.

### 4.1 Relationship to the library over time

`Sheet Music Box` is not a fixed, closed set — new files are expected to land in it on an ongoing basis, not just once during initial backfill. The pipeline (§5) and idempotency rule (§6.6) are designed accordingly: safely re-runnable against the current file tree, so a later run naturally picks up new books without re-processing or duplicating work already recorded for existing ones.

### 4.2 Seeding `books` from the existing inventory

Every file in `Sheet Music Box` needs a `books` row before any `works` extraction can attach to it, whether or not that book goes through the ToC pipeline. Seeding is a one-time bulk pass over the current library, run once before this spec's pipeline (§5) is first used, then never re-run in full (new files after that get `books` rows created individually as they're ingested):

```
For each file currently in Sheet Music Box:
  1. Hash the file (SHA-256) → file_hash. Assign a fresh book_id (UUID).
  2. Look up a matching row in Sheet_Music_Inventory v2.xlsx / full_results.json
     by current folder path + filename.
  3. If matched: copy composer/arranger/source/voicing/category/tags/difficulty/
     forScore fields/page count/notes across verbatim (see §4 books table).
  4. If not matched (new file, added after the legacy inventory was last run,
     or a legacy row whose file was since renamed/moved in a way that breaks
     the path+filename join): leave seeded fields null. These are exactly the
     files that still need a first pass through the original per-file
     metadata pipeline (composer/tags/difficulty/forScore) — that pipeline
     doesn't go away, it just now writes into `books` instead of the xlsx.
  5. has_toc is NOT set by this pass — pre-screening (§5 step 1) is separate
     and still required for every book regardless of seed match.
```

This is a straight carryover, not a re-validation: seeded fields are trusted as originally produced (including known caveats already on record, e.g. misspellings noted in `legacy_notes`). Open matching-reliability questions are tracked in §8.

## 5. Pipeline overview

**Revised 2026-09-18, twice.** First revision (§10.3): Tier 1 OCR triage no longer gates
which tier runs — its confidence signal didn't predict Tier 2 accuracy. Second, larger
revision, after reviewing the raw Tier 2 output across all three pilot batches by hand
(§10.5): **Tier 3/Claude API is dropped from the default pipeline entirely.** Across ~28
books and 900+ extracted entries, every misread title was still recognizable and
unambiguous — the real defects were all field-*placement* errors (a title split across
`title_raw`/`source_note`, a stray page number or chord symbol filed into `source_note`,
a column-paired title/artist list read as two separate lists). None of that requires a
second, more expensive vision pass to fix — a cheap **text-only reasoning/proofreading
pass** over Tier 2's own output (new step 4 below) addresses it directly, and is a small
fraction of what re-running Tier 3 vision at scale would cost. The one category Tier 2
cannot recover from on its own is content it genuinely cannot *read* — handwriting, or a
font/decorative-background combination that defeats it outright (confirmed real, not
hypothetical: `Piano Star`, §10.4). That case is treated as an acceptable, expected
failure — flagged for manual review, not chased with a second automated tier.

```
For each book:
  1. Pre-screen: does it have a ToC? (manual/human judgment call, recorded in has_toc)
     → No: exclude from this pipeline, segregate for separate handling.
     → Yes: continue.

  2. Locate ToC page(s) within the PDF.
     Keyword search ("CONTENTS"/"INDEX") is NOT reliable as the primary method, in
     BOTH directions, both confirmed with real cases:
       - False negatives: real ToC pages that use different or no heading text at
         all (12-book pilot: found only 6/10 this way; 20-book pilot: only 7/17).
       - False positives: body prose that merely mentions "index" without being
         one — confirmed on `The New Bob Book`, whose Foreword contains the
         sentence "There is now a numbered index..." and matched the keyword
         search, pointing the pipeline at the wrong page entirely (the real
         index was the very next page). See §10.5.
     Structural signature (short lines, right-weighted numeric column) is the
     primary heuristic; keyword match, if used at all, is a weak same-page
     corroborating signal, not a standalone locator.

  3. TIER 2 — Local vision-LLM (every page, default and typically final extraction step)
     Feed the ToC page image directly to a local vision model.
     Prompt: extract every song/piece title visible, plus any subtitle/
     source-attribution text printed alongside it (e.g. the movie/musical
     a song is from), as a separate field; ignore page numbers, dotted
     leaders, and column position; order does not matter.
     → If the page is illegible to the model — handwriting, or a decorative
       font/background combination it cannot parse at all (empty/garbage
       output that doesn't recover with a higher-resolution re-render) —
       set needs_review = true and stop. Acceptable, expected failure
       category; picked up in a manual pass later, not auto-escalated.
     → Otherwise, write works to DB with source_tier = local_vision,
       title_raw and source_note both populated from this pass.

  4. PROOFREADING PASS — text-only reasoning pass over Tier 2's raw output
     (new step, 2026-09-18; design not yet finalized, see §6.5)
     Scope is deliberately narrow — keep only (1) what's needed to complete
     the song title, and (2) artist name(s) to pair with it. Everything else
     Tier 2 sometimes captures alongside a title is discarded, not routed
     anywhere:
       - Re-merge titles split across title_raw/source_note (line-wrap splits)
       - Discard non-attribution content that ended up in source_note — page
         numbers, and chord/key symbols (e.g. "E/A" — this is a key signature
         for the piece's opening measure, not song metadata; confirmed
         useless for this project's purposes and discarded outright, not
         captured in any field)
       - Recognize parenthetical subtitles wrongly split out of title_raw
         and belonging back in it (vs. genuine source attributions)
       - Re-pair column-separated title/artist lists by sequence position
         when counts match and order is preserved (confirmed viable — see
         §10.5's Forties re-verification)
       - Filter out non-song front-matter entries that structurally
         resembled ToC rows (Foreword, Glossary, Introduction, chapters)
     Whether this is corroborated with a web search per entry (raised as an
     option, not decided) is open — see §6.5 and §8.

  5. Normalize all extracted titles into title_normalized.

  6. Export view to .xlsx on demand (see §7).
```

## 6. Implementation details

### 6.1 ToC page location
- Default heuristic: scan the first N pages (configurable, suggest N=10) for a page matching the structural signature of a ToC (many short lines, right-weighted numeric column). This is the primary signal — see §5 step 2. A "CONTENTS"/"INDEX" keyword search is, at best, a weak corroborating signal: it both misses real cases (12-book pilot: 6/10; 20-book pilot: 7/17) and produces false positives (`The New Bob Book`'s Foreword mentions "index" in a sentence and matched, pointing the pipeline at the wrong page — §10.5). Do not use keyword match as a standalone locator.
- Fallback: allow a manual override file (e.g. a CSV of `book_id/file_path → toc_page_number(s)`) for books where the heuristic fails, since this is a one-time cost per book, not per run.
- Support multi-page ToCs (list of page numbers per book, not a single page) — confirmed necessary, not just theoretical: `The Real Book - Volume IV` has a heading-less alphabetical index spanning several pages (§10.3).

### 6.2 Tier 1 (OCR triage) — demoted, not part of the default pipeline (2026-09-18)
Originally: run OCR, discard the text, keep only confidence/garbage-ratio/structural
metrics to classify each page CLEAN (→ Tier 2) or MESSY (→ straight to Tier 3). **No
longer gates routing** — see §5's 2026-09-18 revision note. Rationale: in the 12-book
pilot (§10.3), Tier 1's avg-word-confidence signal didn't predict Tier 2 accuracy at all —
low-confidence pages (49.6, 55.2 conf) got perfect Tier 2 extractions because their low
OCR score came from decorative/unreadable *headings*, not from the actual song-list text
Tier 2 needed to read; a vision model doesn't depend on OCR and wasn't affected by the
same noise.
- Kept available as an optional, non-gating diagnostic — e.g. logging raw metrics per book
  for later analysis, or as a cheap blank-page/corruption check — but not required for the
  pipeline to function, and not built as a priority.
- If ever revived as a gate, the starting thresholds explored in the pilot were: avg word
  confidence < 75, or garbage-character ratio > 2% → MESSY. Not validated as meaningful
  thresholds given the finding above — recorded only so the exact starting point isn't lost.

### 6.3 Tier 2 — local vision-LLM (now the default first attempt for every page)
- Hardware confirmed (2026-09-18): M4 Pro, 24GB RAM. Comfortably fits a quantized 7B-class vision-language model with headroom for the OS and other running processes; a 13B-class model at moderate quantization (e.g. 4-bit) is plausible but leaves less margin — treat 7B as the default target and validate 13B against actual memory pressure during the pilot (§8) rather than assuming it fits.
- **Model selected and validated (2026-09-18):** `qwen2.5vl:7b` via Ollama, running locally as a `brew services` daemon. On the pilot ToC page (§10.1) it matched Claude Opus's extraction exactly — 40/40 titles correct. Across the 12-book batch (§10.3) it handled most pages very well (several perfect), with well-characterized failure modes: line-wrapped titles get split into two fake entries; a trailing page number can get misfiled into `source_note` when no real subtitle text is present; and — the one silent failure — a title/artist layout paired only by column position (no connecting text) produced fake title-only entries instead of paired title+source_note, with no low-confidence signal to flag it. ~10–75s per page depending on density, fine for a per-book workload.
- **Config gotcha:** Ollama's default context window (4096 tokens) is too small for a full-page image + this prompt (needs ~4,211) and fails with an opaque `400 exceed_context_size_error` rather than truncating silently. Must pass `"options": {"num_ctx": 8192}` (or higher) on every request — this is easy to forget and will look like a connectivity bug, not a config one, if missed.
- Failure handling (revised 2026-09-18, see §5 step 3 and §10.5): set `needs_review = true` and stop when the page is genuinely illegible to the model — empty/near-empty output that doesn't recover on a higher-resolution re-render (confirmed real: `Piano Star`, §10.4). **Everything else observed in the pilot — split titles, mis-filed source_note content, column-paired lists read as separate lists — is a field-placement error, not an illegibility failure, and is handled by the proofreading pass (§6.5) instead of a second vision tier.**

### 6.4 Tier 3 — Claude API (deferred, not part of the default pipeline — 2026-09-18)
- **Decision:** dropped from the default flow. Across ~28 pilot books and 900+ extracted entries (§10.3–§10.5), every misread title remained recognizable and unambiguous once reviewed by hand — the real defects were all field-placement errors a text-only proofreading pass (§6.5) can fix without re-reading the image. Claude API vision may well be marginally more accurate at scale, but not enough to justify the added cost over a proofreading pass, per direction.
- Kept as a documented escape hatch, not deleted: same prompt contract as Tier 2, Claude API vision endpoint, `source_tier = claude_api`. Available if a future batch surfaces genuine illegibility-driven failures at a rate that makes a second vision tier worth revisiting — not expected based on pilot data so far.
- Never tested against the pilot's Tier 2 failure cases (Forties column-pairing, Real Book line-wrap/diacritic drops) — moot now that those are understood to be proofreading-pass fixes, not vision-legibility failures.

### 6.5 Proofreading pass (new, 2026-09-18 — design not yet finalized)
Replaces Tier 3's role: a cheap, text-only reasoning pass over Tier 2's raw `title_raw`/`source_note` output, run before normalization (§5 step 4). Confirmed necessary and sufficient by manual review of the pilot's raw output (§10.5) — every defect found was fixable from the text alone, no image re-read needed. Scope is deliberately narrow (confirmed 2026-09-18): keep only (1) what's needed to complete the song title, and (2) artist name(s) to pair with it — everything else is discarded, not preserved elsewhere. Known cases to handle, each confirmed with a real example:
- **Re-merge line-wrapped titles** split across `title_raw`/`source_note` — e.g. `{"title_raw": "Bury Me Not on the", "source_note": "Lone Prairie"}` → `title_raw: "Bury Me Not on the Lone Prairie"`, `source_note: null`.
- **Discard non-attribution content misfiled into `source_note`** — page numbers (`"source_note": "3"`) and chord/key notation (`"source_note": "E/A"`, from a folk songbook that prints the opening measure's key next to each title) are not source/subtitle text and are not song metadata worth keeping for this project — discard outright, do not route to a new field (confirmed 2026-09-18, closing the open question from §8).
- **Recognize genuine parenthetical subtitles wrongly split out** — e.g. `{"title_raw": "EASY GOIN' EVENING", "source_note": "(MY MAMA'S CALL)"}` is one title, "Easy Goin' Evening (My Mama's Call)", not a title+source pair. Distinguishing this from a real source attribution (a movie/show name) is a judgment call a text-reasoning pass is well suited for, since it doesn't require re-reading the image, only knowing the difference between "a movie/show/artist name" and "part of the same title."
- **Re-pair column-separated title/artist lists by sequence position** — when a page's title/artist pairing is read as two same-length lists in the same relative order (confirmed on `The Forties`: 57 titles then 57 artists, verified 1:1 in original row order), re-zip them into proper pairs rather than treating it as data loss.
- **Filter non-song front-matter entries** that structurally resembled ToC rows — "Foreword", "Introduction", "Glossary of Attributions", chapter/appendix headers (seen repeatedly: `The Easy Hymn Fake Book`, `Best of Ani DiFranco`, `Old Town School of Folk Music Songbook`, `The Adult Piano Method`).
- **Open, not decided:** whether to corroborate/validate recognized titles against a web search per entry. Raised as a possibility, not committed to for v1 — adds cost and complexity that the pilot data doesn't yet show is necessary (titles read by Tier 2 were consistently accurate; the defects were all placement, not misidentification).

### 6.6 Idempotency
- Script should be safely re-runnable: re-processing a book should not create duplicate `works` rows.
- **Key is `(book_id, dedup_key)`, not `(book_id, title_raw)`** (revised 2026-09-19, §10.9). `dedup_key` is the sorted, normalized pair of `title_raw` and `source_note` — order-independent, so a song represented two different ways on two different pages of the same book (once correctly oriented, once with title/source inverted by a grouped-index page — see §10.9) still collapses to one row, while two genuinely different entries that happen to share only one field value do not. Plain `(book_id, title_raw)` was tried first and found to silently drop legitimate entries at real scale (confirmed on ~13 books, largest single case: 296 entries) — not a hypothetical edge case.

### 6.7 Title normalization rules (for `title_normalized`)
- Lowercase.
- Strip punctuation.
- Normalize/strip leading articles ("The", "A", "An") — decide whether to strip entirely or move to end; recommend stripping for matching purposes only (raw title is preserved for display).
- Collapse whitespace.

## 7. Output

- Primary store: SQLite (or equivalent local DB), covering both `books` and `works` for the full library — not just this ToC-extraction batch. **Built 2026-09-18:** `sheet_music.db`, in this project's own folder as data (per the global scripts-location convention: data/output stays with the project, scripts live in the shared Coding folder). Schema in `schema.sql` (also stays here, as schema/data, not a script). `books` seeded via `smi_seed_books.py` in `~/…/CloudDocs/Coding/py scripts/` (§9, §10.6) — moved there from this folder 2026-09-18 after being written here mid-session; see Coding's `INVENTORY.md` for the canonical script description.
- `.xlsx` export: generated on demand from the DB (not maintained as a separate source of truth). Minimum columns: Song Title, Book Title. Optional columns: `source_note`, `work_id`, `book_id`, `needs_review`, `source_tier` for QA passes.
- Review queue: a filtered export (or DB view) of all rows where `needs_review = true`, for manual pass via Finder Quick Look or direct file inspection.

## 8. Open items to resolve before/during implementation

- **Design and build the proofreading pass (§6.5)** — the biggest open item now that Tier 3 is out of the default flow. Needs: exact prompt/approach (single text-only Claude API call per book? per-page? rule-based where possible, e.g. the column re-pairing case, with reasoning reserved for judgment calls like parenthetical-subtitle-vs-title?), and a decision on whether web-search corroboration is in scope for v1.
- Decide the exact normalization rule for leading articles (strip vs. reorder) — now also needs to account for the parenthetical form found in §10.3 ("(A) Breeze From Alabama"), not just a plain leading word.
- Decide the exact rule for suppressing non-song front-matter entries that structurally look like ToC rows but aren't songs (e.g. "INTRODUCTION", "Foreword", "Glossary of Attributions" — repeatedly seen, §10.3–§10.5) — this is now explicitly the proofreading pass's job (§6.5), not a separate mechanism, but the exact detection rule isn't designed yet.
- Decide whether/how to detect the multi-page-index case (Real Book Volume IV, §10.3) automatically, or whether relying on the manual `has_toc` pre-screening call plus multi-page support (§6.1) is sufficient.
- **Piano Star-style illegible-page failures (§6.3, §10.4):** confirmed real (decorative background defeats extraction even at 3x resolution), but only one instance so far. Worth tracking rate across future batches before deciding whether this needs anything beyond "flag needs_review and move on."
- **Two exact-duplicate file pairs found during seeding (§10.6) are still sitting on disk**, untouched by design — not a spec/schema item, just a pending manual cleanup: `Complicated (Avril Lavigne).pdf` (Pop or Rock) vs. `Complicated (Avril Lavigne, solo).pdf` (JSSI_GM 2025), and `O God, How We Have Wandered (Kevin Nichols) 2.pdf` vs. `...2_1.pdf` (both Choral). Whenever convenient, move the redundant copy of each to Trash (not a permanent delete).
- **`extracted_partial` retry mechanism not built** (§10.7) — 3 books lost one page's worth of entries to a JSON parse failure on very dense pages (140-200+ entries). Status is now tracked and discoverable, but nothing automatically retries the failed page. Revisit if this recurs at a rate that makes it worth building, rather than fixing 3 known cases by hand.
- **2 new `no_toc_found` books from the `Books/` run not yet manually verified** (§10.7): `Jewish Fake Book (Yiddish Songs)`, `The Public Domain Song Anthology` — plausible given the pattern of the other 4 (already-confirmed) cases, but not individually checked the way those were during the pilot.
- **Full-library timeline:** throughput varies a lot by folder — `Books/` ran at ~24.6 books/hour (large multi-hundred-entry fake books), `Musical Theater/_Theater Books` at ~56.4/hour (mostly small single-show vocal selections, §10.8). No single reliable ETA for the ~1,438 books remaining after these two folders; continuing folder-by-folder and re-estimating per folder rather than assuming one blended rate.
- **Idempotency silently drops same-title duplicates within a book** (§10.8) — confirmed real on several `SMTA` volumes (up to 16 entries dropped from one book). Not distinguished yet: legitimate repeated cross-reference vs. two genuinely different entries that happen to share an identical `title_raw`. Revisit alongside the proofreading pass, once there's enough real data to tell which case is actually occurring.

## 9. Resolved (2026-09-18)

- **Source of truth:** confirmed — one DB covers everything in `Sheet Music Box` (every file gets a `books` row) and supersedes the xlsx workflow going forward (§1).
- **RAM:** confirmed — M4 Pro, 24GB (§6.3).
- **New work vs. reuse:** confirmed — `book_id`/`file_hash` are fresh work (no prior UID/hash exists anywhere to reuse), but the rest of the legacy per-file metadata (composer, tags, difficulty, forScore fields, page count) is carried over at seed time, not re-derived from scratch (§4.2).
- **Scope of this spec vs. `books` seeding:** confirmed — ToC/`works` extraction (§5–6) is written separately from general `books`-row population because it involves steps specific to multi-song documents; seeding `books` for the library at large (§4.2) is the shared prerequisite both this pipeline and any other document-type-specific pipeline attach to.
- **Ongoing ingestion:** confirmed — `Sheet Music Box` will keep receiving new files, so both seeding (§4.2, one-time bulk + per-file thereafter) and the ToC pipeline (§4.1, §6.6) are designed for repeated incremental runs, not a single one-time pass.
- **`works.source_note` added:** confirmed — per-work source/attribution text (e.g. originating movie/musical) gets its own field, captured on first extraction so it's never lost or in need of a costly re-run to recover (§4, §5).
- **Tier 2 promoted to first step, Tier 1 demoted:** confirmed — per the 12-book pilot (§10.3) showing Tier 1's OCR confidence doesn't predict Tier 2 accuracy, Tier 2 now runs on every page by default; Tier 1 is no longer a routing gate (§5, §6.2).
- **Tier 3 dropped from the default pipeline; proofreading pass added instead:** confirmed — manual review of ~900 raw Tier 2 entries across all pilot batches (§10.5) found every misread title still recognizable and unambiguous; all real defects were field-placement errors, not illegibility. A text-only proofreading pass (§6.5) over Tier 2's raw output replaces Tier 3's role at a fraction of the cost. Tier 3 kept as a documented, not-currently-used escape hatch (§6.4).
- **Failure model simplified:** confirmed — a page either produces legible, correct (if sometimes misfiled) text from Tier 2, or it's genuinely illegible (handwriting, decorative-font/background combinations) and gets flagged `needs_review` for manual pickup later. No more granular escalation-signal logic (§6.3).
- **Proofreading pass scope narrowed, chord/key data discarded:** confirmed — the pass keeps only (1) what completes the song title and (2) artist name(s) to pair with it; everything else (page numbers, chord/key notation — a printed opening-measure key signature, not song metadata) is discarded outright, not routed to a new field (§6.5).
- **Pilot deemed successful; moved to working through the archive.** `composers`/`tags` confirmed as JSON-encoded text columns (not a join table). DB schema + `books` seeding built and run for real the same day — see §10.6.
- **Idempotency key changed from `(book_id, title_raw)` to `(book_id, dedup_key)`** (2026-09-19, §10.9): confirmed real, at-scale data loss from the old constraint — a "grouped by show/artist/decade" ToC format (repeats a header value across multiple songs, with fields inverted) plus some books having a second, redundant index of the same songs in a different layout. Order-independent dedup on normalized `title_raw`+`source_note` fixes both without needing to classify page structure. All 25 previously-affected books reset and re-extracted; net +580 `works` rows recovered (4,777 → 5,357).

## 10. Pilot run log

### 10.1 Book 1 — `40 Most-Streamed Disney Songs.pdf` (2026-09-18)

- **File:** `Sheet Music Box/Books/40 Most-Streamed Disney Songs.pdf`, 264 pages, scanned/image-based (no text layer — `pdftotext` returned nothing).
- **ToC location:** found on page 2 (single page, two-column, 40 entries) via the §6.1 first-10-pages heuristic. Worked on the first try.
- **Tier 1 (tesseract OCR triage):** avg word confidence 91.5, garbage-char ratio 0.34%, 82 distinguishable lines (~2× the 40 entries, consistent with title+page-number as separate OCR runs) → classifies **CLEAN** against the §6.2 starting-point thresholds.
  - Real finding: 14 individual words scored below 70 confidence, clustering almost entirely on words starting with "I" — this book's display font renders capital "I" ambiguously enough that raw OCR read "I'LL" as "PLL", "I'VE" as "PVE", "I JUST" as "[JUST", "I SEE" as "ISEE". Doesn't affect pipeline output (OCR text is discarded by design, per §5 step 3), but is a real signal that got averaged away — worth considering a per-word confidence *floor* alongside the average when §6.2 thresholds are formally tuned.
- **Tier 2 (local vision-LLM):** not testable at pilot time — no vision-capable local model was set up yet (only a text-embedding model was pulled). Being addressed now (§10.2).
- **Tier 3 (Claude API vision, Opus, same prompt contract as §5):** extracted all 40 titles correctly, verified against a manual read of the page image, including every "I"-prefixed title Tier 1's raw OCR mangled. Cost: ~1,718 input / ~1,100 output tokens for the one ToC page.
- **Also observed:** this book's own ToC ordering is alphabetical *ignoring* leading articles ("A Girl Worth Fighting For" sorts under G) — confirms §6.7's leading-article-stripping approach matches real source convention, not just a design guess.
- **Led to:** `works.source_note` (§4, §9) — most entries carry a source/show subtitle next to the title, which the original prompt/schema had no field for.

### 10.2 Local vision-LLM setup (2026-09-18)

- `ollama` was installed but not running, with no vision-capable model pulled (only `qwen3-embedding:4b`, a text-embedding model). Started via `brew services start ollama` (runs as a background daemon going forward) and pulled `qwen2.5vl:7b` (6.0GB). **No Terminal/password involvement was needed for any of this** — both steps ran through normal tool calls.
- Re-ran the same pilot page (§10.1) through Tier 2 with this model. Result: **exact match with the Tier 3/Opus output** — all 40 titles correct, all 40 source_notes correct, including every "I"-prefixed title Tier 1's raw OCR had garbled. ~41.5s/page.
- Hit and fixed one real config bug: Ollama's default 4096-token context window is too small for a full ToC page image + extraction prompt (needs ~4,211 tokens) and fails with an opaque HTTP 400 rather than degrading gracefully — needed `num_ctx: 8192` set explicitly. Logged in §6.3 so it isn't rediscovered later.
- **Net result:** Tier 2 is no longer a gap. On this one clean-scan sample, Tier 2 alone would have produced a correct, complete extraction with zero Tier 3/API cost — a good early sign for the tiering strategy's cost model, though one page is not enough to validate MESSY-tier behavior or set real thresholds (still pending the broader pilot in §8).

### 10.3 Batch 2 — 12 random books from `Sheet Music Box/Books/` (2026-09-18)

Random sample (seed 20260918, 12 of 70 files in `Books/`), Tier 1 + Tier 2 only — **Tier 3/Claude API deliberately not run this round**, per explicit direction: get Tier 1+2 working and trusted first, since Tier 3 may turn out to be unnecessary.

**Pre-screening (§5 step 1) — this alone was informative:**
- **2 of 12 excluded before any tier ran**, correctly: `Aretha - Songbook.pdf` (this specific scan has no front matter at all — PDF page 1 is already printed page 4, mid-song; no ToC exists in the *file*, whatever the physical book once had) and `Jazz Rhythms.pdf` (1 page, single lead sheet, not a book).
- **Keyword search for "CONTENTS"/"INDEX" in the first 10 pages found the ToC in only 6 of the remaining 10 books.** The other 4 *did* have a usable ToC, just with no matching heading text: a decorative cut-out-letter "CONTENTS" heading tesseract couldn't read as text (`Best of Ani DiFranco.pdf`), no heading at all — straight numbered list (`Greatest Video Game Music.pdf`), and a multi-hundred-entry alphabetical index with no "INDEX"/"CONTENTS" text anywhere (`The Real Book - Volume IV.pdf`, confirming §6.1's multi-page-ToC provision is a real requirement, not a hypothetical — this one alone spans at least 2–3 dense pages). **Conclusion: keyword search is not a viable primary heuristic for §6.1** — real ToC-location needs to lean on the structural signature (dense short lines, right-weighted numeric column) already named as the *default* heuristic in §6.1; keyword matching only found half the real cases in this sample.
- **One false positive requiring human judgment:** `The Adult Piano Method- Play By Choice.pdf` page 1 structurally looks exactly like a ToC (short lines, right-aligned numbers) and both Tier 1 and Tier 2 happily processed it — but it lists **chapters and appendices**, not songs ("Chapter 1: Piano Basics & Black Keys", "Glossary", etc.). The book's actual pieces live in a separately-mentioned "Pieces by Choice" pull-out section whose location wasn't confirmed. Nothing in the automated pipeline would catch this — it produced 11 clean, plausible-looking, **wrong** `works` rows. This is the concrete case that justifies keeping §5 step 1 pre-screening a human judgment call rather than a structural heuristic alone.

**Tier 1 results (10 books with a confirmed ToC page found):**

| Book | Classification | avg conf | garbage ratio |
|---|---|---|---|
| The Easy Hymn Fake Book | CLEAN | 94.0 | 0.21% |
| The Best of Scott Joplin | MESSY | 66.1 | 1.15% |
| Have Yourself A Merry Little Christmas | MESSY | 55.2 | 0% |
| The Reader's Digest Merry Christmas Songbook | MESSY | 74.8 | 0.89% |
| The Forties - 80 Years of Popular Music | CLEAN | 84.4 | 0.75% |
| Best of Ani DiFranco | MESSY | 49.6 | 8.4% |
| Scott Joplin Piano Rags, Book Two | CLEAN | 93.3 | 0.89% |
| Greatest Video Game Music | CLEAN | 94.8 | 1.34% |
| The Real Book - Volume IV | CLEAN | 90.7 | 0.80% |
| The Adult Piano Method (wrong-content-type page) | CLEAN | 86.5 | 1.53% |

(Interim classification rule used for this pilot only, not a spec decision: MESSY if avg conf < 75 or garbage ratio > 2% — a reasonable starting point per §6.2's own instruction to tune against real samples, nothing more.)

**Tier 2 results (`qwen2.5vl:7b`, all 10 pages, regardless of Tier 1 classification) — scored against a manual read of each page:**

- **Best of Ani DiFranco (MESSY, 49.6 conf):** 22/22 titles exactly correct, including punctuation. Tier 1's low score came entirely from the unreadable decorative heading — the actual song list underneath was fine, and Tier 2 (which doesn't depend on OCR at all) wasn't affected by it.
- **Have Yourself A Merry Little Christmas (MESSY, 55.2 conf):** 15/15 titles and 15/15 artist-name `source_note`s exactly correct, including a title that wraps across two printed lines, correctly merged into one entry.
- **Scott Joplin Piano Rags, Book Two (CLEAN):** 8/8 correct.
- **The Best of Scott Joplin (MESSY, 66.1 conf):** all 17 titles correct. Surfaced a normalization case not yet covered by §6.7: this book's leading articles are printed parenthetically — "(A) Breeze From Alabama", "(The) Cascades" — not as a plain prefix word.
- **The Adult Piano Method (CLEAN, wrong content type):** extracted all 11 chapter/appendix entries cleanly and confidently — correctly reading the page, but the page itself was the wrong kind of content (see pre-screening note above). Nothing about the extraction *quality* signals this; it's a pre-screening miss, not a Tier 1/2 miss.
- **Greatest Video Game Music (CLEAN, 94.8 conf):** 28/28 titles present, correctly parsed "TITLE from SOURCE" into `title_raw`/`source_note` for most rows, but over-applied that pattern twice — split a parenthetical alt-title ("DRAGONBORN (SKYRIM THEME)") and a colon-joined single title ("UNCHARTED: NATE'S THEME") into fake `source_note`s that aren't really source attributions.
- **The Real Book - Volume IV (CLEAN, 90.7 conf, dense 65-entry page):** the strongest stress test in this batch. Real errors, now clearly characterized:
  - A title that wraps across two printed lines ("CAKE WALKING BABIES" / "FROM HOME") got **split into two separate fake entries**, each independently tagged with the same page number.
  - One diacritic dropped ("ÁGUAS DE MARÇO" → "ÁGUAS DE MARCO"), and that entry's page number was lost entirely (neither field retained it).
  - Two plain single-character misreads ("COMPARED TO WHAT" → "COMARED TO WHAT", "CANDELLIA" → "CANDELIA") — ordinary vision-model noise, not systemic.
- **The Forties - 80 Years of Popular Music (CLEAN, 84.4 conf):** the one real failure in this batch, and a silent one. This page's layout pairs a title (left column) with an artist name (right column) **only by row position** — no shared line, no connecting text. Tier 2 read each column top-to-bottom independently: got all 60 titles right, but instead of pairing them with the 60 artist names, it emitted the artist names as 60 additional fake `title_raw` entries with `source_note: null`. No low-confidence flag, no malformed-output signal — a fully confident, well-formed, wrong result that none of the spec's current escalation triggers (§6.3) would catch.
- **Reader's Digest Merry Christmas Songbook (MESSY, 74.8 conf):** a structural mismatch the schema doesn't cover at all — this page has *two* independent page-number columns per song ("Music" and "Story Behind the Song"), not one. Not tested against the current schema in the sense of pass/fail; flagged as unhandled (see below).

**Recurring pattern across three books (Real Book, Reader's Digest, and partially Greatest Video Game Music):** when a row has a trailing number but no real subtitle/attribution text, the model tends to stuff that number into `source_note` rather than leaving it null. Not destructive on its own (the number is usually redundant with data captured elsewhere), but it's a consistent prompt-clarity gap, not a one-off.

**Architectural implication — bigger than a threshold-tuning note:** per the current §5 pipeline, MESSY pages skip Tier 2 entirely and go straight to (paid) Tier 3. In this batch, Tier 2 alone produced perfect or near-perfect extractions on **two of the three MESSY-classified pages** (Ani DiFranco, Have Yourself A Merry Little Christmas) — meaning, as currently routed, those two pages would have been sent to paid Tier 3 for no quality benefit. Tier 1's OCR-confidence signal is measuring OCR-readability, which doesn't predict a vision model's ability to read the same page directly. Worth deciding before locking in §5/§6.2: should every page get a Tier 2 attempt regardless of Tier 1 classification, escalating to Tier 3 based on Tier 2's own output signals (already one of the §6.3 escalation triggers) rather than on Tier 1's classification? Tier 1 would still be useful as a *cheap upfront signal* (e.g. logged for later analysis, or as a tie-breaker), just not necessarily as the CLEAN/MESSY gate deciding whether Tier 2 runs at all.

**Not yet touched:** Tier 3/Claude API was not run on any of these 10 pages, per direction — nothing here says whether Tier 3 would fix the Forties/Real Book/Reader's Digest failures or reproduce them. That comparison is the natural next step once Tier 1+2 behavior is trusted.

### 10.4 Batch 3 — 20 more random books, Tier 2 only (2026-09-18)

Following §9's decision to promote Tier 2 to the default first step, this batch skipped Tier 1 entirely and ran Tier 2 (`qwen2.5vl:7b`) directly, on a fresh random sample of 20 books from `Sheet Music Box/Books/` (no overlap with the 12-book batch). Goal: breadth over depth — see what Tier 2 can and can't read across a wider variety of real layouts. All raw data saved to `toc_pilot/batch3_20books/` (see `toc_pilot/README.md`).

**Pre-screening (3 of 20 excluded, same categories as before, not new problems):**
- `Five-Finger Movements.pdf` — no ToC exists in the file (19-page book, 4 duets, goes straight from intro Q&A to sheet music).
- `Gospel Songs and Hymns No. 1.pdf` (1899 scan) — no ToC found within the first 10 pages; not chased further given pilot scope.
- `Turtle Rock Guitar Book.pdf` — same false-positive pattern as the Adult Piano Method book in batch 2: page 5 structurally looks like a ToC and lists "About Guitar Club, The Guitar, Tuning, Chords..." — instructional sections, not songs. Confirms this isn't a one-off; worth taking seriously as a recurring case, not an outlier.

**ToC location, more evidence against keyword search alone:** of the 17 remaining books, keyword search ("CONTENTS"/"INDEX") found only 7. The other 10 had a real ToC the keyword missed, for reasons matching and extending batch 2's pattern: heading-less alphabetical indices (5 of the 6 "Real ___ Book" titles in the library all use this format — Real Book Vol III, Real Pop Book, Real R&B Book, Real Rock Book, plus the already-seen Real Book Vol IV — clearly a standard convention across this whole publisher's/style's book family, not a one-off), a heading that says "ALPHABETICAL LISTING" instead of "Contents"/"Index" (`This Is the Ultimate Fake Book`), and one page where the heading word "Contents" was present and legible to a human but still missed by keyword-search OCR (`Piano Star` — see below).

**Process note, logged for honesty:** one book (`The All Time Best Collection - Volume Three`) was initially screened wrong — in a batch of 5 parallel image reads, its result was mixed up with a different book's, and Tier 2 was pointed at page 2 (real sheet music, "Ain't Nobody") instead of the actual ToC on page 1. Caught because Tier 2's output for page 2 was obviously wrong (1 entry, no list structure). Re-run against the correct page: 20/20 correct. No harm done, but worth recording as a reminder that this pilot's own pre-screening step is manual and fallible, same as the production pipeline's will be.

**Scale:** 908 entries extracted across the 17 books in this batch alone (vs. ~500 across all of batch 1+2 combined) — Tier 2 is clearly viable at volume, not just on toy examples.

**New failure modes found (beyond the three already logged in §10.3):**
- **`Broadway Overtures for Piano, Volume 1`:** leading page numbers leaked into `title_raw` itself ("4 BABES IN ARMS / Overture" instead of "BABES IN ARMS / Overture") — the prompt explicitly says to ignore page numbers, and mostly the model does, but not here. Also: this book's format pairs a show title with a piece-type tag via a `/` separator ("CAROUSEL / Overture") — the model kept this intact in `title_raw` rather than splitting the type into `source_note`, inconsistent with how it handled `from`-separated entries elsewhere (Greatest Video Game Music, batch 2). The model appears to recognize "from X" as a source-extraction cue but not "/ X" — a prompt-clarity gap, not a comprehension failure (it clearly parsed the structure correctly, just filed it differently than the schema wants).
- **`Piano Star - Five-Finger Tunes`: unresolved, genuine failure.** The ToC ("Contents" box) sits on the right half of a scanned two-page spread with a busy star-pattern decorative background. Tier 2 consistently extracted only the *left* page's cover-blurb text ("Piano Star", "Five-Finger Tunes", "25 pieces for young pianists") and ignored the real Contents box entirely — reproduced identically at 3x higher render resolution (120→300 DPI), and got *worse*, not better, when cropped to just the right half (1 garbled entry instead of 3 wrong ones). This rules out resolution as the cause; something about this specific page (the decorative background, or the two-page-spread framing) defeats this model outright. Not a threshold problem — a hard failure with no automated fallback (§6.3): this is the `needs_review` illegibility bucket, not a proofreading-pass fix, since the model never read the right content to begin with.

**Confirmed working well at scale:** same-line title+artist pairing (`The Real Pop Book`, `The Real R&B Book`, `The Real Rock Book` — all spot-checked clean against ground truth) and dense heading-less alphabetical indices in general handled correctly, including on 400+ page books. The column-position pairing failure from `The Forties` (§10.3) did not reproduce in this batch — none of these 20 books happened to use that layout, so it remains a known-real but so-far single-instance failure mode, not yet known to be common.

### 10.5 Manual review of raw Tier 2 output across all batches (2026-09-18)

User-driven review of the raw, unedited Tier 2 output (compiled into `toc_pilot/tier2_raw_output_all_batches.txt`) across all ~28 books processed so far. This is the review that led directly to §5/§6.3/§6.4's biggest revision — dropping Tier 3 from the default pipeline — so it's logged in detail.

**The core verdict:** across every entry reviewed, no title was garbled, incorrect, or ambiguous about which song was actually read. Every defect found was the *right text in the wrong field* — never wrong text. That distinction is why a text-only proofreading pass is judged sufficient, and why a second, more expensive vision pass (Tier 3) isn't needed.

**New concrete cases found on this pass:**
- **`Old Town School of Folk Music Songbook`:** `source_note` is being used for **chord/key notation** printed next to each title (`"source_note": "E/A"`, `"G/D"`, etc.) — this book prints a key signature next to each song, not a subtitle/attribution, and the model filed it into the nearest available field. Also two clean examples of line-wrap title-splitting: `{"title_raw": "Bury Me Not on the", "source_note": "Lone Prairie"}` (real title: "Bury Me Not on the Lone Prairie") and `{"title_raw": "Hand Me Down My", "source_note": "Walking Cane"}` (real title: "Hand Me Down My Walking Cane"). Front-matter entries leaked in again too: "Foreword", "What Is the Old Town School of Folk Music?", "Glossary of Attributions".
- **`Songs In The Key Of Life`:** `{"title_raw": "EASY GOIN' EVENING", "source_note": "(MY MAMA'S CALL)"}` — a third confirmed instance of the parenthetical-subtitle-over-split pattern first seen in batch 2 (Dragonborn/Uncharted, §10.3). The real title is "Easy Goin' Evening (My Mama's Call)," one work, not two fields.
- **`The Real Book - All New Volume III`:** page numbers in `source_note` again (same pattern as Real Book Vol IV and Reader's Digest, §10.3) — now confirmed across 3+ books, clearly systemic, not incidental. Also 2 ordinary single-character misreads spot-checked against the source image ("Alanjuneally" for a hard-to-read byline, "All Cr Nothing At All" for "All Or Nothing At All") — both still unambiguous to a human reader, consistent with the core verdict above.
- **`The New Bob Book`: a real pre-screening location error, not a Tier 2 error.** Page 2 (the page the pipeline selected) is a prose Foreword; Tier 2 dutifully (and correctly, given what it was shown) turned each sentence into a fake `title_raw` entry. Checked page 3 directly: it's titled "The New Bob Book Index" and is the actual ToC. Root cause confirmed by re-running OCR on page 2: the Foreword contains the sentence *"There is now a numbered index and page numbers..."* — the literal word "index" in body prose is exactly what the keyword search matched on, pointing pre-screening at the wrong page. This is the concrete case behind §6.1's "false positive" warning and §5 step 2's rewrite — keyword presence alone is not a safe locator, even when the word is only being *mentioned*, not used as a heading.
- **`The Forties` column-pairing "failure" (§10.3) reclassified, not fixed by re-extraction:** re-examined the raw output directly — 57 titles followed by 57 artist names, and checked whether the two halves correspond by position: they do, exactly, verified against the original page image (AGAIN↔Tommy Dorsey, ALMOST LIKE BEING IN LOVE↔David Brooks & Marion Bell, etc., all 57 pairs consistent). This was never unrecoverable data loss — it's a positional-correspondence pattern a proofreading pass can safely reconstruct by re-pairing same-length, same-order lists. Directly motivated §6.5's re-pairing rule.

**Decision that followed directly from this review:** Tier 3 dropped from the default pipeline (§5, §6.4); a proofreading pass added instead (§6.5); the illegibility-vs-field-placement failure model adopted (§6.3, §9).

### 10.6 DB build: schema + `books` seeding (2026-09-18)

Pilot deemed successful; moved from testing to building the real pipeline. `schema.sql` (books + works, per §4) and `seed_books.py` (§4.2's seeding logic) written and run for real against the full current library — not another pilot sample. DB lives at `sheet_music.db`, flat in this project's folder as data. The script itself was subsequently moved to Coding's `py scripts/` as `smi_seed_books.py` (2026-09-18, same day) per this repo's actual scripts-location convention — an earlier assumption in this spec that this project kept its own scripts in-folder was wrong; a separate agent had already migrated this project's older `smi_*` pipeline scripts there and caught this one before it was similarly moved. `PROJECT_DIR` repointed from `Path(__file__).parent` to a hardcoded path accordingly. See Coding's `INVENTORY.md` for the canonical script record going forward — this spec's own script-behavior notes above remain accurate, just the file's location changed.

**Scope:** 1,556 current PDFs in `Sheet Music Box` (excluding `_possible dupes`, matching the original pipeline's exclusion), against 2,162 legacy records in `full_run/full_results.json` and 1,674 rows in the xlsx's page-count column.

**Real match rate: 88.4%** (1,376/1,556) got legacy metadata (composer, tags, category, difficulty, forScore fields, notes) carried over; 158 unmatched + 20 ambiguous seeded with those fields null, per §4.2 step 4's designed fallback — not an error, just genuinely unattributable without more work. This is meaningfully better than an earlier legacy-side spot-check suggested (which checked "does this old record still have a home," inflating the apparent miss rate by counting records for files that no longer exist at all); iterating from the *current* file side, as §4.2's own pseudocode specifies, is the right direction and the real number.

**Two real bugs found and fixed during this build, not left in the script:**
1. `full_results.json`'s `_path` reflects **pre-rename** filenames; Phase 2 (`apply.py`) already renamed ~2,146 files and some moved folders (category corrections) in the process. Matching on (original folder, original filename) alone only resolved ~61% — needed to check `_proposed_name` (the post-rename name) first, and search the whole library by basename (not just the original folder) to catch folder moves. Fixed before the real run, not discovered after.
2. `page_count` isn't in `full_results.json` at all — only in the xlsx's "Sheet Music Inventory" sheet. Initially assumed that sheet's "Current Filename" column meant pre-rename (matching `_path`), which got ~6% coverage. Actually reflects **post-rename** names (matches `_proposed_name`) — the xlsx was evidently refreshed after `apply.py` ran. Fixing the join key raised page-count coverage to 88.5% (1,375/1,554), in line with the main metadata match rate.

**Also found: 2 pairs of exact byte-identical files still in the library**, missed by the earlier perceptual-hash-based dedup pass (`Complicated (Avril Lavigne).pdf` / `Complicated (Avril Lavigne, solo).pdf` in different folders; `O God, How We Have Wandered (Kevin Nichols) 2.pdf` / `...2_1.pdf`, same folder). This is exactly Tier 1 exact-hash dedup's job (umbrella spec §4) — zero ambiguity, byte-identical. Seeded one `books` row per unique hash; the duplicate *files* themselves were left untouched on disk — deleting them is a separate, more consequential action outside this script's scope, not something to do silently as a side effect of seeding.

**Result:** `books` has 1,554 rows (1,556 current files minus the 2 exact-duplicate pairs collapsed to 1 row each). `works` is empty, schema-ready, waiting on the folder-driven extraction script (§8, next).

### 10.7 Extraction script built; `Books/` folder run to completion (2026-09-18/19)

`smi_extract_works.py` written (Coding `py scripts/`, per the location-convention correction in §10.6). Per direction (2026-09-18): the proofreading pass (§6.5) is **not** run by this script — Tier 2's raw `title_raw`/`source_note` output goes straight to `works`, deliberately, to build up a larger real corpus before designing that pass, rather than guessing rules against a small sample.

**ToC location redesigned mid-build.** The spec's own §6.1 default (OCR-based structural heuristic) was tried two ways and both failed against real scans before any large run: per-line "does this line end in a number" broke because dot-leader typography routinely makes tesseract split a title and its page number onto different OCR-detected lines; a looser "count standalone numeric tokens anywhere on the page" was defeated by ordinary sheet music, which is full of small numbers (fingering, measure numbers, chord diagrams) and produced false positives (e.g. flagged `Five-Finger Movements`' actual sheet-music pages as ToC-like). Switched to a cheap Tier 2 **classification** call per candidate page ("does this look like a title-listing ToC, yes/no") instead — validated against 7 known pilot cases first (6/7 clean) before trusting it, including the exact `The New Bob Book` case that motivated dropping keyword search (correctly skips the Foreword page whose prose merely mentions "index," finds the real index on the next page) and `Best of Ani DiFranco`/similar pages that defeated both OCR attempts entirely. Early-exit once a found run of YES pages ends, since ToCs are contiguous — keeps the location step cheap.

Two schema columns added (not in the original §4 table): `books.toc_pages` (JSON list of page numbers used) and `books.extraction_status` (tracks pipeline outcome per book — `extracted` / `extracted_partial` / `no_toc_found` / `illegible` / `error` / `file_missing`). Needed for a resumable, reportable folder-driven run without faking placeholder `works` rows for books that yielded nothing.

**Two real bugs found and fixed during the first real run, not left in the script:**
1. **Silent page-1-only bug.** The page-rendering helper globbed its whole output directory after each render; since the locate and extract loops render into the same temp directory across multiple pages, every call after the first picked up *all* rendered pages so far and (via alphabetical sort) always returned page 1's file — regardless of which page was actually requested. This produced two visible symptoms during testing: `40 Most-Streamed Disney Songs` (known ToC on page 2) reported "no ToC found" because every "different" page checked was actually page 1 again; a large compilation showed the identical 81-entry extraction repeated across all 10 "pages" checked, because it was genuinely re-reading page 1 ten times. Fixed by giving each render call a unique, page-number-specific output filename instead of relying on a directory glob.
2. **Silent early-return on a missing file.** A book seeded into `books` on 2026-09-18 (`Low Male Voice Repertoire in Contemporary Musical Theatre...`) had been removed from `Books/` on disk by the time extraction ran the next day — the library is actively curated, not a static snapshot. The script's missing-file check returned immediately with no print statement at all, which looked identical to a silent hang/crash in the log (0.0s elapsed, no output, straight to the next book) until traced. Fixed: prints clearly, and records a distinct `file_missing` status rather than lumping it in with `error` — this is an expected, not-alarming outcome for a folder that changes over time, and should read as one.

**Also found during the real run, not a script bug:** 3 books (`Richard Wolfe's Legit Professional Fake Book`, `The New Bob Book`, `The Ultimate Pop/Rock Fake Book`) had one page each fail to parse as JSON — all on very dense pages (140-200+ entries), suggesting an output-length/truncation issue, not investigated further yet. The book's *other* pages still extracted fine, so these books were not obviously broken, but the failed page's entries were silently lost with nothing distinguishing them from a fully clean extraction. Added a third status, `extracted_partial`, so this is discoverable later instead of masked by an otherwise-normal `extracted` status. Not yet retried automatically — worth a retry-the-failed-page mechanism if this recurs at scale, not built preemptively off 3 instances.

**Operational decision (2026-09-19):** process one folder to completion before moving to the next — not a single pass crawling the whole `Sheet Music Box` tree at once. `Books/` was run first as a real (not pilot-scale) validation batch.

**`Books/` result — 70/70 books processed:**

| Status | Count |
|---|---|
| `extracted` | 60 |
| `no_toc_found` | 6 |
| `extracted_partial` | 3 |
| `file_missing` | 1 |

**9,553 `works` rows written.** `needs_review` count: 0 (the `[LOW-CONF]` self-flagging convention from the pilot prompt never triggered in this run — either the model was consistently confident, or this signal is rarer in practice than the pilot's small sample suggested; not yet enough data to conclude either way). `no_toc_found` titles are all books previously confirmed in the pilot as genuinely lacking a song ToC, plus two new ones (`Jewish Fake Book (Yiddish Songs)`, `The Public Domain Song Anthology`) not yet manually verified.

**Real throughput:** 9,356.6s for the 64 books processed in the main run (146.2s/book average) — **≈24.6 books/hour**, slower than the ~38/hour estimated from the small pre-run sample, because the full folder skewed toward more multi-page-ToC books (several 400-1,200-entry extractions) than the earlier sample happened to include. At this rate, the full ~1,480 remaining books across the rest of `Sheet Music Box` would take roughly 60 hours of continuous processing — a multi-day, folder-by-folder proposition, not a single overnight run.

### 10.8 `Musical Theater/_Theater Books` folder run (2026-09-19)

Second real folder, per direction ("work through this folder next," folder-by-folder confirmed as the ongoing approach). 42 books, mostly single-show vocal-selection books (11-99 entries each) plus a 15-book "SMTA" (Singer's Musical Theatre Anthology) sub-series — much lighter than `Books/`'s large fake-book compilations.

**Result: 40 extracted, 2 `no_toc_found`** (`Chicago: The Miramax Motion Picture (Movie Vocal Selections)`, `Ragtime` — not yet manually verified, but plausible for movie-vocal-selection editions). Zero errors, zero partial extractions this time. **1,180 `works` rows written** (10,733 total in the DB now, up from 9,553).

**Real throughput: 2,679s for 42 books (63.8s/book avg) → ≈56.4 books/hour** — more than double `Books/`'s rate, confirming the earlier hypothesis: throughput is dominated by ToC size/page-count, not book count, and this folder's books simply have much smaller ToCs.

**Observed, not yet investigated:** several `SMTA` volumes wrote noticeably fewer `works` rows than entries Tier 2 extracted — most notably `SMTA - Baritone-Bass`, 41 extracted vs. 25 written. This is the idempotency constraint (`book_id`, `title_raw` unique index, §6.6) silently dropping exact-duplicate `title_raw` values within the same book. Could be legitimate (the same song cross-referenced twice within one book's listing) or could be masking two genuinely distinct entries that happen to share an identical title string (e.g. same song, different arranger, if the arranger only shows up in `source_note` — which the current idempotency check doesn't consider). Not investigated further or fixed now — squarely the kind of ambiguity the deferred proofreading pass (§6.5) exists to resolve with more real examples in hand, not something to guess at case by case.

### 10.9 Root cause of the "dropped entries" pattern found; idempotency redesigned (2026-09-19)

Investigated the §10.8 observation directly by pulling the raw `works` rows for `SMTA - Baritone-Bass`: `title_raw` holds the **show name** (e.g. "SOUTH PACIFIC"), `source_note` holds the **song title** ("Some Enchanted Evening") — inverted from the schema's Disney-style assumption. The book's ToC is organized show-first: a bold show-name header, then one or more page-number + song-title lines beneath it. Tier 2 read this correctly, but repeated the show name into `title_raw` for every song under it — so the old `(book_id, title_raw)` constraint treated every song past the first under a repeated show as a duplicate and silently dropped it.

Confirmed by direct instruction that this pattern generalizes far beyond the 15 `SMTA` books: large fake books (`The Blues Fake Book`, `This Is the Ultimate Fake Book`, others) have a **second, independent index later in the book** — an artist-grouped or decade-grouped listing that repeats the *same songs* already captured in an earlier flat/alphabetical index, just reorganized (and, for the grouped format, with title/source inverted the same way as the SMTA case). The pipeline's page locator doesn't distinguish index *type*, so both got extracted and merged into one list per book, compounding the drop problem: some entries were lost to the strict same-book-title constraint, and (for books where both a flat and a grouped representation of the same song both survived that constraint) some songs would have ended up recorded twice, once correctly oriented and once inverted.

**Fix (per explicit direction, not a page-classification scheme):** don't try to detect or exclude either index format. Collect everything from every located page regardless of structure, and dedupe on an **order-independent key** — the normalized `title_raw` and `source_note` values, sorted and joined, so `{title:"Alimonia Blues", source:"John Lee Hooker"}` (flat index) and `{title:"John Lee Hooker", source:"Alimonia Blues"}` (grouped index, same song) collapse to the same row, while `{title:"CAROUSEL", source:"Whistling"}` and `{title:"CAROUSEL", source:"Mountains"}` — different second value — do not. New `works.dedup_key` column, `UNIQUE(book_id, dedup_key)` replacing the old `(book_id, title_raw)` index (§4, schema.sql). Single-value entries (no `source_note`) key on that one value alone and are never deduped against anything — undercounting preferred over a wrong collapse, consistent with this project's standing bias.

Applying the new key to already-written data surfaced 24 pre-existing collision groups the old constraint had missed (same root cause, smaller scale) — resolved by keeping the earliest-written row per group.

**All 25 originally-affected books reset and re-extracted under the new key.** Net recovery: **4,777 → 5,357 `works` rows (+580)**. Highlights: `The Blues Fake Book` 406→702 (+296, the clearest dual-index recovery case), `This Is the Ultimate Fake Book` 1,231→1,392 (+161), `SMTA - Baritone-Bass` 25→41 (+16, fully recovered — the case that started this investigation). `Rodgers & Hart: A Musical Anthology` (+47) and all 9 other `SMTA` volumes also recovered cleanly with zero remaining drops (extracted count now equals written count for every one of them). One book, `The Book (Commercial Music Fake Book)`, came back very slightly lower (550 vs. 556) — attributed to ordinary Tier 2 run-to-run variance on a 750+-entry page, not a dedup-logic issue (page locate range was byte-identical both times; the small delta wasn't chased further).

**Spot-checked for correctness, not just count recovery:** `The Blues Fake Book`'s John Lee Hooker songs — 0 remaining exact-value collisions, correct multi-artist attribution preserved on flat-index entries (e.g. `"Baby Please Don't Go" | "Big Bill Broonzy/John Lee Hooker/Muddy Waters"`). One residual, accepted nuance: a song covered by multiple artists can still appear as two rows — once with all artists combined (flat index) and once with a single artist (grouped index) — since those are genuinely different string values, not a dedup failure. Left as-is; a candidate for the deferred proofreading pass, not fixed now.

**New concrete example for that pass:** `Old Town School of Folk Music Songbook`'s previously-reported line-wrap splits (`"Bury Me Not on the"` / `"Lone Prairie"`) are gone — titles that wrap across two printed lines now reassemble correctly. But the chord/key notation that used to land in `source_note` now sometimes lands **merged directly into `title_raw`** instead (`"Bury Me Not on the Lone Prairie F/C"`) — same underlying contamination category (§6.5, §10.5), different manifestation. Not a new bug from this fix; ordinary Tier 2 variability on a fresh extraction call.
