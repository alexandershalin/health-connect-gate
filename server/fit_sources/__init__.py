"""FitSource interface shared by local directory and Google Drive backends."""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Protocol


@dataclass(frozen=True)
class FitItem:
    """Metadata for one candidate FIT file returned by a source."""

    source_key: str
    source: str
    remote_id: Optional[str]
    filename: str
    size_bytes: int
    remote_mtime: Optional[str] = None


class FitSource(Protocol):
    """Abstract source of FIT workout files."""

    source_name: str

    def list_items(self) -> List[FitItem]:
        """Return metadata for available FIT files."""
        ...

    def fetch_bytes(self, item: FitItem) -> bytes:
        """Download or read raw bytes for a single FIT item."""
        ...
