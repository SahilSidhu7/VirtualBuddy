"""Every VirtualBuddy block, for scripts the agent writes:

    from vblib import list_files, file_hash, recycle_files

Shipped blocks plus the ones the user approved, loaded from
`~/.virtualbuddy/library/`. When the forge is testing blocks it has not
saved yet, `VB_LIBRARY_PENDING` points at their staging folder and they are
loaded too.
"""
import os as _os
from pathlib import Path as _Path

from vb import library as _library

_pending = _os.environ.get("VB_LIBRARY_PENDING")
globals().update(_library.load(pending=_Path(_pending) if _pending else None))
