"""Local filesystem FIT source (Syncthing, rclone, rsync, manual exports)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import List

from . import FitItem


def _mtime_iso_utc(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LocalFitSource:
    """Reads ``*.fit`` / ``*.FIT`` files from a local directory tree."""

    source_name = "local"

    def __init__(self, directory: str | Path, *, recursive: bool = True) -> None:
        self.directory = Path(directory).expanduser().resolve()
        self.recursive = recursive

    def list_items(self) -> List[FitItem]:
        if not self.directory.exists():
            raise FileNotFoundError(f"local FIT directory does not exist: {self.directory}")
        if not self.directory.is_dir():
            raise NotADirectoryError(f"local FIT path is not a directory: {self.directory}")

        candidates = self.directory.rglob("*") if self.recursive else self.directory.iterdir()
        items: List[FitItem] = []
        for path in sorted(candidates):
            if not path.is_file() or path.suffix.lower() != ".fit":
                continue
            resolved = path.resolve()
            try:
                rel = resolved.relative_to(self.directory)
            except ValueError:
                continue
            st = resolved.stat()
            rel_posix = rel.as_posix()
            items.append(
                FitItem(
                    source_key=f"local:{rel_posix}",
                    source=self.source_name,
                    remote_id=rel_posix,
                    filename=path.name,
                    size_bytes=int(st.st_size),
                    remote_mtime=_mtime_iso_utc(st.st_mtime),
                )
            )
        return items

    def fetch_bytes(self, item: FitItem) -> bytes:
        if not item.remote_id:
            raise ValueError(f"local FitItem missing remote_id: {item.source_key}")
        target = (self.directory / item.remote_id).resolve()
        try:
            target.relative_to(self.directory)
        except ValueError as exc:
            raise ValueError(f"refusing to read outside local FIT directory: {item.remote_id}") from exc
        return target.read_bytes()
