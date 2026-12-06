"""Retention policy for generated artifacts in the state directory.

Only files matching known service-generated prefixes are considered. Nothing is
deleted unless ``apply=True``; startup defaults to a dry run so an operator can
see the impact before enabling cleanup.
"""
from __future__ import annotations

from pathlib import Path


DEFAULT_PATTERNS = ("android-*.png", "ocr-*.jpg", "locate-*.jpg", "capture-*.png")


def prune_state_dir(state_dir: str | Path, *, keep: int = 24,
                    patterns: tuple[str, ...] = DEFAULT_PATTERNS,
                    apply: bool = False) -> dict:
    root = Path(state_dir)
    candidates: list[tuple[float, Path]] = []
    seen: set[Path] = set()
    for pattern in patterns:
        for path in root.glob(pattern):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    limit = max(0, int(keep))
    stale = [path for _mtime, path in candidates[limit:]]
    removed = 0
    freed = 0
    if apply:
        for path in stale:
            try:
                size = path.stat().st_size
                path.unlink()
                removed += 1
                freed += size
            except OSError:
                continue
    return {"scanned": len(candidates), "keep": limit,
            "candidates": len(stale), "removed": removed,
            "freed_bytes": freed}


def trim_logs(directory: str | Path, *, max_bytes: int = 1_000_000,
              apply: bool = False) -> dict:
    """Keep only the tail of oversized ``*.log`` files in one directory."""
    root = Path(directory)
    limit = max(0, int(max_bytes))
    scanned = 0
    trimmed = 0
    freed = 0
    for path in root.glob("*.log"):
        if not path.is_file():
            continue
        scanned += 1
        try:
            size = path.stat().st_size
            if size <= limit:
                continue
            if not apply:
                trimmed += 1
                continue
            with path.open("rb") as handle:
                handle.seek(size - limit)
                tail = handle.read()
            temp = path.with_name(path.name + ".tmp")
            temp.write_bytes(tail)
            temp.replace(path)
            trimmed += 1
            freed += size - limit
        except OSError:
            continue
    return {"scanned": scanned, "trimmed": trimmed, "freed_bytes": freed}
