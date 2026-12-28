"""Tests for the shared HLS/DASH segment fetch/merge engine (segment_fetch.py)."""

from __future__ import annotations

from app.domain.downloads.value_objects.headers import HttpHeaders
from app.engine.backends.segment_fetch import fetch_segment_body, merge_new_segments
from app.engine.media.media_segment_manifest import MediaSegmentManifest
from app.engine.media.segment_ref import MediaSegmentRef
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from tests.fixtures.mock_media_server import MockMediaServer


def test_merge_new_segments_appends_only_truly_new_by_identity() -> None:
    manifest = MediaSegmentManifest(
        download_id="d1",
        playlist_url="http://x/playlist.m3u8",
        segments=[
            MediaSegmentRef(index=0, url="http://x/seg0.ts", duration_sec=2.0),
            MediaSegmentRef(index=1, url="http://x/seg1.ts", duration_sec=2.0),
        ],
    )
    parsed_segments = [
        MediaSegmentRef(index=0, url="http://x/seg0.ts", duration_sec=2.0),
        MediaSegmentRef(index=1, url="http://x/seg1.ts", duration_sec=2.0),
        MediaSegmentRef(index=2, url="http://x/seg2.ts", duration_sec=2.0),
    ]

    added = merge_new_segments(manifest, parsed_segments)

    assert added is True
    assert len(manifest.segments) == 3
    assert manifest.segments[2].index == 2
    assert manifest.segments[2].url == "http://x/seg2.ts"


def test_merge_new_segments_returns_false_when_nothing_new() -> None:
    manifest = MediaSegmentManifest(
        download_id="d1",
        playlist_url="http://x/playlist.m3u8",
        segments=[MediaSegmentRef(index=0, url="http://x/seg0.ts", duration_sec=2.0)],
    )
    parsed_segments = [MediaSegmentRef(index=0, url="http://x/seg0.ts", duration_sec=2.0)]

    added = merge_new_segments(manifest, parsed_segments)

    assert added is False
    assert len(manifest.segments) == 1


def test_fetch_segment_body_uses_range_request_when_byte_range_present() -> None:
    body = b"0123456789"
    server = MockMediaServer({"/shared.ts": body})
    server.start()
    try:
        http_client = HttpStreamClient()
        segment = MediaSegmentRef(index=0, url=server.url + "/shared.ts", byte_range=(2, 5))

        fetched = fetch_segment_body(segment, HttpHeaders(), http_client)

        assert fetched == body[2:6]

        http_client.close()
    finally:
        server.stop()


def test_fetch_segment_body_uses_full_request_when_no_byte_range() -> None:
    body = b"whole-segment-body"
    server = MockMediaServer({"/whole.ts": body})
    server.start()
    try:
        http_client = HttpStreamClient()
        segment = MediaSegmentRef(index=0, url=server.url + "/whole.ts")

        fetched = fetch_segment_body(segment, HttpHeaders(), http_client)

        assert fetched == body

        http_client.close()
    finally:
        server.stop()
