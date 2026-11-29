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
                  "what does this spreadsheet say", "what does this document say",
                  "summarise this file", "open and read this docx"],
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


def search_in_files(folder: str, text: str, pattern: str = "*",
                    recursive: bool = True, max_results: int = 50) -> list[dict]:
    """Lines containing `text` (case-insensitive) in files under a folder.

    Documents (pdf, docx, xlsx, pptx) are searched through `read_text`.
    Returns [{"path", "line", "snippet"}]."""
    needle = text.lower()
    hits = []
    docs = {".pdf", ".docx", ".xlsx", ".xlsm", ".pptx"}
    for path in list_files(folder, pattern, recursive=recursive):
        p = Path(path)
        try:
            if p.suffix.lower() in docs:
                content = read_text(path, max_chars=200000)
            elif p.stat().st_size > 5_000_000:
                continue
            else:
                content = p.read_text("utf-8", errors="ignore")
        except OSError:
            continue
        for n, line in enumerate(content.splitlines(), 1):
            if needle in line.lower():
                hits.append({"path": path, "line": n, "snippet": line.strip()[:160]})
                if len(hits) >= max_results:
                    return hits
    return hits


def find_duplicate_files(folder: str, recursive: bool = True,
                         pattern: str = "*") -> list[list[str]]:
    """Groups of files with identical content. Sizes are compared first, so
    only files that could be duplicates are hashed."""
    by_size: dict[int, list[str]] = {}
    for path in list_files(folder, pattern, recursive=recursive):
        try:
            by_size.setdefault(os.path.getsize(path), []).append(path)
        except OSError:
            continue
    groups = []
    for paths in by_size.values():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[str]] = {}
        for path in paths:
            by_hash.setdefault(file_hash(path), []).append(path)
        groups += [sorted(g) for g in by_hash.values() if len(g) > 1]
    return groups


CATEGORIES = {
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".svg", ".ico"},
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".md"},
    "Spreadsheets": {".xls", ".xlsx", ".csv", ".ods"},
    "Presentations": {".ppt", ".pptx", ".odp"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "Installers": {".exe", ".msi", ".msix"},
    "Audio": {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"},
    "Video": {".mp4", ".mkv", ".mov", ".avi", ".webm"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".java", ".c", ".cpp"},
}


def file_category(path: str) -> str:
    """Images, Documents, Spreadsheets, Archives… or Other, by extension."""
    ext = Path(path).suffix.lower()
    return next((cat for cat, exts in CATEGORIES.items() if ext in exts), "Other")


def _undo_log() -> Path:
    """Where the last batch of moves is recorded. Tests point it into their
    own temp folder (VB_UNDO_LOG), so they neither race each other nor
    overwrite the user's real undo history."""
    override = os.environ.get("VB_UNDO_LOG")
    if override:
        return Path(override)
    from vb import config
    return config.data_dir("library") / "undo.json"


def organize_by_type(folder: str, apply: bool = False) -> dict:
    """Sort a folder's loose files into subfolders by type.

    With apply=False (the default) nothing moves: it returns the plan,
    {"Images": [...], "Documents": [...]}. With apply=True it moves them and
    records the moves, so `undo_last_moves()` can put everything back."""
    root = _expand(folder)
    plan: dict[str, list[str]] = {}
    for path in list_files(str(root)):
        plan.setdefault(file_category(path), []).append(path)
    if not apply:
        return plan
    moves = []
    for category, paths in plan.items():
        for src, dest in zip(paths, move_files(paths, str(root / category))):
            moves.append([src, dest])
    import json
    _undo_log().write_text(json.dumps(moves), "utf-8")
    return {cat: len(paths) for cat, paths in plan.items()}


def undo_last_moves() -> int:
    """Put back the files the last `organize_by_type` or `bulk_rename` moved."""
    import json
    try:
        moves = json.loads(_undo_log().read_text("utf-8"))
    except (OSError, ValueError):
        return 0
    back = 0
    for src, dest in reversed(moves):
        if Path(dest).exists() and not Path(src).exists():
            Path(src).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(dest, src)
            back += 1
    _undo_log().unlink(missing_ok=True)
    return back


def bulk_rename(paths: list[str], template: str, start: int = 1,
                apply: bool = False) -> list[list[str]]:
    """Rename files from a template. Fields: {n} counter, {stem} old name,
    {ext} extension with the dot, {date} file date (YYYY-MM-DD).
    "Holiday {n:03}{ext}" gives Holiday 001.jpg, Holiday 002.jpg…

    With apply=False it only returns [[old, new], …]; with apply=True it
    renames (never overwriting) and records an undo log."""
    pairs = []
    for i, path in enumerate(paths, start):
        p = _expand(path)
        date = time.strftime("%Y-%m-%d", time.localtime(p.stat().st_mtime))
        name = template.format(n=i, stem=p.stem, ext=p.suffix, date=date)
        target = p.with_name(name)
        pairs.append([str(p), str(_unique(target) if apply else target)])
    if apply:
        import json
        for old, new in pairs:
            os.rename(old, new)
        _undo_log().write_text(json.dumps(pairs), "utf-8")
    return pairs


def zip_files(paths: list[str], archive: str) -> str:
    """Pack files (and folders) into a .zip. Returns the archive path."""
    import zipfile
    target = _expand(archive)
    if target.suffix.lower() != ".zip":
        target = target.with_suffix(".zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for path in paths:
            p = _expand(path)
            if p.is_dir():
                for f in p.rglob("*"):
                    if f.is_file():
                        z.write(f, f.relative_to(p.parent))
            else:
                z.write(p, p.name)
    return str(target)


def unzip(archive: str, dest_folder: str = "") -> list[str]:
    """Extract a .zip, by default into a folder named after it. Entries that
    would land outside the destination ("../..") are skipped."""
    import zipfile
    src = _expand(archive)
    dest = (_expand(dest_folder) if dest_folder else src.with_suffix("")).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    with zipfile.ZipFile(src) as z:
        for member in z.namelist():
            target = (dest / member).resolve()
            if dest not in target.parents and target != dest:
                continue
            z.extract(member, dest)
            if not member.endswith("/"):
                out.append(str(target))
    return out


def convert_image(path: str, to_format: str = "png", max_side: int | None = None,
                  dest_folder: str = "") -> str:
    """Convert an image to another format, optionally shrinking its longest
    side. Writes next to the original unless dest_folder is given."""
    from PIL import Image
    src = _expand(path)
    fmt = to_format.lower().lstrip(".").replace("jpg", "jpeg")
    folder = _expand(dest_folder) if dest_folder else src.parent
    folder.mkdir(parents=True, exist_ok=True)
    ext = ".jpg" if fmt == "jpeg" else f".{fmt}"
    target = _unique(folder / f"{src.stem}{ext}")
    with Image.open(src) as img:
        if max_side:
            img.thumbnail((max_side, max_side))
        if fmt == "jpeg" and img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")
        img.save(target, fmt.upper())
    return str(target)


def images_to_pdf(paths: list[str], output: str) -> str:
    """One PDF with one image per page, in the order given."""
    from PIL import Image
    pages = []
    for path in paths:
        with Image.open(_expand(path)) as img:
            pages.append(img.convert("RGB"))
    target = _expand(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    pages[0].save(target, "PDF", save_all=True, append_images=pages[1:])
    return str(target)


def merge_pdfs(paths: list[str], output: str) -> str:
    """Join PDFs into one, in the order given."""
    from pypdf import PdfWriter
    writer = PdfWriter()
    for path in paths:
        writer.append(str(_expand(path)))
    target = _expand(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as fh:
        writer.write(fh)
    return str(target)


def backup_folder(folder: str, dest_root: str) -> str:
    """Copy a whole folder to dest_root/<name>-YYYY-MM-DD-HHMM. Returns it."""
    src = _expand(folder)
    target = _unique(_expand(dest_root) / f"{src.name}-{time.strftime('%Y-%m-%d-%H%M')}")
    shutil.copytree(src, target)
    return str(target)


PHRASES.update({
    "search_in_files": ["find files that mention invoice", "which documents contain this word",
                        "search inside my files for"],
    "find_duplicate_files": ["find duplicate files", "which files are duplicates",
                             "show me duplicate photos"],
    "organize_by_type": ["organise my downloads by type", "sort this folder into subfolders",
                         "tidy up my desktop by file type"],
    "undo_last_moves": ["undo that", "put the files back where they were"],
    "bulk_rename": ["rename these photos holiday 1 2 3", "rename all the files in a folder"],
    "zip_files": ["zip this folder", "compress these files"],
    "unzip": ["unzip this", "extract the archive"],
    "convert_image": ["convert this image to png", "make this picture smaller",
                      "turn heic into jpg"],
    "images_to_pdf": ["make a pdf from these images", "combine photos into a pdf"],
    "merge_pdfs": ["merge these pdfs", "combine pdf files"],
    "backup_folder": ["back up this folder", "make a copy of my documents"],
    "file_category": ["what kind of file is this"],
})

# Shipped blocks that change things on disk ask first. organize_by_type and
# bulk_rename preview by default, but their arguments are filled by a model
# from the request — "organise my downloads" reasonably becomes apply=True —
# so they ask too. A preview costs one click; an unasked move costs trust.
DANGER = {"move_files", "recycle_files", "undo_last_moves", "organize_by_type",
          "bulk_rename"}


def _w(name: str, text: str) -> str:
    return f"open(os.path.join(TMP, {name!r}), 'w').write({text!r})"


# One test per block, run by tools/tasktest.py and the forge's harness:
# `setup` builds files under TMP, `call` runs the block, `expect` checks it.
TESTS = {
    "list_files": {"setup": "\n".join(_w(n, n) for n in ("a.txt", "b.md", "c.txt")),
                   "call": "list_files(TMP, '*.txt')",
                   "expect": "sorted(os.path.basename(p) for p in result) == ['a.txt', 'c.txt']"},
    "file_hash": {"setup": _w("x.txt", "abc"),
                  "call": "file_hash(os.path.join(TMP, 'x.txt'))",
                  "expect": "result.startswith('ba7816bf')"},
    "folder_size": {"setup": _w("x.txt", "12345"), "call": "folder_size(TMP)",
                    "expect": "result['bytes'] == 5 and result['files'] == 1"},
    "read_text": {"imports": "import docx",
                  "setup": "d = docx.Document()\nd.add_paragraph('quarterly invoice')\n"
                           "d.save(os.path.join(TMP, 'n.docx'))",
                  "call": "read_text(os.path.join(TMP, 'n.docx'))",
                  "expect": "'quarterly invoice' in result"},
    "make_folder": {"call": "make_folder(os.path.join(TMP, 'a', 'b'))",
                    "expect": "os.path.isdir(result)"},
    "move_files": {"setup": _w("m.txt", "1"),
                   "call": "move_files([os.path.join(TMP, 'm.txt')], os.path.join(TMP, 'out'))",
                   "expect": "os.path.exists(result[0]) and not os.path.exists(os.path.join(TMP, 'm.txt'))"},
    "copy_files": {"setup": _w("c.txt", "1") + "\nos.makedirs(os.path.join(TMP, 'out'))\n"
                   "open(os.path.join(TMP, 'out', 'c.txt'), 'w').write('old')",
                   "call": "copy_files([os.path.join(TMP, 'c.txt')], os.path.join(TMP, 'out'))",
                   "expect": "result[0].endswith('c (2).txt') and "
                             "open(os.path.join(TMP, 'out', 'c.txt')).read() == 'old'"},
    "recycle_files": {"setup": _w("r.txt", "1"),
                      "call": "recycle_files([os.path.join(TMP, 'r.txt')])",
                      "expect": "result == 1 and not os.path.exists(os.path.join(TMP, 'r.txt'))"},
    "search_in_files": {"setup": _w("s1.txt", "nothing here\nthe INVOICE total") + "\n" + _w("s2.txt", "none"),
                        "call": "search_in_files(TMP, 'invoice')",
                        "expect": "len(result) == 1 and result[0]['line'] == 2"},
    "find_duplicate_files": {"setup": "\n".join(_w(n, t) for n, t in
                                                (("a.txt", "same"), ("b.txt", "same"), ("c.txt", "diff"))),
                             "call": "find_duplicate_files(TMP)",
                             "expect": "len(result) == 1 and len(result[0]) == 2"},
    "file_category": {"call": "[file_category(n) for n in ('a.JPG', 'b.pdf', 'c.xyz')]",
                      "expect": "result == ['Images', 'Documents', 'Other']"},
    "organize_by_type": {"setup": "\n".join(_w(n, n) for n in ("p.jpg", "d.pdf", "e.csv")),
                         "call": "(organize_by_type(TMP), organize_by_type(TMP, apply=True), undo_last_moves())",
                         "expect": "set(result[0]) == {'Images', 'Documents', 'Spreadsheets'} and "
                                   "result[1]['Images'] == 1 and result[2] == 3 and "
                                   "os.path.exists(os.path.join(TMP, 'p.jpg'))"},
    "undo_last_moves": {"call": "undo_last_moves()", "expect": "result >= 0"},
    "bulk_rename": {"setup": _w("x.jpg", "1") + "\n" + _w("y.jpg", "2"),
                    "call": "bulk_rename(sorted(list_files(TMP)), 'Trip {n:02}{ext}', apply=True)",
                    "expect": "sorted(n for n in os.listdir(TMP) if not n.startswith('.')) "
                              "== ['Trip 01.jpg', 'Trip 02.jpg']"},
    "zip_files": {"setup": _w("z.txt", "zip me"),
                  "call": "unzip(zip_files([os.path.join(TMP, 'z.txt')], os.path.join(TMP, 'pack')))",
                  "expect": "len(result) == 1 and open(result[0]).read() == 'zip me'"},
    "unzip": {"setup": "import zipfile\nwith zipfile.ZipFile(os.path.join(TMP, 'a.zip'), 'w') as z:\n"
                       "    z.writestr('in.txt', 'inside')\n    z.writestr('../evil.txt', 'no')",
              "call": "unzip(os.path.join(TMP, 'a.zip'))",
              "expect": "[os.path.basename(p) for p in result] == ['in.txt']"},
    "convert_image": {"imports": "from PIL import Image",
                      "setup": "Image.new('RGBA', (400, 200), 'red').save(os.path.join(TMP, 'i.png'))",
                      "call": "convert_image(os.path.join(TMP, 'i.png'), 'jpg', max_side=100)",
                      "expect": "result.endswith('i.jpg') and "
                                "Image.open(result).size == (100, 50)"},
    "images_to_pdf": {"imports": "from PIL import Image\nimport pypdf",
                      "setup": "for n in ('1', '2'): Image.new('RGB', (50, 50)).save(os.path.join(TMP, n + '.png'))",
                      "call": "images_to_pdf([os.path.join(TMP, '1.png'), os.path.join(TMP, '2.png')], "
                              "os.path.join(TMP, 'o.pdf'))",
                      "expect": "len(pypdf.PdfReader(result).pages) == 2"},
    "merge_pdfs": {"imports": "from PIL import Image\nimport pypdf",
                   "setup": "for n in ('1', '2'): Image.new('RGB', (50, 50)).save(os.path.join(TMP, n + '.pdf'))",
                   "call": "merge_pdfs([os.path.join(TMP, '1.pdf'), os.path.join(TMP, '2.pdf')], "
                           "os.path.join(TMP, 'm.pdf'))",
                   "expect": "len(pypdf.PdfReader(result).pages) == 2"},
    "backup_folder": {"setup": "os.makedirs(os.path.join(TMP, 'src'))\n"
                               "open(os.path.join(TMP, 'src', 'f.txt'), 'w').write('1')",
                      "call": "backup_folder(os.path.join(TMP, 'src'), os.path.join(TMP, 'bk'))",
                      "expect": "os.path.exists(os.path.join(result, 'f.txt'))"},
}
