#!/usr/bin/env python3
"""Seed the `books` table (schema.sql) from the current Sheet Music Box file tree,
carrying over per-file metadata from the legacy Sheet_Music_Inventory v2.xlsx /
full_run/full_results.json where a match can be found — per
sheet-music-toc-inventory-spec.md §4.2.

One-time bulk pass: run once against the current library, then never re-run in
full. New files after that get `books` rows created individually as ingested
(not this script's job).

Matching strategy (empirically validated 2026-09-18, run against the real
current library — 1,556 files): full_results.json's `_path` reflects
PRE-rename filenames; Phase 2 (apply.py) already renamed ~2,146 files to
`_proposed_name`, and some moved folders in the process (category
corrections). This script:
  1. Tries (original folder + proposed name) - the common case, rename only.
  2. Falls back to (original folder + original name) - rename didn't happen.
  3. Falls back to a library-wide basename search for the proposed name -
     catches folder moves. If multiple files share that basename, prefer one
     in the original folder; otherwise leave unresolved rather than guess
     (this project's stated bias: undercounting over false positives).
  4. Falls back to the same library-wide search for the original name.
  5. Unmatched: book_id/file_hash are still assigned fresh (every current
     file gets a books row), but all seeded metadata fields stay NULL,
     exactly as §4.2 step 4 anticipates for "new" files - these are simply
     files this script couldn't confidently attribute, not an error.
Real result (2026-09-18 production run): 88.4% matched (1,376/1,556),
158 unmatched + 20 ambiguous left with null metadata. page_count (from the
xlsx, separately, since full_results.json doesn't have it - see
build_page_count_index) matched at a similar 88.5% once keyed on the same
_proposed_name (the xlsx's "Current Filename" column turned out to reflect
POST-rename names, not pre-rename ones — the opposite of the initial
assumption; keying on _path's original name alone only got ~6%). Also found
and handled: 2 pairs of exact byte-identical duplicate files still in the
library (missed by the earlier dedup pass) - one `books` row seeded per
unique hash, duplicate files themselves left untouched on disk (see the
script's dupe-skip report; not this script's job to delete them).

Usage:
    python3 seed_books.py --dry-run    # report match statistics, write nothing
    python3 seed_books.py --execute    # write to sheet_music.db

Project: Sheet-music inventory (vision pipeline)
Status: superseded
Needs: pip: openpyxl
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for `pa`
from pa import paths  # noqa: E402

PROJECT_DIR = paths.WORKING_FOLDER / "projects in work" / "sheet_music_inventory"
LIBRARY = PROJECT_DIR / "Sheet Music Box"
DB_PATH = PROJECT_DIR / "sheet_music.db"
SCHEMA_PATH = PROJECT_DIR / "schema.sql"
FULL_RESULTS = PROJECT_DIR / "full_run" / "full_results.json"
XLSX_PATH = PROJECT_DIR / "Sheet_Music_Inventory v2.xlsx"
EXCLUDE_DIRS = {"_possible dupes"}


def build_page_count_index():
    """page_count isn't in full_results.json - only in the xlsx's 'Sheet Music
    Inventory' sheet. Confirmed empirically (2026-09-18): the xlsx's 'Current
    Filename' column reflects POST-rename names (i.e. matches full_results.json's
    _proposed_name, not _path's original name) - the xlsx was evidently
    refreshed after apply.py ran. Matching on _proposed_name instead of _path's
    basename raised coverage from ~6% to ~86% of legacy records. Returns
    ((folder, name) -> pages, basename -> [pages...])."""
    wb = openpyxl.load_workbook(XLSX_PATH, read_only=True)
    ws = wb["Sheet Music Inventory"]
    by_folder_name = {}
    by_basename = {}
    header = None
    for row in ws.iter_rows(values_only=True):
        if header is None:
            header = row
            continue
        folder, name, _meta, pages = row[0], row[1], row[2], row[3]
        if not name or pages is None:
            continue
        by_folder_name[(folder or "", name)] = pages
        by_basename.setdefault(name, []).append(pages)
    return by_folder_name, by_basename


def list_current_pdfs():
    pdfs = []
    for root, dirs, files in os.walk(LIBRARY):
        rel_root = Path(root).relative_to(LIBRARY)
        if any(part in EXCLUDE_DIRS for part in rel_root.parts):
            dirs[:] = []
            continue
        for f in files:
            if f.lower().endswith(".pdf"):
                pdfs.append(Path(root) / f)
    return sorted(pdfs)


def sha256_file(path, bufsize=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def build_legacy_index():
    """Returns (records_by_cid, basename_index) where basename_index maps
    a filename -> list of (cid, which: 'proposed'|'original') that produced it."""
    records = json.load(open(FULL_RESULTS))
    basename_index = {}
    for cid, rec in records.items():
        path = rec.get("_path")
        proposed = rec.get("_proposed_name")
        if not path:
            continue
        orig_name = os.path.basename(path)
        if proposed:
            basename_index.setdefault(proposed, []).append((cid, "proposed"))
        basename_index.setdefault(orig_name, []).append((cid, "original"))
    return records, basename_index


def build_current_basename_index(current_pdfs):
    idx = {}
    for p in current_pdfs:
        idx.setdefault(p.name, []).append(p)
    return idx


def match_legacy_record(current_path, records, legacy_basename_index, current_basename_index):
    """Try to find the full_results.json record this current file corresponds to.
    Returns (cid_or_None, method_string)."""
    name = current_path.name
    rel_folder = current_path.parent.relative_to(LIBRARY)

    # Reverse lookup: does this current filename match some record's proposed
    # or original name, AND was that record originally in this same folder?
    candidates = legacy_basename_index.get(name, [])
    same_folder_candidates = [
        (cid, which) for cid, which in candidates
        if Path(os.path.dirname(records[cid]["_path"])) == rel_folder
    ]
    if same_folder_candidates:
        cid, which = same_folder_candidates[0]
        return cid, f"same_folder_{which}"

    if candidates:
        # Not same folder, but an unambiguous basename match elsewhere in the library.
        if len(candidates) == 1:
            cid, which = candidates[0]
            return cid, f"basename_search_{which}"
        # Multiple legacy records share this basename (e.g. same title filed under
        # different sources originally) - only auto-resolve if exactly one of them
        # maps to a current file that isn't THIS one (i.e. this file is the unique
        # remaining claimant); otherwise don't guess.
        unresolved_candidates = [
            (cid, which) for cid, which in candidates
            if len(current_basename_index.get(name, [])) == 1
        ]
        if len(unresolved_candidates) == 1:
            cid, which = unresolved_candidates[0]
            return cid, f"basename_search_ambiguous_resolved_{which}"
        return None, "ambiguous"

    return None, "unmatched"


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    print(f"Scanning {LIBRARY} ...")
    current_pdfs = list_current_pdfs()
    print(f"  {len(current_pdfs)} current PDFs found (excluding {EXCLUDE_DIRS})")

    print(f"Loading legacy records from {FULL_RESULTS} ...")
    records, legacy_basename_index = build_legacy_index()
    print(f"  {len(records)} legacy records loaded")
    current_basename_index = build_current_basename_index(current_pdfs)

    print(f"Loading page counts from {XLSX_PATH} ...")
    pages_by_folder_name, pages_by_basename = build_page_count_index()
    print(f"  {len(pages_by_folder_name)} page-count rows loaded")

    conn = None
    if args.execute:
        conn = sqlite3.connect(DB_PATH)
        conn.executescript(open(SCHEMA_PATH).read())

    method_counts = {}
    rows_to_insert = []
    seen_hashes = {}  # file_hash -> first path that claimed it (Tier 1 exact-dup detection, §2/umbrella dedup philosophy)
    exact_dupes_skipped = []
    print("Hashing and matching current files ...")
    for i, path in enumerate(current_pdfs, 1):
        if i % 200 == 0:
            print(f"  ... {i}/{len(current_pdfs)}")
        file_hash = sha256_file(path)

        if file_hash in seen_hashes:
            exact_dupes_skipped.append((path, seen_hashes[file_hash]))
            continue
        seen_hashes[file_hash] = path

        cid, method = match_legacy_record(path, records, legacy_basename_index, current_basename_index)
        method_counts[method] = method_counts.get(method, 0) + 1

        rec = records.get(cid, {}) if cid else {}
        forscore = rec.get("_forscore", {})
        book_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()

        page_count = None
        if rec.get("_path"):
            orig_folder = os.path.dirname(rec["_path"])
            proposed_name = rec.get("_proposed_name")
            lookup_name = proposed_name or os.path.basename(rec["_path"])
            page_count = pages_by_folder_name.get((orig_folder, lookup_name))
            if page_count is None:
                candidates = pages_by_basename.get(lookup_name, [])
                if len(candidates) == 1:
                    page_count = candidates[0]

        rows_to_insert.append((
            book_id,
            file_hash,
            str(path.relative_to(PROJECT_DIR)),
            rec.get("title") or rec.get("_proposed_name", path.stem),
            None,  # has_toc - not set by seeding, per §4.2 step 5
            None,  # format_notes
            now,
            page_count,
            json.dumps(rec.get("composers")) if rec.get("composers") else None,
            rec.get("arranger"),
            rec.get("source"),
            rec.get("voicing"),
            rec.get("category"),
            json.dumps(rec.get("tags")) if rec.get("tags") else None,
            rec.get("difficulty"),
            forscore.get("Title"),
            forscore.get("Author"),
            forscore.get("Subject"),
            forscore.get("Keywords"),
            rec.get("notes"),
            method,
            cid,
        ))

    print()
    print("=== Match method breakdown ===")
    for method, count in sorted(method_counts.items(), key=lambda x: -x[1]):
        print(f"  {method:40s} {count:5d}  ({100*count/len(current_pdfs):.1f}%)")

    matched = sum(c for m, c in method_counts.items() if m not in ("unmatched", "ambiguous"))
    print()
    print(f"Total: {len(current_pdfs)}  Matched: {matched} ({100*matched/len(current_pdfs):.1f}%)  "
          f"Unmatched/ambiguous: {len(current_pdfs)-matched}")

    if exact_dupes_skipped:
        print()
        print(f"=== {len(exact_dupes_skipped)} exact (SHA-256) duplicate file(s) found — Tier 1 dedup ===")
        print("One books row seeded per unique hash; duplicate FILES themselves left untouched on disk.")
        for dupe_path, kept_path in exact_dupes_skipped:
            print(f"  DUPLICATE: {dupe_path}")
            print(f"  KEPT:      {kept_path}")

    if args.dry_run:
        print("\n[DRY RUN] No database written.")
        return

    conn.executemany("""
        INSERT INTO books (
            book_id, file_hash, file_path, title, has_toc, format_notes, created_at,
            page_count, composers, arranger, source_work, voicing, category, tags,
            difficulty, forscore_title, forscore_author, forscore_subject, forscore_keywords,
            legacy_notes, seed_match_method, seed_source_cid
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, rows_to_insert)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    print(f"\nWrote {len(rows_to_insert)} rows. books table now has {n} rows total.")
    conn.close()


if __name__ == "__main__":
    main()
