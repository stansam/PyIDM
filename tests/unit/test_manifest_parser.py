"""Unit tests for HLS and DASH manifest parsing."""

import pytest

from app.engine.media.manifest_parser import ManifestParser
from app.engine.media.models import MediaVariant


def test_parse_hls_multivariant() -> None:
    hls_sample = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-aac",NAME="English",DEFAULT=YES,URI="audio/en/playlist.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="audio-aac"
360p/playlist.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="audio-aac"
720p/playlist.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="audio-aac"
1080p/playlist.m3u8
"""
    base_url = "https://example.com/stream/master.m3u8"
    variants = ManifestParser.parse_hls(hls_sample, base_url=base_url)

    # 3 video variants + 1 audio variant
    assert len(variants) == 4

    # Highest quality first
    v_top = variants[0]
    assert v_top.quality_label == "1080p"
    assert v_top.resolution == "1920x1080"
    assert v_top.width == 1920
    assert v_top.height == 1080
    assert v_top.bitrate_bps == 5000000
    assert v_top.url == "https://example.com/stream/1080p/playlist.m3u8"
    assert not v_top.is_audio_only
    assert not v_top.is_drm_protected

    # Audio variant
    v_audio = [v for v in variants if v.is_audio_only][0]
    assert "Audio" in v_audio.quality_label
    assert v_audio.url == "https://example.com/stream/audio/en/playlist.m3u8"
    assert v_audio.container == "m4a"


def test_parse_hls_drm_detection() -> None:
    hls_drm = """#EXTM3U
#EXT-X-VERSION:5
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fairplay.license"
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720
720p.m3u8
"""
    variants = ManifestParser.parse_hls(hls_drm, base_url="https://example.com/")
    assert len(variants) == 1
    assert variants[0].is_drm_protected is True


def test_parse_dash_mpd() -> None:
    dash_sample = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" minBufferTime="PT1.5S" type="static" mediaPresentationDuration="PT30S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="video_720" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f" />
      <Representation id="video_1080" bandwidth="4500000" width="1920" height="1080" codecs="avc1.640028" />
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <Representation id="audio_en" bandwidth="128000" codecs="mp4a.40.2" />
    </AdaptationSet>
  </Period>
</MPD>
"""
    variants = ManifestParser.parse_dash(dash_sample, base_url="https://example.com/manifest.mpd")
    assert len(variants) == 3

    top_v = variants[0]
    assert top_v.quality_label == "1080p"
    assert top_v.resolution == "1920x1080"
    assert top_v.height == 1080
    assert top_v.bitrate_bps == 4500000

    audio_v = [v for v in variants if v.is_audio_only][0]
    assert "audio_en" in audio_v.quality_label


def test_parse_hls_media_playlist_basic_segments() -> None:
    media_playlist = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:0
#EXTINF:6.006,
segment0.ts
#EXTINF:6.006,
segment1.ts
#EXTINF:5.005,
segment2.ts
#EXT-X-ENDLIST
"""
    result = ManifestParser.parse_hls_media_playlist(
        media_playlist, base_url="https://example.com/stream/720p/playlist.m3u8"
    )

    assert result.is_live is False
    assert len(result.segments) == 3
    assert [s.index for s in result.segments] == [0, 1, 2]
    assert result.segments[0].url == "https://example.com/stream/720p/segment0.ts"
    assert result.segments[0].duration_sec == 6.006
    assert result.segments[2].duration_sec == 5.005
    assert all(not s.is_init_segment for s in result.segments)


def test_parse_hls_media_playlist_live_has_no_endlist() -> None:
    live_playlist = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:42
#EXTINF:6.0,
segment42.ts
#EXTINF:6.0,
segment43.ts
"""
    result = ManifestParser.parse_hls_media_playlist(live_playlist, base_url="")
    assert result.is_live is True
    assert len(result.segments) == 2


def test_parse_hls_media_playlist_init_segment_prepended_at_index_zero() -> None:
    fmp4_playlist = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
seg0.m4s
#EXTINF:6.0,
seg1.m4s
#EXT-X-ENDLIST
"""
    result = ManifestParser.parse_hls_media_playlist(
        fmp4_playlist, base_url="https://example.com/stream/"
    )

    assert len(result.segments) == 3
    init_seg = result.segments[0]
    assert init_seg.is_init_segment is True
    assert init_seg.index == 0
    assert init_seg.url == "https://example.com/stream/init.mp4"

    media_segs = result.segments[1:]
    assert [s.index for s in media_segs] == [1, 2]
    assert all(not s.is_init_segment for s in media_segs)


def test_parse_hls_media_playlist_byterange_without_offset_continues_from_previous() -> None:
    byterange_playlist = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-BYTERANGE:1000@0
#EXTINF:6.0,
media.ts
#EXT-X-BYTERANGE:1500
#EXTINF:6.0,
media.ts
#EXT-X-ENDLIST
"""
    result = ManifestParser.parse_hls_media_playlist(byterange_playlist, base_url="")

    assert result.segments[0].byte_range == (0, 999)
    assert result.segments[1].byte_range == (1000, 2499)


def test_parse_hls_media_playlist_rejects_aes128_encryption() -> None:
    encrypted_playlist = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key",IV=0x0123456789ABCDEF0123456789ABCDEF
#EXTINF:6.0,
segment0.ts
#EXT-X-ENDLIST
"""
    with pytest.raises(RuntimeError, match="AES-128"):
        ManifestParser.parse_hls_media_playlist(encrypted_playlist, base_url="")


def test_parse_dash_segments_segment_list_mode() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentList duration="2" timescale="1">
          <Initialization sourceURL="init.mp4"/>
          <SegmentURL media="seg1.m4s"/>
          <SegmentURL media="seg2.m4s"/>
          <SegmentURL media="seg3.m4s"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    result = ManifestParser.parse_dash_segments(
        mpd, base_url="https://example.com/stream/manifest.mpd", representation_id="v1"
    )

    assert result is not None
    assert result.is_live is False
    assert len(result.segments) == 4
    assert result.segments[0].is_init_segment is True
    assert result.segments[0].url == "https://example.com/stream/init.mp4"
    assert [s.url for s in result.segments[1:]] == [
        "https://example.com/stream/seg1.m4s",
        "https://example.com/stream/seg2.m4s",
        "https://example.com/stream/seg3.m4s",
    ]
    assert result.segments[1].duration_sec == 2.0


def test_parse_dash_segments_template_with_timeline() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="2000000">
        <SegmentTemplate media="seg_$Number$.m4s" initialization="init.mp4" timescale="1000" startNumber="1">
          <SegmentTimeline>
            <S t="0" d="2000" r="2"/>
            <S d="1500"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    result = ManifestParser.parse_dash_segments(
        mpd, base_url="https://example.com/stream/manifest.mpd", representation_id="v1"
    )

    assert result is not None
    # init + 3 repeats of the first S (r=2 means 3 total) + 1 from the second S
    assert len(result.segments) == 5
    assert result.segments[0].is_init_segment is True
    media_segs = result.segments[1:]
    assert [s.url for s in media_segs] == [
        "https://example.com/stream/seg_1.m4s",
        "https://example.com/stream/seg_2.m4s",
        "https://example.com/stream/seg_3.m4s",
        "https://example.com/stream/seg_4.m4s",
    ]
    assert media_segs[0].duration_sec == 2.0
    assert media_segs[3].duration_sec == 1.5


def test_parse_dash_segments_template_without_timeline_uses_period_duration() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentTemplate media="seg_$Number$.ts" duration="2" timescale="1" startNumber="1"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    result = ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="v1")

    assert result is not None
    assert len(result.segments) == 3
    assert [s.url for s in result.segments] == [
        "https://example.com/seg_1.ts",
        "https://example.com/seg_2.ts",
        "https://example.com/seg_3.ts",
    ]


def test_parse_dash_segments_template_without_timeline_or_duration_raises() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentTemplate media="seg_$Number$.ts" duration="2" timescale="1"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    with pytest.raises(RuntimeError, match="requires @mediaPresentationDuration"):
        ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="v1")


def test_parse_dash_segments_segment_base_returns_none() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase indexRange="0-863">
          <Initialization range="0-863"/>
        </SegmentBase>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    result = ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="v1")
    assert result is None


def test_parse_dash_segments_rejects_multi_period() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase/>
      </Representation>
    </AdaptationSet>
  </Period>
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    with pytest.raises(RuntimeError, match="single-period"):
        ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="v1")


def test_parse_dash_segments_unknown_representation_raises() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentBase/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    with pytest.raises(RuntimeError, match="no Representation"):
        ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="nonexistent")


def test_parse_dash_segments_live_type_dynamic() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000000">
        <SegmentTemplate media="seg_$Number$.m4s" initialization="init.mp4" timescale="1000" startNumber="1">
          <SegmentTimeline>
            <S t="0" d="2000"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    result = ManifestParser.parse_dash_segments(mpd, base_url="https://example.com/", representation_id="v1")
    assert result is not None
    assert result.is_live is True


def test_media_variant_display_title() -> None:
    v = MediaVariant(
        id="test_1",
        url="https://example.com/video.mp4",
        quality_label="1080p",
        container="mp4",
        resolution="1920x1080",
        bitrate_bps=4500000,
        estimated_size_bytes=52428800,
    )
    title = v.display_title
    assert "1080p" in title
    assert "MP4" in title
    assert "1920x1080" in title
    assert "4500 kbps" in title
    assert "50.0 MB" in title
