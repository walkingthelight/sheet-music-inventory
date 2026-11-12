-- Sheet Music Box DB schema — sheet-music-toc-inventory-spec.md §4
-- One DB for everything in Sheet Music Box; supersedes Sheet_Music_Inventory v2.xlsx.

CREATE TABLE IF NOT EXISTS books (
    book_id         TEXT PRIMARY KEY,      -- UUID, assigned fresh, never derived from filename/path
    file_hash       TEXT NOT NULL,         -- SHA-256 of raw PDF bytes
    file_path       TEXT NOT NULL,         -- current known location; not identity
    title           TEXT,
    has_toc         INTEGER,               -- NULL = not yet pre-screened; 0/1 once screened
    format_notes    TEXT,
    created_at      TEXT NOT NULL,

    -- Seeded from legacy Sheet_Music_Inventory v2.xlsx / full_run/full_results.json (§4.2).
    -- Carried over as-is, not re-validated. NULL where no legacy record could be matched.
    page_count          INTEGER,
    composers            TEXT,             -- JSON array, e.g. ["Alan Menken","Howard Ashman"]
    arranger              TEXT,
    source_work            TEXT,           -- originating show/musical for vocal selections (book-level)
    voicing                 TEXT,          -- e.g. SATB, TTBB
    category                  TEXT,
    tags                       TEXT,       -- JSON array, closed legacy vocabulary
    difficulty                  INTEGER,   -- forScore difficulty 1-3
    forscore_title                TEXT,
    forscore_author                 TEXT,
    forscore_subject                  TEXT,
    forscore_keywords                   TEXT,
    legacy_notes                          TEXT,

    -- Seeding provenance (not in original spec table, added for traceability/debugging)
    seed_match_method TEXT,   -- 'same_folder' | 'basename_search' | 'unmatched'
    seed_source_cid    TEXT,  -- full_results.json custom_id this was matched from, if any

    -- Extraction pipeline state (added 2026-09-18 when building smi_extract_works.py;
    -- not in the original §4 table — needed to track/resume a folder-driven run without
    -- a new column per possible outcome, and without faking placeholder `works` rows).
    toc_pages          TEXT,  -- JSON list of page numbers used, e.g. [2] or [2,3]; NULL if none found
    extraction_status  TEXT   -- NULL (not yet run) | 'extracted' | 'no_toc_found' | 'illegible' | 'error'
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_books_file_hash ON books(file_hash);

CREATE TABLE IF NOT EXISTS works (
    work_id           TEXT PRIMARY KEY,     -- UUID, never derived from title or file
    book_id           TEXT NOT NULL REFERENCES books(book_id),
    title_raw         TEXT NOT NULL,
    title_normalized  TEXT NOT NULL,
    source_note        TEXT,                 -- per-work subtitle/attribution; distinct from books.source_work
    work_type         TEXT NOT NULL DEFAULT 'song',
    source_tier       TEXT NOT NULL,        -- 'local_vision' | 'claude_api'
    confidence        REAL,
    needs_review      INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,

    -- Order-independent duplicate detection (added 2026-09-19, spec §10.9-10.10).
    -- Some books have TWO representations of the same underlying data on
    -- different pages - e.g. a flat song index ("Alimonia Blues - John Lee
    -- Hooker") and a separate artist-grouped index (header "John Lee Hooker",
    -- then "Alimonia Blues" indented beneath it, repeated per song). Both get
    -- extracted since the pipeline doesn't distinguish page structure - by
    -- design, per direction: rather than classifying/excluding one format,
    -- collect everything and dedupe on the *unordered pair* of values, so
    -- {title:"Alimonia Blues", source:"John Lee Hooker"} and
    -- {title:"John Lee Hooker", source:"Alimonia Blues"} collapse to one row
    -- (same two values, just which field held which), while
    -- {title:"CAROUSEL", source:"Whistling"} and
    -- {title:"CAROUSEL", source:"Mountains"} do NOT collapse (different
    -- second value). dedup_key = normalized values sorted and joined;
    -- single-value entries (no source_note) key on that one value alone and
    -- are never deduped against anything - safer to keep an extra row than
    -- wrongly collapse two entries that merely share one field.
    dedup_key         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_works_book_id ON works(book_id);
CREATE INDEX IF NOT EXISTS idx_works_title_normalized ON works(title_normalized);
-- Idempotency per §6.6: re-processing a book should not create duplicate works rows.
CREATE UNIQUE INDEX IF NOT EXISTS idx_works_book_dedup_key ON works(book_id, dedup_key);
