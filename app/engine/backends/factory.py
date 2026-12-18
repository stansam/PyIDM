"""Factory selecting the appropriate download backend for a Download entity."""

from __future__ import annotations

from urllib.parse import urlparse

from app.domain.downloads.entities.download import Download
from app.engine.backends.base import DownloadBackend
from app.engine.backends.hls_dash import DASHBackend, HLSBackend, MuxBackend
from app.engine.backends.youtube import YouTubeBackend


class DownloadBackendFactory:
    """Selects a specialized backend (HLS, DASH, YouTube) or None for standard progressive."""

    _YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "youtube-nocookie.com")

    @classmethod
    def select(cls, download: Download) -> DownloadBackend | None:
        """Return a specialized DownloadBackend, or None to use the standard progressive engine."""
        media_type = (download.media_type or "").upper()
        lower_url = download.url.raw.lower().split("?")[0]
        host = (urlparse(download.url.raw).hostname or "").lower()

        if media_type == "YOUTUBE" or (
            any(host == h or host.endswith(f".{h}") for h in cls._YOUTUBE_HOSTS)
            and "/videoplayback" not in lower_url
        ):
            return YouTubeBackend()

        if media_type == "HLS" or lower_url.endswith(".m3u8"):
            return HLSBackend()

        if media_type == "DASH" or lower_url.endswith(".mpd"):
            return DASHBackend()

        if download.companion_audio_url:
            return MuxBackend()

        return None
