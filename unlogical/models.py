"""Data models (pure Python)."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

SOURCE_LABELS = {"youtube": "YouTube", "soundcloud": "SoundCloud", "url": "Direct link"}


@dataclass
class Track:
    title: str
    url: str
    uploader: str = "Unknown"
    duration: int | None = None
    thumbnail: str | None = None
    source: str = "youtube"
    id: str = ""
    requester_id: int = 0
    requester_name: str = ""
    autoplayed: bool = False
    is_live: bool = False
    # runtime-only fields (never persisted)
    stream_url: str | None = field(default=None, repr=False)
    http_headers: dict[str, str] = field(default_factory=dict, repr=False)
    resolved_at: float = 0.0

    @property
    def uid(self) -> str:
        """Stable identity used for favourites / de-duplication."""
        if self.id:
            return f"{self.source}:{self.id}"
        return "url:" + hashlib.sha1(self.url.encode("utf-8")).hexdigest()[:16]

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source.title())

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "uploader": self.uploader,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
            "source": self.source,
            "id": self.id,
            "requester_id": self.requester_id,
            "requester_name": self.requester_name,
            "autoplayed": self.autoplayed,
            "is_live": self.is_live,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Track":
        return cls(
            title=str(data.get("title") or "Unknown title"),
            url=str(data.get("url") or ""),
            uploader=str(data.get("uploader") or "Unknown"),
            duration=data.get("duration"),
            thumbnail=data.get("thumbnail"),
            source=str(data.get("source") or "youtube"),
            id=str(data.get("id") or ""),
            requester_id=int(data.get("requester_id") or 0),
            requester_name=str(data.get("requester_name") or ""),
            autoplayed=bool(data.get("autoplayed", False)),
            is_live=bool(data.get("is_live", False)),
        )

    def clone(self, **changes: Any) -> "Track":
        data = self.to_dict()
        data.update(changes)
        return Track.from_dict(data)
