#!/usr/bin/env python3
"""Folder-driven ToC extraction: locate the ToC page(s) in each book and
extract its songs/pieces into the `works` table, per
sheet-music-toc-inventory-spec.md §5.

Per direction (2026-09-18): the proofreading pass (spec §6.5) is deliberately
NOT run here yet - it's being deferred until a larger, real corpus of raw
Tier 2 output exists to design it against, rather than guessing rules now.
This script writes Tier 2's raw title_raw/source_note straight to `works`.
Expect the field-placement issues cataloged in spec §10.3-10.5 (split titles,
misfiled source_note content, etc.) to be present in the data until the
proofreading pass is built and run over it later - that's expected, not a bug
in this script.

Pipeline (spec §5, minus step 4 for now):
  1. Pre-screen / 2. Locate ToC page(s) - automated, not manual (see note below)
  3. Tier 2 extraction (qwen2.5vl via Ollama)
  [4. Proofreading pass - SKIPPED, deferred]
  5. Normalize (title_normalized, §6.7)
  6. Write to `works`

ToC location (2026-09-18): the spec's own §6.1 default (OCR-based structural
heuristic - short lines, right-weighted numeric column) was tried two ways
and both failed against real scans in testing: per-line numeric-suffix
matching breaks because dot-leader typography routinely makes tesseract split
a title and its page number onto different OCR "lines"; a looser
standalone-numeric-token count is defeated by ordinary sheet music, which is
full of small numbers (fingering, measure numbers, chord diagrams) and
produces false positives. Given Tier 2 has already proven it reads exactly
these confusing pages correctly where OCR can't (spec §10.3-10.5), this
script uses a cheap Tier 2 classification call per candidate page instead of
OCR. Validated against 7 known pilot cases before use (6/7 clean, 1
ambiguous - see chat log 2026-09-18) - most notably it correctly skips
`The New Bob Book`'s Foreword (which a keyword search had matched on the
word "index" appearing in body prose) and finds the real index on the next
page, and correctly reads `Best of Ani DiFranco`'s and `Old Town School`-style
pages that defeated OCR-based location entirely.

This replaces spec §5 step 1's "manual/human judgment call" for pre-screening
with an automated approximation, for practicality at 1,500+ books - NOT
silently: has_toc reflects what this heuristic decided, extraction_status
records the outcome, and known false-positive shapes already seen in the
pilot (a ToC-shaped page listing chapters/sections instead of songs, e.g.
`The Adult Piano Method`, `Turtle Rock Guitar Book`) WILL still get
extracted as if valid - nothing here distinguishes "looks like a list of
titles" from "is actually a list of *song* titles". That's exactly why
review happens on the resulting `works` data (needs_review, spot checks),
not by gating every one of 1,500+ books through a manual pre-screen call.

Usage:
    python3 smi_extract_works.py --folder "Books" [--limit N] [--dry-run]
    python3 smi_extract_works.py --folder "Sheet Music Box" --resume

Project: Sheet-music inventory (ToC/DB pipeline)
Status: active
Needs: programs: pdftoppm; Ollama (qwen2.5vl:7b)
"""
import argparse
import base64
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for `pa`
from pa import paths  # noqa: E402

PROJECT_DIR = paths.WORKING_FOLDER / "projects in work" / "sheet_music_inventory"
LIBRARY = PROJECT_DIR / "Sheet Music Box"
DB_PATH = PROJECT_DIR / "sheet_music.db"
MODEL = "qwen2.5vl:7b"
OLLAMA_URL = "http://localhost:11434/api/generate"
RENDER_DPI = 150
MAX_LOCATE_PAGES = 10  # how far into the book to search for a ToC
LEADING_ARTICLES = ("the ", "a ", "an ")

CLASSIFY_PROMPT = """Look at this scanned book page. Is it a Table of Contents
or Index page that lists multiple song/piece titles (each with a page number),
as opposed to: a title/cover page, front matter (foreword, introduction,
biography), an ordinary page of sheet music/notation, or a chapter/section
listing that does NOT name individual songs?

Answer with exactly one word: YES or NO."""

EXTRACT_PROMPT = """This is a scanned Table of Contents / index page from a sheet music book. Extract every song/piece title visible in the list, exactly as printed. Ignore page numbers and dotted leaders/column position - order does not matter. For each entry, also capture any subtitle/source text printed next to the title (e.g. the musical or film it's from), if present.

Return ONLY a JSON array, no other text, where each element is:
{"title_raw": "<title exactly as printed>", "source_note": "<subtitle/source text if present, else null>"}

If you are not confident in the reading of a specific title, still include it but prefix title_raw with "[LOW-CONF] "."""


def ollama_call(image_path, prompt, num_predict=None):
    img_b64 = base64.standard_b64encode(open(image_path, "rb").read()).decode()
    options = {"temperature": 0, "num_ctx": 8192}
    if num_predict:
        options["num_predict"] = num_predict
    payload = {
        "model": MODEL, "prompt": prompt, "images": [img_b64],
        "stream": False, "options": options,
    }
    req = urllib.request.Request(
        OLLAMA_URL, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        result = json.loads(resp.read())
    return result.get("response", "")


def render_page(pdf_path, page_num, out_dir):
    """Render a single page to a uniquely-prefixed file so repeated calls
    into the same out_dir (as the locate/extract loops do) never collide or
    get picked up by a stale glob - each call's output is named and returned
    explicitly, never inferred by globbing the directory afterward (a glob
    picks up every page rendered so far, not just this call's)."""
    prefix = out_dir / f"p{page_num}"
    subprocess.run(
        ["pdftoppm", "-f", str(page_num), "-l", str(page_num), "-r", str(RENDER_DPI),
         "-png", str(pdf_path), str(prefix)],
        capture_output=True,
    )
    matches = sorted(out_dir.glob(f"p{page_num}-*.png"))
    return matches[0] if matches else None


def locate_toc_pages(pdf_path, page_count, tmp_dir):
    """Cheap classify-per-page scan with early exit once a found run ends.
    Returns (list_of_1indexed_pages_or_None, log_of_(page,is_toc,raw))."""
    n = min(MAX_LOCATE_PAGES, page_count)
    log = []
    hits = []
    in_run = False
    for i in range(1, n + 1):
        img = render_page(pdf_path, i, tmp_dir)
        if not img:
            continue
        raw = ollama_call(img, CLASSIFY_PROMPT, num_predict=10).strip().upper()
        is_toc = raw.startswith("YES")
        log.append((i, is_toc, raw))
        if is_toc:
            hits.append(i)
            in_run = True
        elif in_run:
            # a YES-run just ended; ToCs are contiguous, stop scanning further
            break

    if not hits:
        return None, log
    return list(range(hits[0], hits[-1] + 1)), log


def parse_extraction(raw_response):
    """Strip markdown code fences if present, parse the JSON array. Returns
    (list_of_dicts, error_or_None)."""
    text = raw_response.strip()
    m = re.search(r"```(?:json)?\s*(\[.*\])\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        m = re.search(r"(\[.*\])", text, re.S)
        if m:
            text = m.group(1)
    try:
        data = json.loads(text)
        if not isinstance(data, list):
            return None, f"parsed JSON is not a list: {type(data)}"
        return data, None
    except json.JSONDecodeError as e:
        return None, f"JSON parse error: {e}"


def normalize_title(title_raw):
    """Spec §6.7: lowercase, strip punctuation, strip a leading article,
    collapse whitespace. Known gap (spec §8): doesn't handle parenthetical
    leading articles like "(A) Breeze From Alabama" - only a plain leading
    word. Left as-is deliberately; refining this is a later pass, same as
    proofreading."""
    t = title_raw.lower().strip()
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    for article in LEADING_ARTICLES:
        if t.startswith(article):
            t = t[len(article):]
            break
    return t.strip()


def normalize_for_dedup(s):
    """Lighter than normalize_title - no leading-article stripping, just
    lowercase/punctuation/whitespace, so the dedup key isn't entangled with
    title_normalized's own known quirks. Used to build an order-independent
    key (spec §10.9-10.10): sorted, normalized (title_raw, source_note)
    values joined, so a flat-index entry and a grouped-index entry
    representing the same song (values swapped between fields) collapse to
    the same key regardless of which field held which value."""
    if not s:
        return None
    t = s.lower().strip()
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t or None


def compute_dedup_key(title_raw, source_note):
    parts = sorted(p for p in [normalize_for_dedup(title_raw), normalize_for_dedup(source_note)] if p)
    return "|".join(parts)


def already_processed(conn, book_id):
    row = conn.execute(
        "SELECT extraction_status FROM books WHERE book_id = ?", (book_id,)
    ).fetchone()
    return row and row[0] is not None


def process_book(conn, book_id, file_path, dry_run, verbose_log):
    pdf_path = PROJECT_DIR / file_path
    if not pdf_path.exists():
        # Distinct from a real processing error: the file was removed/moved from
        # disk sometime after smi_seed_books.py ran (library actively curated
        # between seed and extraction) - not a pipeline bug. Confirmed real case
        # 2026-09-19: "Low Male Voice Repertoire..." vanished from Books/ entirely.
        print(f"  -> file missing on disk (seeded {book_id[:8]}..., not found at {pdf_path.name})")
        if not dry_run:
            conn.execute(
                "UPDATE books SET extraction_status = 'file_missing' WHERE book_id = ?",
                (book_id,),
            )
            conn.commit()
        return "file_missing", None

    page_count_row = conn.execute(
        "SELECT page_count FROM books WHERE book_id = ?", (book_id,)
    ).fetchone()
    page_count = page_count_row[0] if page_count_row and page_count_row[0] else MAX_LOCATE_PAGES

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        t0 = time.time()
        toc_pages, locate_log = locate_toc_pages(pdf_path, page_count, tmp_dir)
        locate_elapsed = time.time() - t0

        if verbose_log:
            for i, is_toc, raw in locate_log:
                print(f"    page {i}: {'YES' if is_toc else 'no '} [{raw}]")

        if not toc_pages:
            print(f"  -> no ToC found ({locate_elapsed:.1f}s)")
            if not dry_run:
                conn.execute(
                    "UPDATE books SET has_toc = 0, extraction_status = 'no_toc_found', toc_pages = NULL WHERE book_id = ?",
                    (book_id,),
                )
                conn.commit()
            return "no_toc_found", None

        print(f"  -> ToC located at page(s) {toc_pages} ({locate_elapsed:.1f}s)")

        # Re-render the located page(s) fresh (locate_toc_pages rendered one at a
        # time into a scope that's gone) and extract from each, merging results.
        all_entries = []
        any_parse_error = False
        for page_num in toc_pages:
            img = render_page(pdf_path, page_num, tmp_dir)
            if not img:
                continue
            t1 = time.time()
            raw_response = ollama_call(img, EXTRACT_PROMPT)
            extract_elapsed = time.time() - t1
            entries, err = parse_extraction(raw_response)
            print(f"     page {page_num} extract: {extract_elapsed:.1f}s, "
                  f"{len(entries) if entries else 0} entries" + (f", ERROR: {err}" if err else ""))
            if err:
                any_parse_error = True
                continue
            all_entries.extend(entries)

        if not all_entries:
            status = "error" if any_parse_error else "illegible"
            print(f"  -> {status}: no usable entries extracted")
            if not dry_run:
                conn.execute(
                    "UPDATE books SET has_toc = 1, extraction_status = ?, toc_pages = ? WHERE book_id = ?",
                    (status, json.dumps(toc_pages), book_id),
                )
                conn.commit()
            return status, None

        # Some entries came back, but at least one page's JSON failed to parse
        # (seen for real on dense pages, ~140-200+ entries - likely an output-
        # length/truncation issue, not investigated further yet): that page's
        # entries are lost, not just malformed. Distinguish from a clean
        # extraction so this is discoverable later, not silently masked by an
        # otherwise-successful book status.
        final_status = "extracted_partial" if any_parse_error else "extracted"

        if dry_run:
            print(f"  -> [DRY RUN] would write {len(all_entries)} works rows ({final_status})")
            return final_status, all_entries

        now = datetime.now(timezone.utc).isoformat()
        written = 0
        for entry in all_entries:
            title_raw = (entry.get("title_raw") or "").strip()
            if not title_raw:
                continue
            needs_review = 0
            if title_raw.startswith("[LOW-CONF]"):
                title_raw = title_raw.replace("[LOW-CONF]", "", 1).strip()
                needs_review = 1
            source_note = entry.get("source_note")
            if source_note in (None, "null", "None", ""):
                source_note = None

            work_id = str(uuid.uuid4())
            dedup_key = compute_dedup_key(title_raw, source_note)
            try:
                conn.execute("""
                    INSERT INTO works (
                        work_id, book_id, title_raw, title_normalized, source_note,
                        work_type, source_tier, confidence, needs_review, created_at,
                        dedup_key
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    work_id, book_id, title_raw, normalize_title(title_raw), source_note,
                    "song", "local_vision", None, needs_review, now,
                    dedup_key,
                ))
                written += 1
            except sqlite3.IntegrityError:
                pass  # duplicate (book_id, dedup_key) - order-independent idempotency, §10.9-10.10, skip silently

        conn.execute(
            "UPDATE books SET has_toc = 1, extraction_status = ?, toc_pages = ? WHERE book_id = ?",
            (final_status, json.dumps(toc_pages), book_id),
        )
        conn.commit()
        print(f"  -> wrote {written} works rows" + (" (PARTIAL - see log above for which page failed)" if final_status == "extracted_partial" else ""))
        return final_status, all_entries


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", required=True, help="Path relative to Sheet Music Box, e.g. 'Books'")
    ap.add_argument("--limit", type=int, default=None, help="Process at most N books (for testing)")
    ap.add_argument("--dry-run", action="store_true", help="Locate + extract but don't write to DB")
    ap.add_argument("--verbose-locate", action="store_true", help="Print per-page locate classification")
    args = ap.parse_args()

    target_folder = LIBRARY / args.folder
    if not target_folder.exists():
        print(f"Folder not found: {target_folder}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    rel_prefix = str(target_folder.relative_to(PROJECT_DIR))
    rows = conn.execute(
        "SELECT book_id, file_path, title FROM books WHERE file_path LIKE ? ORDER BY file_path",
        (rel_prefix + "%",),
    ).fetchall()

    print(f"Found {len(rows)} books in DB under {args.folder}")

    to_process = [r for r in rows if not already_processed(conn, r[0])]
    print(f"{len(to_process)} not yet processed (skipping {len(rows) - len(to_process)} already done)")

    if args.limit:
        to_process = to_process[:args.limit]
        print(f"Limiting to first {len(to_process)}")

    status_counts = {}
    t_start = time.time()
    for i, (book_id, file_path, title) in enumerate(to_process, 1):
        print(f"[{i}/{len(to_process)}] {title or file_path}")
        try:
            status, _ = process_book(conn, book_id, file_path, args.dry_run, args.verbose_locate)
        except Exception as e:
            import traceback
            print(f"  -> EXCEPTION: {type(e).__name__}: {e}")
            traceback.print_exc()
            status = "error"
            if not args.dry_run:
                conn.execute(
                    "UPDATE books SET extraction_status = 'error' WHERE book_id = ?", (book_id,)
                )
                conn.commit()
        status_counts[status] = status_counts.get(status, 0) + 1

    elapsed = time.time() - t_start
    print()
    print("=== Summary ===")
    for status, count in sorted(status_counts.items(), key=lambda x: -x[1]):
        print(f"  {status:20s} {count}")
    print(f"Total time: {elapsed:.1f}s ({elapsed/max(len(to_process),1):.1f}s/book avg)")
    conn.close()


if __name__ == "__main__":
    main()
