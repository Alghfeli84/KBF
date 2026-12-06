"""Known-good copies of each terminal's settings, EAs and charts, to put things back as they were.

Only the parts that define how a terminal is set up are copied; price history, tester
caches and logs are left out, so a snapshot stays small and restoring it is quick.
"""
from __future__ import annotations

import shutil
import zipfile
from datetime import datetime
from pathlib import Path

from .terminals import Terminal

INCLUDE_TOP = ["config", "profiles", "templates"]
INCLUDE_MQL = ["Experts", "Indicators", "Scripts", "Include", "Libraries", "Presets", "Files", "Images"]
MAX_FILE_MB = 50


def _files_to_copy(t: Terminal):
    root = Path(t.data_dir)
    folders = [root / d for d in INCLUDE_TOP] + [t.mql_dir / d for d in INCLUDE_MQL]
    for folder in folders:
        if not folder.is_dir():
            continue
        for f in folder.rglob("*"):
            if f.is_file() and f.stat().st_size <= MAX_FILE_MB * 1024 * 1024:
                yield f, f.relative_to(root)


def take(t: Terminal, snap_dir: Path, keep: int, label: str = "auto") -> str:
    dest = snap_dir / t.id
    dest.mkdir(parents=True, exist_ok=True)
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{label}.zip"
    count = 0
    with zipfile.ZipFile(dest / name, "w", zipfile.ZIP_DEFLATED) as z:
        for f, rel in _files_to_copy(t):
            try:
                z.write(f, rel.as_posix())
                count += 1
            except (OSError, PermissionError):
                continue  # file locked by the terminal; skip it
    _prune(dest, keep)
    return f"snapshot {name} of '{t.name}' ({count} files)"


def _prune(dest: Path, keep: int):
    zips = sorted(dest.glob("*.zip"))
    for old in zips[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)


def list_for(t: Terminal, snap_dir: Path) -> list[str]:
    d = snap_dir / t.id
    return sorted((p.name for p in d.glob("*.zip")), reverse=True) if d.is_dir() else []


def restore(t: Terminal, snap_dir: Path, name: str | None = None) -> str:
    """Caller must stop the terminal first. Current files are saved as a 'before-restore' snapshot."""
    names = list_for(t, snap_dir)
    if not names:
        return f"no snapshot exists for '{t.name}'"
    name = name or next((n for n in names if not n.endswith("before-restore.zip")), names[0])
    if name not in names:
        return f"snapshot {name} not found for '{t.name}'"
    take(t, snap_dir, keep=10_000, label="before-restore")
    root = Path(t.data_dir)
    with zipfile.ZipFile(snap_dir / t.id / name) as z:
        for member in z.namelist():
            target = (root / member).resolve()
            if root.resolve() not in target.parents:
                continue  # never write outside the terminal's folder
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    return f"restored '{t.name}' from {name}"
