"""Unit tests for DownloadValidator and DownloadBackendFactory."""

from __future__ import annotations

from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.factory import DownloadBackendFactory
from app.engine.backends.hls_dash import DASHBackend, HLSBackend, MuxBackend
from app.engine.backends.youtube import YouTubeBackend
from app.engine.validation.download_validator import DownloadValidator


def _make_download(url: str, tmp_path: Path, media_type: str | None = None, total_size: int = 0) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse(url),
        destination_directory=tmp_path,
        filename="video.mp4",
        media_type=media_type,
        total_size=total_size,
    )


def test_validator_rejects_empty_html_and_manifest_files(tmp_path: Path) -> None:
    dl = _make_download("https://example.com/video.mp4", tmp_path)
    out = dl.final_path

    # Empty file
    out.write_bytes(b"")
    assert not DownloadValidator.validate(dl, out).ok

    # HTML error page
    out.write_bytes(b"<!DOCTYPE html><html><body>403 Forbidden</body></html>")
    res_html = DownloadValidator.validate(dl, out)
    assert not res_html.ok
    assert "HTML" in res_html.reason

    # Raw HLS manifest saved as .mp4
    out.write_bytes(b"#EXTM3U\n#EXT-X-VERSION:3\n")
    res_m3u8 = DownloadValidator.validate(dl, out)
    assert not res_m3u8.ok
    assert "manifest" in res_m3u8.reason

    # Valid binary media
    out.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100)
    assert DownloadValidator.validate(dl, out).ok


def test_backend_factory_selects_appropriate_backend(tmp_path: Path) -> None:
    assert DownloadBackendFactory.select(_make_download("https://example.com/file.mp4", tmp_path)) is None
    assert isinstance(
        DownloadBackendFactory.select(_make_download("https://example.com/master.m3u8", tmp_path, "HLS")),
        HLSBackend,
    )
    assert isinstance(
        DownloadBackendFactory.select(_make_download("https://example.com/manifest.mpd", tmp_path, "DASH")),
        DASHBackend,
    )
    assert isinstance(
        DownloadBackendFactory.select(_make_download("https://www.youtube.com/watch?v=dQw4w9WgXcQ", tmp_path, "YOUTUBE")),
        YouTubeBackend,
    )
    dl_mux = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://rr1.googlevideo.com/videoplayback?mime=video/mp4"),
        destination_directory=tmp_path,
        filename="mux.mp4",
        media_type="PROGRESSIVE",
        companion_audio_url="https://rr1.googlevideo.com/videoplayback?mime=audio/mp4",
    )
    assert isinstance(DownloadBackendFactory.select(dl_mux), MuxBackend)
