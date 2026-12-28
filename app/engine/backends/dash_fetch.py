"""Real segment-level DASH downloader.

Resolves which Representation(s) to use (a video Representation, and a
separate audio Representation when the MPD splits them, as is typical for
DASH), then fetches each one's media:

- `SegmentTemplate`/`SegmentList` addressing: segment-by-segment, via the
  same shared engine HLS uses (`segment_fetch.py`).
- `SegmentBase` addressing (or no explicit addressing at all): the
  Representation is one byte-range-indexed resource, so it's fetched whole,
  reusing `mux_fetch.py`'s resumable single-URL fetch — structurally
  identical to a plain progressive download.

A separate audio Representation is muxed with the video one once both are
complete, exactly like `MuxBackend`.
"""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.engine.backends.base import BackendResult
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.backends.mux_fetch import fetch_progressive_stream
from app.engine.backends.segment_fetch import concat_segments, fetch_segments
from app.engine.media.manifest_parser import ManifestParser
from app.engine.media.media_segment_manifest import (
    MediaSegmentManifest,
    MediaSegmentManifestStorage,
)
from app.engine.media.segment_ref import MediaSegmentRef
from app.infrastructure.networking.http_stream_client import HttpStreamClient

_DASH_VARIANT_ID_PREFIX = "dash_"


def _fetch_text(url: str, headers: HttpHeaders, http_client: HttpStreamClient) -> str:
    chunks = list(http_client.stream_full(url, headers))
    return b"".join(chunks).decode("utf-8", errors="replace")


def _select_representation_ids(
    mpd_xml: str, mpd_url: str, variant_meta: dict[str, object] | None
) -> tuple[str, str | None]:
    """Return `(primary_rep_id, audio_rep_id_or_None)`.

    `primary_rep_id` is the video Representation when the MPD has one, else
    the (audio-only) Representation itself. `audio_rep_id` is set only when
    there's a separate audio Representation that needs muxing in afterward.
    Honors an explicit `variant_meta["id"]` (the `dash_<rep_id>` convention
    `ManifestParser.parse_dash()` already uses for the quality-picker UI)
    when it names a known video Representation; otherwise auto-picks the
    highest-bandwidth one (`parse_dash()` already sorts best-first).
    """
    variants = ManifestParser.parse_dash(mpd_xml, base_url=mpd_url)
    video_variants = [v for v in variants if not v.is_audio_only]
    audio_variants = [v for v in variants if v.is_audio_only]

    if not video_variants and not audio_variants:
        raise RuntimeError("DASH MPD declares no Representation.")

    if not video_variants:
        return audio_variants[0].id[len(_DASH_VARIANT_ID_PREFIX) :], None

    requested_id = variant_meta.get("id") if variant_meta else None
    if (
        isinstance(requested_id, str)
        and requested_id.startswith(_DASH_VARIANT_ID_PREFIX)
        and any(v.id == requested_id for v in video_variants)
    ):
        video_rep_id = requested_id[len(_DASH_VARIANT_ID_PREFIX) :]
    else:
        video_rep_id = video_variants[0].id[len(_DASH_VARIANT_ID_PREFIX) :]

    audio_rep_id = (
        audio_variants[0].id[len(_DASH_VARIANT_ID_PREFIX) :] if audio_variants else None
    )
    return video_rep_id, audio_rep_id


def _fetch_representation(
    representation_id: str,
    mpd_xml: str,
    mpd_url: str,
    output_path: Path,
    manifest_storage: MediaSegmentManifestStorage,
    download: Download,
    cancel_event: threading.Event,
    pause_event: threading.Event,
    http_client: HttpStreamClient,
    progress_reporter: ProgressReporter | None,
    live_cap_seconds: float | None,
) -> BackendResult:
    """Fetch one Representation's media into `output_path`."""
    parsed = ManifestParser.parse_dash_segments(mpd_xml, mpd_url, representation_id)

    if parsed is None:
        resource_url = ManifestParser.resolve_dash_representation_base_url(
            mpd_xml, mpd_url, representation_id
        )
        return fetch_progressive_stream(
            resource_url,
            output_path,
            cancel_event,
            pause_event,
            http_client,
            custom_headers=download.custom_headers,
            progress_reporter=progress_reporter,
            download=download,
        )

    manifest = manifest_storage.load(download.id)
    if manifest is None:
        manifest = MediaSegmentManifest(
            download_id=str(download.id),
            playlist_url=mpd_url,
            segments=parsed.segments,
            is_live=parsed.is_live,
        )
        manifest_storage.save(manifest)

    def _refresh() -> tuple[list[MediaSegmentRef], bool]:
        refreshed_xml = _fetch_text(mpd_url, download.custom_headers, http_client)
        refreshed = ManifestParser.parse_dash_segments(refreshed_xml, mpd_url, representation_id)
        if refreshed is None:
            return [], False
        return refreshed.segments, refreshed.is_live

    result = fetch_segments(
        manifest,
        manifest_storage,
        cancel_event,
        pause_event,
        http_client,
        download.custom_headers,
        download.id,
        progress_reporter,
        live_cap_seconds,
        _refresh,
    )
    if result is not BackendResult.COMPLETED:
        return result

    ok = concat_segments(manifest, manifest_storage, output_path)
    if not ok:
        return BackendResult.CANCELLED
    manifest_storage.cleanup(download.id)
    return BackendResult.COMPLETED


def fetch_dash_stream(
    download: Download,
    cancel_event: threading.Event,
    pause_event: threading.Event,
    http_client: HttpStreamClient,
    manifest_storage: MediaSegmentManifestStorage,
    progress_reporter: ProgressReporter | None = None,
    live_cap_seconds: float | None = None,
) -> BackendResult:
    """Fetch a DASH stream's video (and separate audio, if any) Representations."""
    mpd_url = download.url.raw
    mpd_xml = _fetch_text(mpd_url, download.custom_headers, http_client)

    video_rep_id, audio_rep_id = _select_representation_ids(mpd_xml, mpd_url, download.variant)

    if audio_rep_id is None:
        return _fetch_representation(
            video_rep_id,
            mpd_xml,
            mpd_url,
            download.final_path,
            manifest_storage,
            download,
            cancel_event,
            pause_event,
            http_client,
            progress_reporter,
            live_cap_seconds,
        )

    temp_dir = download.final_path.parent / f".pyidm_dash_{download.id}"
    video_storage = MediaSegmentManifestStorage(temp_dir / "video")
    audio_storage = MediaSegmentManifestStorage(temp_dir / "audio")
    video_path = temp_dir / "video.tmp"
    audio_path = temp_dir / "audio.tmp"

    video_result = _fetch_representation(
        video_rep_id,
        mpd_xml,
        mpd_url,
        video_path,
        video_storage,
        download,
        cancel_event,
        pause_event,
        http_client,
        progress_reporter,
        live_cap_seconds,
    )
    if video_result is not BackendResult.COMPLETED:
        return video_result

    audio_result = _fetch_representation(
        audio_rep_id,
        mpd_xml,
        mpd_url,
        audio_path,
        audio_storage,
        download,
        cancel_event,
        pause_event,
        http_client,
        progress_reporter,
        live_cap_seconds,
    )
    if audio_result is not BackendResult.COMPLETED:
        return audio_result

    ok = FFmpegRunner.mux(video_path, audio_path, download.final_path, cancel_event)
    shutil.rmtree(temp_dir, ignore_errors=True)
    return BackendResult.COMPLETED if ok else BackendResult.CANCELLED
