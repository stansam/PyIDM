"""Tests for the real segment-level DASH downloader (dash_fetch.py)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from typing_extensions import override

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.base import BackendResult
from app.engine.backends.dash_fetch import fetch_dash_stream
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.media.media_segment_manifest import MediaSegmentManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from tests.fixtures.mock_media_server import MockMediaServer


class CountingEvent(threading.Event):
    """A real threading.Event that auto-sets itself after N `is_set()` checks."""

    def __init__(self, trigger_after: int) -> None:
        super().__init__()
        self._checks = 0
        self._trigger_after = trigger_after

    @override
    def is_set(self) -> bool:
        self._checks += 1
        if self._checks > self._trigger_after:
            super().set()
        return super().is_set()


def _make_download(tmp_path: Path, mpd_url: str, variant: dict[str, object] | None = None) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse(mpd_url),
        destination_directory=tmp_path,
        filename="dash_out.mp4",
        variant=variant,
    )


_MUXED_MPD_TEMPLATE = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="1000000">
        <SegmentList duration="2" timescale="1">
          <Initialization sourceURL="/init.mp4"/>
          <SegmentURL media="/seg1.m4s"/>
          <SegmentURL media="/seg2.m4s"/>
          <SegmentURL media="/seg3.m4s"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""

_SEPARATE_AV_MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="2000000">
        <SegmentList duration="2" timescale="1">
          <SegmentURL media="/vseg1.ts"/>
          <SegmentURL media="/vseg2.ts"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <Representation id="a1" bandwidth="128000">
        <SegmentList duration="2" timescale="1">
          <SegmentURL media="/aseg1.ts"/>
          <SegmentURL media="/aseg2.ts"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""

_SEGMENT_BASE_MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="1000000">
        <BaseURL>/whole.mp4</BaseURL>
        <SegmentBase indexRange="0-863">
          <Initialization range="0-863"/>
        </SegmentBase>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


def test_fetch_dash_stream_muxed_representation_completes_via_binary_concat(
    tmp_path: Path,
) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _MUXED_MPD_TEMPLATE.encode(),
            "/init.mp4": b"INIT",
            "/seg1.m4s": b"SEG1",
            "/seg2.m4s": b"SEG2",
            "/seg3.m4s": b"SEG3",
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        result = fetch_dash_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert download.final_path.read_bytes() == b"INIT" + b"SEG1" + b"SEG2" + b"SEG3"

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_separate_audio_video_muxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _SEPARATE_AV_MPD.encode(),
            "/vseg1.ts": b"V1" * 5,
            "/vseg2.ts": b"V2" * 5,
            "/aseg1.ts": b"A1" * 5,
            "/aseg2.ts": b"A2" * 5,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        calls: list[tuple[bytes, bytes]] = []

        def fake_concat(
            filelist_path: Path, output_path: Path, _cancel_event: threading.Event | None = None
        ) -> bool:
            # Real ffmpeg can't demux fake MPEG-TS bytes; do the binary
            # concatenation the `-f concat` demuxer would do with real TS data.
            lines = filelist_path.read_text(encoding="utf-8").splitlines()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "wb") as out:
                for line in lines:
                    seg_path = Path(line.split("'")[1])
                    out.write(seg_path.read_bytes())
            return True

        def fake_mux(
            video_path: Path,
            audio_path: Path,
            output_path: Path,
            _cancel_event: threading.Event | None = None,
        ) -> bool:
            calls.append((video_path.read_bytes(), audio_path.read_bytes()))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"muxed")
            return True

        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(fake_concat))
        monkeypatch.setattr(FFmpegRunner, "mux", staticmethod(fake_mux))

        result = fetch_dash_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert len(calls) == 1
        video_bytes, audio_bytes = calls[0]
        assert video_bytes == b"V1" * 5 + b"V2" * 5
        assert audio_bytes == b"A1" * 5 + b"A2" * 5
        assert download.final_path.read_bytes() == b"muxed"

        temp_dir = download.final_path.parent / f".pyidm_dash_{download.id}"
        assert not temp_dir.exists()

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_segment_base_fetches_whole_resource(tmp_path: Path) -> None:
    whole_file = b"WHOLE_MP4_BYTES" * 10
    server = MockMediaServer(
        {"/manifest.mpd": _SEGMENT_BASE_MPD.encode(), "/whole.mp4": whole_file}
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        result = fetch_dash_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert download.final_path.read_bytes() == whole_file

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_pause_mid_segments_leaves_partial_manifest(tmp_path: Path) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _MUXED_MPD_TEMPLATE.encode(),
            "/init.mp4": b"INIT",
            "/seg1.m4s": b"SEG1",
            "/seg2.m4s": b"SEG2",
            "/seg3.m4s": b"SEG3",
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        result = fetch_dash_stream(
            download,
            threading.Event(),
            CountingEvent(trigger_after=1),
            http_client,
            manifest_storage,
        )

        assert result is BackendResult.PAUSED
        manifest = manifest_storage.load(download.id)
        assert manifest is not None
        assert 0 in manifest.completed_indices
        assert not download.final_path.exists()

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_resumes_from_partial_manifest(
    tmp_path: Path,
) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _MUXED_MPD_TEMPLATE.encode(),
            "/init.mp4": b"INIT",
            "/seg1.m4s": b"SEG1",
            "/seg2.m4s": b"SEG2",
            "/seg3.m4s": b"SEG3",
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        paused = fetch_dash_stream(
            download,
            threading.Event(),
            CountingEvent(trigger_after=1),
            http_client,
            manifest_storage,
        )
        assert paused is BackendResult.PAUSED

        completed = fetch_dash_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert completed is BackendResult.COMPLETED
        assert download.final_path.read_bytes() == b"INIT" + b"SEG1" + b"SEG2" + b"SEG3"

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_honors_explicit_variant_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT2S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v_low" bandwidth="500000">
        <SegmentList duration="2" timescale="1">
          <SegmentURL media="/low.ts"/>
        </SegmentList>
      </Representation>
      <Representation id="v_high" bandwidth="5000000">
        <SegmentList duration="2" timescale="1">
          <SegmentURL media="/high.ts"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    server = MockMediaServer(
        {"/manifest.mpd": mpd.encode(), "/low.ts": b"LOW" * 5, "/high.ts": b"HIGH" * 5}
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(
            tmp_path, server.url + "/manifest.mpd", variant={"id": "dash_v_low"}
        )
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        def fake_concat(
            filelist_path: Path, output_path: Path, _cancel_event: threading.Event | None = None
        ) -> bool:
            lines = filelist_path.read_text(encoding="utf-8").splitlines()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "wb") as out:
                for line in lines:
                    seg_path = Path(line.split("'")[1])
                    out.write(seg_path.read_bytes())
            return True

        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(fake_concat))

        result = fetch_dash_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert download.final_path.read_bytes() == b"LOW" * 5

        http_client.close()
    finally:
        server.stop()


def test_fetch_dash_stream_rejects_multi_period(tmp_path: Path) -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase/>
      </Representation>
    </AdaptationSet>
  </Period>
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    server = MockMediaServer({"/manifest.mpd": mpd.encode()})
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/manifest.mpd")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_dash_temp")

        with pytest.raises(RuntimeError, match="single-period"):
            fetch_dash_stream(
                download, threading.Event(), threading.Event(), http_client, manifest_storage
            )

        http_client.close()
    finally:
        server.stop()
