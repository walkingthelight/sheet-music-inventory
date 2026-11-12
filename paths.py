"""Filesystem locations for the sheet-music inventory.

PROJECT_DIR holds the data the scripts read and write: the `Sheet Music Box` PDF library, `sheet_music.db`, and the legacy
inventory files used for seeding. Data never lives in this repo. Edit the default below to match your machine, or point
everything at a scratch copy with the SMI_PROJECT_DIR environment variable:

    SMI_PROJECT_DIR=/tmp/smi_scratch python3 smi_extract_works.py --folder "Books" --dry-run
"""
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

PROJECT_DIR = Path(os.environ.get(
    "SMI_PROJECT_DIR",
    "/Users/carlosdeleon/_Claude Working Folder/projects in work/sheet_music_inventory",
))
