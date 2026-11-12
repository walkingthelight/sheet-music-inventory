# sheet-music-inventory

A table-of-contents inventory for a library of sheet-music PDFs. Each book gets a `books` row; each song or piece found in a
book's ToC gets a `works` row, in a single SQLite database (`schema.sql`). Design and rationale are in
`docs/sheet-music-toc-inventory-spec.md`.

## Scripts

| Script | Status | What it does |
|---|---|---|
| `smi_extract_works.py` | active | Locate the ToC page(s) in each book and extract its songs into `works`, using a local vision model (qwen2.5vl via Ollama). Folder-driven, resumable. |
| `smi_seed_books.py` | one-time, superseded | Seed the `books` table from the library file tree, carrying over metadata from the legacy v2 spreadsheet. Run once against the real library; kept for the record. |

```
python3 smi_seed_books.py --dry-run
python3 smi_extract_works.py --folder "Books" --limit 5 --dry-run
```

## Setup

- `pip install -r requirements.txt`
- `pdftoppm` (poppler) and Ollama with `qwen2.5vl:7b` for extraction
- Data folder: edit `paths.py` or set `SMI_PROJECT_DIR`. The PDFs, database and spreadsheets are never stored in this repo.

Split out of the Personal Archaeology scripts repo with its history preserved. The earlier vision-based pipeline was
retired and stays in that repo's `_deprecated/`.
