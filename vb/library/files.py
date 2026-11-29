"""File blocks. Small, general, composable — see `vb/library/__init__.py`.

Every block takes plain arguments and returns plain data (a list of paths, a
number, a dict), never a sentence. Turning data into an answer is the
caller's job, which is what lets one block serve many tasks.

Nothing here deletes for good: removal goes to the Recycle Bin.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
import time
from pathlib import Path

PHRASES = {
    "list_files": ["list the files in a folder", "which files are in my downloads",
                   "show pdfs older than a month in documents"],
    "file_hash": ["checksum of a file", "sha256 of this file"],
    "folder_size": ["how big is this folder", "size of my downloads folder"],
    "read_text": ["read this pdf", "get the text out of a word document",
                  "what does this spreadsheet say"],
    "move_files": ["move these files into a folder"],
    "copy_files": ["copy these files to a backup folder"],
    "recycle_files": ["send these files to the recycle bin"],
    "make_folder": ["create a folder", "make a new directory"],
}


def _expand(path: str) -> Path:
    """`~`, `%USERPROFILE%` and the usual folder names a person says."""
    raw = os.path.expandvars(os.path.expanduser(str(path).strip().strip('"')))
    named = {"downloads": "Downloads", "desktop": "Desktop", "documents":
             "Documents", "pictures": "Pictures", "music": "Music",
             "videos": "Videos"}
    if raw.lower() in named:
        return Path.home() / named[raw.lower()]
    return Path(raw)


def list_files(folder: str, pattern: str = "*", recursive: bool = False,
               older_than_days: float | None = None,
               newer_than_days: float | None = None,
               min_size_kb: float | None = None) -> list[str]:
    """Files in a folder matching a glob pattern, optionally by age and size.

    `pattern` may hold several globs separated by `;` ("*.jpg;*.png").
    Returns full paths, newest first."""
    root = _expand(folder)
    globs = [p.strip() for p in pattern.split(";") if p.strip()] or ["*"]
    walker = root.rglob("*") if recursive else root.glob("*")
    now = time.time()
    found = []
    for p in walker:
        try:
            if not p.is_file():
                continue
            if not any(fnmatch.fnmatch(p.name.lower(), g.lower()) for g in globs):
                continue
            st = p.stat()
        except OSError:
            continue
        age = (now - st.st_mtime) / 86400
        if older_than_days is not None and age < older_than_days:
            continue
        if newer_than_days is not None and age > newer_than_days:
            continue
        if min_size_kb is not None and st.st_size < min_size_kb * 1024:
            continue
        found.append((st.st_mtime, str(p)))
    return [path for _t, path in sorted(found, reverse=True)]


def file_hash(path: str, algorithm: str = "sha256") -> str:
    """Hex digest of a file's contents, read in chunks so size does not matter."""
    digest = hashlib.new(algorithm)
    with open(_expand(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def folder_size(folder: str) -> dict:
    """Total bytes and file count under a folder, recursively."""
    total = count = 0
    for p in _expand(folder).rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
                count += 1
        except OSError:
            continue
    return {"bytes": total, "files": count, "mb": round(total / 1048576, 2)}


def read_text(path: str, max_chars: int = 20000) -> str:
    """The text of a document: plain text, PDF, Word, Excel, PowerPoint, CSV.

    Each format's reader is imported only when needed, and a missing reader
    says which package would add it instead of failing obscurely."""
    p = _expand(path)
    ext = p.suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages)
        elif ext == ".docx":
            import docx
            text = "\n".join(par.text for par in docx.Document(str(p)).paragraphs)
        elif ext in (".xlsx", ".xlsm"):
            import openpyxl
            book = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
            rows = []
            for sheet in book.worksheets:
                rows.append(f"# {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    rows.append("\t".join("" if v is None else str(v) for v in row))
            text = "\n".join(rows)
        elif ext == ".pptx":
            import pptx
            text = "\n".join(shape.text for slide in pptx.Presentation(str(p)).slides
                             for shape in slide.shapes if getattr(shape, "has_text_frame", False))
        else:
            text = p.read_text("utf-8", errors="replace")
    except ImportError as exc:
        return f"[cannot read {ext} files: the {exc.name} package is not installed]"
    return text[:max_chars]


def make_folder(path: str) -> str:
    """Create a folder (and its parents). Returns the full path."""
    target = _expand(path)
    target.mkdir(parents=True, exist_ok=True)
    return str(target.resolve())


def _unique(dest: Path) -> Path:
    """`report.pdf` -> `report (2).pdf` when the name is taken. Never overwrite."""
    if not dest.exists():
        return dest
    n = 2
    while True:
        candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def move_files(paths: list[str], dest_folder: str) -> list[str]:
    """Move files into a folder, creating it if needed. Existing files are
    never overwritten; a clash gets a numbered name. Returns the new paths."""
    dest = Path(make_folder(dest_folder))
    moved = []
    for path in paths:
        src = _expand(path)
        target = _unique(dest / src.name)
        shutil.move(str(src), str(target))
        moved.append(str(target))
    return moved


def copy_files(paths: list[str], dest_folder: str) -> list[str]:
    """Copy files into a folder, creating it if needed. Never overwrites."""
    dest = Path(make_folder(dest_folder))
    copied = []
    for path in paths:
        src = _expand(path)
        target = _unique(dest / src.name)
        shutil.copy2(str(src), str(target))
        copied.append(str(target))
    return copied


def recycle_files(paths: list[str]) -> int:
    """Send files to the Recycle Bin (undoable). Returns how many went."""
    from send2trash import send2trash
    done = 0
    for path in paths:
        send2trash(str(_expand(path)))
        done += 1
    return done
