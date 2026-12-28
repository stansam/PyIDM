"""HLS and DASH media manifest parser extracting quality variants and DRM status."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

from app.engine.media.models import DashRepresentationSegments, HlsMediaPlaylist, MediaVariant
from app.engine.media.segment_ref import MediaSegmentRef

# Regex patterns for HLS EXT-X-STREAM-INF parsing
_HLS_STREAM_INF_RE = re.compile(r"^#EXT-X-STREAM-INF:(.+)$", re.MULTILINE)
_HLS_MEDIA_RE = re.compile(r"^#EXT-X-MEDIA:(.+)$", re.MULTILINE)
_HLS_KEY_RE = re.compile(r"#EXT-X-KEY:METHOD=([^,\s]+)", re.IGNORECASE)
_HLS_EXTINF_RE = re.compile(r"^#EXTINF:([0-9.]+)")
_HLS_MAP_RE = re.compile(r"^#EXT-X-MAP:(.+)$", re.MULTILINE)
_HLS_BYTERANGE_RE = re.compile(r"^#EXT-X-BYTERANGE:(.+)$")

_DASH_ISO8601_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$")
_DASH_TEMPLATE_VAR_RE = re.compile(r"\$(Number|Time|RepresentationID|Bandwidth)(%0(\d+)d)?\$")


def _parse_dash_iso8601_duration(value: str) -> float | None:
    """Parse a DASH/XSD ISO 8601 duration (e.g. `PT1H30M15.5S`) into seconds."""
    match = _DASH_ISO8601_DURATION_RE.match(value.strip())
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    total = 0.0
    if days:
        total += int(days) * 86400
    if hours:
        total += int(hours) * 3600
    if minutes:
        total += int(minutes) * 60
    if seconds:
        total += float(seconds)
    return total


def _parse_hls_attributes(attr_string: str) -> dict[str, str]:
    """Parse comma-separated key=value or key="value" attributes from an HLS tag."""
    attributes: dict[str, str] = {}
    pattern = re.compile(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))')
    for match in pattern.finditer(attr_string):
        key = match.group(1).strip()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        attributes[key] = val.strip()
    return attributes


class ManifestParser:
    """Parses HLS and DASH manifests into standardized MediaVariant representations."""

    @staticmethod
    def is_hls(content_or_url: str) -> bool:
        """Return True if the text or URL represents an HLS manifest."""
        lower = content_or_url.lower()
        return "#extm3u" in lower or ".m3u8" in lower

    @staticmethod
    def is_dash(content_or_url: str) -> bool:
        """Return True if the text or URL represents a DASH MPD manifest."""
        lower = content_or_url.lower()
        return "<mpd" in lower or ".mpd" in lower

    @classmethod
    def parse_hls(cls, content: str, base_url: str = "") -> list[MediaVariant]:
        """Parse an HLS multivariant/master playlist string into MediaVariant items."""
        # 1. DRM check
        is_drm = False
        for key_match in _HLS_KEY_RE.finditer(content):
            method = key_match.group(1).upper()
            if method not in ("NONE", ""):
                is_drm = True
                break

        lines = [line.strip() for line in content.splitlines() if line.strip()]
        variants: list[MediaVariant] = []

        idx = 0
        while idx < len(lines):
            line = lines[idx]
            if line.startswith("#EXT-X-STREAM-INF:"):
                attr_str = line[len("#EXT-X-STREAM-INF:") :]
                attrs = _parse_hls_attributes(attr_str)

                # Next line is the variant URL
                if idx + 1 < len(lines):
                    variant_uri = lines[idx + 1]
                    if not variant_uri.startswith("#"):
                        full_url = urljoin(base_url, variant_uri) if base_url else variant_uri

                        bandwidth_str = attrs.get("BANDWIDTH", "0")
                        bandwidth = int(bandwidth_str) if bandwidth_str.isdigit() else None

                        resolution = attrs.get("RESOLUTION")
                        width: int | None = None
                        height: int | None = None
                        quality_label = "Auto"
                        if resolution and "x" in resolution.lower():
                            parts = resolution.lower().split("x")
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                width = int(parts[0])
                                height = int(parts[1])
                                quality_label = f"{height}p"

                        codecs = attrs.get("CODECS")
                        container = "mp4"

                        variant = MediaVariant(
                            id=f"hls_{len(variants)}_{quality_label}",
                            url=full_url,
                            quality_label=quality_label,
                            container=container,
                            resolution=resolution,
                            width=width,
                            height=height,
                            bitrate_bps=bandwidth,
                            codecs=codecs,
                            is_audio_only=False,
                            is_drm_protected=is_drm,
                        )
                        variants.append(variant)
                        idx += 1
            idx += 1

        # Check for audio-only renditions in #EXT-X-MEDIA:TYPE=AUDIO
        for match in _HLS_MEDIA_RE.finditer(content):
            attrs = _parse_hls_attributes(match.group(1))
            media_type = attrs.get("TYPE", "").upper()
            uri = attrs.get("URI")
            name = attrs.get("NAME", "Audio")
            if media_type == "AUDIO" and uri:
                full_url = urljoin(base_url, uri) if base_url else uri
                variants.append(
                    MediaVariant(
                        id=f"hls_audio_{len(variants)}",
                        url=full_url,
                        quality_label=f"Audio ({name})",
                        container="m4a",
                        is_audio_only=True,
                        is_drm_protected=is_drm,
                    )
                )

        # Sort variants by height / bitrate descending
        variants.sort(
            key=lambda v: (
                0 if v.is_audio_only else 1,
                v.height or 0,
                v.bitrate_bps or 0,
            ),
            reverse=True,
        )
        return variants

    @staticmethod
    def _parse_hls_byterange(value: str, prev_end: int | None) -> tuple[int, int]:
        """Parse HLS `BYTERANGE:<length>[@<offset>]` into an inclusive (start, end) tuple.

        A missing `@<offset>` means "immediately after the previous subrange",
        per RFC 8216 §4.3.2.2.
        """
        if "@" in value:
            length_str, offset_str = value.split("@", 1)
            start = int(offset_str)
        else:
            length_str = value
            start = (prev_end + 1) if prev_end is not None else 0
        length = int(length_str)
        return (start, start + length - 1)

    @classmethod
    def parse_hls_media_playlist(cls, content: str, base_url: str = "") -> HlsMediaPlaylist:
        """Parse an HLS *media* playlist (one variant's actual segment list).

        Distinct from `parse_hls()`, which only reads the master/multivariant
        playlist used for the quality-picker UI. Raises `RuntimeError` if the
        playlist declares any encryption (`#EXT-X-KEY:METHOD=` other than
        `NONE`) — soft AES-128 HLS encryption is explicitly out of scope.
        """
        for key_match in _HLS_KEY_RE.finditer(content):
            method = key_match.group(1).upper()
            if method not in ("NONE", ""):
                raise RuntimeError(
                    f"HLS media playlist uses #EXT-X-KEY:METHOD={method} encryption, "
                    "which is not supported."
                )

        lines = [line.strip() for line in content.splitlines() if line.strip()]
        segments: list[MediaSegmentRef] = []
        is_live = "#EXT-X-ENDLIST" not in content
        next_index = 0

        map_match = _HLS_MAP_RE.search(content)
        if map_match:
            map_attrs = _parse_hls_attributes(map_match.group(1))
            map_uri = map_attrs.get("URI")
            if map_uri:
                full_map_url = urljoin(base_url, map_uri) if base_url else map_uri
                map_byterange = map_attrs.get("BYTERANGE")
                init_byte_range = (
                    cls._parse_hls_byterange(map_byterange, None) if map_byterange else None
                )
                segments.append(
                    MediaSegmentRef(
                        index=next_index,
                        url=full_map_url,
                        is_init_segment=True,
                        byte_range=init_byte_range,
                    )
                )
                next_index += 1

        pending_duration: float | None = None
        pending_byte_range: tuple[int, int] | None = None
        prev_byte_range_end: int | None = None

        for line in lines:
            if line.startswith("#EXTINF:"):
                extinf_match = _HLS_EXTINF_RE.match(line)
                pending_duration = float(extinf_match.group(1)) if extinf_match else None
            elif line.startswith("#EXT-X-BYTERANGE:"):
                byterange_match = _HLS_BYTERANGE_RE.match(line)
                if byterange_match:
                    pending_byte_range = cls._parse_hls_byterange(
                        byterange_match.group(1), prev_byte_range_end
                    )
            elif not line.startswith("#"):
                full_url = urljoin(base_url, line) if base_url else line
                segments.append(
                    MediaSegmentRef(
                        index=next_index,
                        url=full_url,
                        duration_sec=pending_duration,
                        byte_range=pending_byte_range,
                    )
                )
                if pending_byte_range:
                    prev_byte_range_end = pending_byte_range[1]
                next_index += 1
                pending_duration = None
                pending_byte_range = None

        return HlsMediaPlaylist(segments=segments, is_live=is_live)

    @classmethod
    def parse_dash(cls, xml_content: str, base_url: str = "") -> list[MediaVariant]:
        """Parse a DASH MPD XML string into MediaVariant items."""
        variants: list[MediaVariant] = []
        try:
            root = ET.fromstring(xml_content)
        except ET.ParseError:
            return variants

        # XML namespace handling
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"

        # DRM check via ContentProtection elements
        is_drm = bool(root.findall(f".//{ns}ContentProtection"))

        for adaptation_set in root.findall(f".//{ns}AdaptationSet"):
            mime_type = adaptation_set.get("mimeType", "")
            content_type = adaptation_set.get("contentType", "")

            is_video = "video" in mime_type or content_type == "video"
            is_audio = "audio" in mime_type or content_type == "audio"

            for rep in adaptation_set.findall(f"{ns}Representation"):
                rep_id = rep.get("id", f"rep_{len(variants)}")
                bandwidth_str = rep.get("bandwidth", "0")
                bandwidth = int(bandwidth_str) if bandwidth_str.isdigit() else None
                width_str = rep.get("width")
                height_str = rep.get("height")
                width = int(width_str) if width_str and width_str.isdigit() else None
                height = int(height_str) if height_str and height_str.isdigit() else None

                codecs = rep.get("codecs") or adaptation_set.get("codecs")
                container = "webm" if "webm" in mime_type else "mp4"

                if is_audio or (not is_video and "audio" in (mime_type + content_type)):
                    quality_label = f"Audio ({rep_id})"
                    container = "m4a" if container == "mp4" else "ogg"
                    variant = MediaVariant(
                        id=f"dash_{rep_id}",
                        url=base_url,
                        quality_label=quality_label,
                        container=container,
                        bitrate_bps=bandwidth,
                        codecs=codecs,
                        is_audio_only=True,
                        is_drm_protected=is_drm,
                    )
                else:
                    quality_label = f"{height}p" if height else rep_id
                    resolution = f"{width}x{height}" if width and height else None
                    variant = MediaVariant(
                        id=f"dash_{rep_id}",
                        url=base_url,
                        quality_label=quality_label,
                        container=container,
                        resolution=resolution,
                        width=width,
                        height=height,
                        bitrate_bps=bandwidth,
                        codecs=codecs,
                        is_audio_only=False,
                        is_drm_protected=is_drm,
                    )
                variants.append(variant)

        variants.sort(
            key=lambda v: (
                0 if v.is_audio_only else 1,
                v.height or 0,
                v.bitrate_bps or 0,
            ),
            reverse=True,
        )
        return variants

    @staticmethod
    def _dash_base_url(element: ET.Element, ns: str, parent_base: str) -> str:
        """Resolve one element's effective base URL from its own `<BaseURL>` child, if any."""
        base_el = element.find(f"{ns}BaseURL")
        if base_el is not None and base_el.text:
            return urljoin(parent_base, base_el.text.strip())
        return parent_base

    @staticmethod
    def _parse_dash_byte_range(value: str) -> tuple[int, int]:
        start_str, end_str = value.split("-", 1)
        return (int(start_str), int(end_str))

    @staticmethod
    def _resolve_dash_template(
        template: str,
        representation_id: str,
        bandwidth: str | None,
        number: int | None,
        time_val: int | None,
    ) -> str:
        """Substitute `$Number$`/`$Time$`/`$RepresentationID$`/`$Bandwidth$`, with
        optional `%0Nd` zero-padding, per DASH's SegmentTemplate addressing syntax.
        """

        def _sub(match: re.Match[str]) -> str:
            name = match.group(1)
            width = match.group(3)
            if name == "RepresentationID":
                return representation_id
            if name == "Bandwidth":
                return bandwidth or "0"
            value = number if name == "Number" else time_val
            if value is None:
                return match.group(0)
            return str(value).zfill(int(width)) if width else str(value)

        return _DASH_TEMPLATE_VAR_RE.sub(_sub, template).replace("$$", "$")

    @classmethod
    def _parse_dash_segment_list(
        cls, segment_list: ET.Element, ns: str, base_url: str
    ) -> list[MediaSegmentRef]:
        segments: list[MediaSegmentRef] = []
        next_index = 0

        init_el = segment_list.find(f"{ns}Initialization")
        if init_el is not None:
            init_url = init_el.get("sourceURL")
            if init_url:
                init_range = init_el.get("range")
                segments.append(
                    MediaSegmentRef(
                        index=next_index,
                        url=urljoin(base_url, init_url),
                        is_init_segment=True,
                        byte_range=cls._parse_dash_byte_range(init_range)
                        if init_range
                        else None,
                    )
                )
                next_index += 1

        duration_attr = segment_list.get("duration")
        timescale_attr = segment_list.get("timescale")
        timescale = int(timescale_attr) if timescale_attr and timescale_attr.isdigit() else 1
        seg_duration_sec = (
            int(duration_attr) / timescale if duration_attr and duration_attr.isdigit() else None
        )

        for segment_url_el in segment_list.findall(f"{ns}SegmentURL"):
            media_url = segment_url_el.get("media")
            if not media_url:
                continue
            media_range = segment_url_el.get("mediaRange")
            segments.append(
                MediaSegmentRef(
                    index=next_index,
                    url=urljoin(base_url, media_url),
                    duration_sec=seg_duration_sec,
                    byte_range=cls._parse_dash_byte_range(media_range) if media_range else None,
                )
            )
            next_index += 1

        return segments

    @classmethod
    def _parse_dash_segment_template(
        cls,
        template_el: ET.Element,
        ns: str,
        base_url: str,
        representation_id: str,
        bandwidth: str | None,
        period_duration_sec: float | None,
    ) -> list[MediaSegmentRef]:
        segments: list[MediaSegmentRef] = []
        next_index = 0

        media_tmpl = template_el.get("media")
        init_tmpl = template_el.get("initialization")
        start_number = int(template_el.get("startNumber") or "1")
        timescale_attr = template_el.get("timescale")
        timescale = int(timescale_attr) if timescale_attr and timescale_attr.isdigit() else 1

        if init_tmpl:
            init_url = urljoin(
                base_url,
                cls._resolve_dash_template(init_tmpl, representation_id, bandwidth, None, None),
            )
            segments.append(MediaSegmentRef(index=next_index, url=init_url, is_init_segment=True))
            next_index += 1

        if not media_tmpl:
            return segments

        timeline = template_el.find(f"{ns}SegmentTimeline")
        if timeline is not None:
            number = start_number
            current_time = 0
            for s_el in timeline.findall(f"{ns}S"):
                t_attr = s_el.get("t")
                if t_attr is not None:
                    current_time = int(t_attr)
                d_attr = s_el.get("d")
                if d_attr is None:
                    continue
                d_val = int(d_attr)
                repeat = int(s_el.get("r") or "0")
                for _ in range(repeat + 1):
                    seg_url = urljoin(
                        base_url,
                        cls._resolve_dash_template(
                            media_tmpl, representation_id, bandwidth, number, current_time
                        ),
                    )
                    segments.append(
                        MediaSegmentRef(
                            index=next_index, url=seg_url, duration_sec=d_val / timescale
                        )
                    )
                    next_index += 1
                    number += 1
                    current_time += d_val
            return segments

        duration_attr = template_el.get("duration")
        if not duration_attr:
            raise RuntimeError(
                "DASH SegmentTemplate has neither a SegmentTimeline nor a @duration; "
                "cannot determine the segment list."
            )
        seg_duration_sec = int(duration_attr) / timescale

        if period_duration_sec is None:
            raise RuntimeError(
                "DASH SegmentTemplate without a SegmentTimeline requires "
                "@mediaPresentationDuration or a Period @duration to determine the "
                "segment count; neither is present."
            )

        num_segments = math.ceil(period_duration_sec / seg_duration_sec)
        number = start_number
        for _ in range(num_segments):
            seg_url = urljoin(
                base_url,
                cls._resolve_dash_template(media_tmpl, representation_id, bandwidth, number, None),
            )
            segments.append(
                MediaSegmentRef(index=next_index, url=seg_url, duration_sec=seg_duration_sec)
            )
            next_index += 1
            number += 1

        return segments

    @classmethod
    def resolve_dash_representation_base_url(
        cls, mpd_xml: str, base_url: str, representation_id: str
    ) -> str:
        """Resolve one Representation's effective BaseURL.

        Used for `SegmentBase` addressing (or no explicit addressing at all),
        where the Representation is one whole resource rather than a list of
        segments — this is the URL to fetch it from.
        """
        root = ET.fromstring(mpd_xml)
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"

        periods = root.findall(f"{ns}Period")
        if not periods:
            raise RuntimeError("DASH MPD has no <Period> element.")

        mpd_base = cls._dash_base_url(root, ns, base_url)
        period_base = cls._dash_base_url(periods[0], ns, mpd_base)

        for adaptation_set in periods[0].findall(f"{ns}AdaptationSet"):
            adaptation_base = cls._dash_base_url(adaptation_set, ns, period_base)
            for rep in adaptation_set.findall(f"{ns}Representation"):
                if rep.get("id") == representation_id:
                    return cls._dash_base_url(rep, ns, adaptation_base)

        raise RuntimeError(f"DASH MPD has no Representation with id={representation_id!r}.")

    @classmethod
    def parse_dash_segments(
        cls, mpd_xml: str, base_url: str, representation_id: str
    ) -> DashRepresentationSegments | None:
        """Parse one DASH Representation's segment list from the MPD's first Period.

        Returns `None` for `SegmentBase` addressing (a single byte-range-indexed
        resource) or when a Representation has no explicit segment addressing at
        all — in both cases the Representation is one resource, best fetched as a
        whole file rather than parsed segment-by-segment. Raises `RuntimeError`
        for a multi-`Period` MPD (only the first is supported) or when a
        `SegmentTemplate` can't be resolved into a concrete segment count.
        """
        try:
            root = ET.fromstring(mpd_xml)
        except ET.ParseError as exc:
            raise RuntimeError(f"Could not parse DASH MPD XML: {exc}") from exc

        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"

        periods = root.findall(f"{ns}Period")
        if len(periods) > 1:
            raise RuntimeError(
                f"DASH MPD has {len(periods)} <Period> elements; only single-period "
                "MPDs are supported."
            )
        if not periods:
            raise RuntimeError("DASH MPD has no <Period> element.")
        period = periods[0]

        is_live = root.get("type") == "dynamic"
        mpd_base = cls._dash_base_url(root, ns, base_url)
        period_base = cls._dash_base_url(period, ns, mpd_base)

        duration_attr = period.get("duration") or root.get("mediaPresentationDuration")
        period_duration_sec = (
            _parse_dash_iso8601_duration(duration_attr) if duration_attr else None
        )

        for adaptation_set in period.findall(f"{ns}AdaptationSet"):
            adaptation_base = cls._dash_base_url(adaptation_set, ns, period_base)
            for rep in adaptation_set.findall(f"{ns}Representation"):
                if rep.get("id") != representation_id:
                    continue
                rep_base = cls._dash_base_url(rep, ns, adaptation_base)
                bandwidth = rep.get("bandwidth")

                segment_list = rep.find(f"{ns}SegmentList")
                if segment_list is None:
                    segment_list = adaptation_set.find(f"{ns}SegmentList")
                if segment_list is not None:
                    return DashRepresentationSegments(
                        segments=cls._parse_dash_segment_list(segment_list, ns, rep_base),
                        is_live=is_live,
                    )

                segment_template = rep.find(f"{ns}SegmentTemplate")
                if segment_template is None:
                    segment_template = adaptation_set.find(f"{ns}SegmentTemplate")
                if segment_template is not None:
                    return DashRepresentationSegments(
                        segments=cls._parse_dash_segment_template(
                            segment_template,
                            ns,
                            rep_base,
                            representation_id,
                            bandwidth,
                            period_duration_sec,
                        ),
                        is_live=is_live,
                    )

                # SegmentBase, or no explicit addressing at all: the
                # Representation is one resource, fetched as a whole file.
                return None

        raise RuntimeError(f"DASH MPD has no Representation with id={representation_id!r}.")
