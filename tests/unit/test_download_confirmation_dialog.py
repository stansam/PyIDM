"""Unit tests for DownloadConfirmationDialog extension preservation and size formatting."""

from pathlib import Path
from typing import Any

from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.infrastructure.networking.response_metadata import HttpResponseMetadata
from app.presentation.dialogs.download_confirmation_dialog import (
    DownloadConfirmationDialog,
    SizeProbeThread,
    _build_youtube_format_choices,
    format_bytes_detailed,
)

# Ensure QApplication exists for Qt widget tests
_app = QApplication.instance() or QApplication([])


def test_format_bytes_detailed() -> None:
    assert format_bytes_detailed(1024) == "1.00 KB (1,024 bytes)"
    assert format_bytes_detailed(1048576) == "1.00 MB (1,048,576 bytes)"
    assert format_bytes_detailed(47432192) == "45.23 MB (47,432,192 bytes)"
    assert format_bytes_detailed(1073741824) == "1.00 GB (1,073,741,824 bytes)"
    # Ensure no approx tilde is used
    assert "~" not in format_bytes_detailed(5000000)


def test_confirmation_dialog_preserves_extension_on_rename(tmp_path: Path) -> None:
    dialog = DownloadConfirmationDialog(
        url="https://example.com/video/sample.mp4",
        suggested_filename="Original Video [1080p].mp4",
        default_dir=tmp_path,
        size_str="45.2 MB",
        start_probe=False,
    )

    # 1. User renames the file stem without extension
    dialog.filename_stem_edit.setText("My Custom Holiday Movie")
    url, filename, dest, _conns, _category, _metadata = dialog.get_result()
    assert filename == "My Custom Holiday Movie.mp4"
    assert dest == tmp_path
    assert url == "https://example.com/video/sample.mp4"

    # 2. User types the extension into the stem field by habit
    dialog.filename_stem_edit.setText("Another Video.mp4")
    _url, filename2, _dest, _conns, _category, _metadata = dialog.get_result()
    assert filename2 == "Another Video.mp4"

    # 3. Extension combobox is locked (disabled) - container is authoritative from metadata
    # User cannot change the extension; it remains .mp4
    dialog.filename_stem_edit.setText("Vacation Clip")
    # ext_combo is disabled, so this has no effect
    dialog.ext_combo.setCurrentText(".mkv")
    _url, filename3, _dest, _conns, _category, _metadata = dialog.get_result()
    assert filename3 == "Vacation Clip.mp4"  # Extension remains locked to .mp4

    # Clean up widget
    dialog.close()


def test_confirmation_dialog_sanitizes_hls_manifest_extension(tmp_path: Path) -> None:
    # When suggested name comes from an HLS manifest, it should be converted to .mp4
    dialog = DownloadConfirmationDialog(
        url="https://example.com/stream/master.m3u8",
        suggested_filename="master.m3u8",
        default_dir=tmp_path,
        start_probe=False,
    )

    dialog.filename_stem_edit.setText("Web Stream Capture")
    _url, filename, _dest, _conns, _category, _metadata = dialog.get_result()
    assert filename == "Web Stream Capture.mp4"

    dialog.close()



def test_confirmation_dialog_preserves_filename_when_extension_is_empty(
    qtbot: QtBot, tmp_path: Path
) -> None:
    from app.presentation.dialogs.download_confirmation_dialog import DownloadConfirmationDialog

    dialog = DownloadConfirmationDialog(
        url="https://example.com/stream",
        suggested_filename="my_video",
        default_dir=tmp_path,
        start_probe=False,
    )
    qtbot.addWidget(dialog)
    dialog.filename_stem_edit.setText("my_video")
    dialog.ext_combo.setEditable(True)
    dialog.ext_combo.setCurrentText("")
    _, final_filename, _, _, _, _ = dialog.get_result()
    assert final_filename == "my_video"
    dialog.close()


class _FakeHttpClient:
    """Stands in for HttpStreamClient so CONF-05 tests never hit the network."""

    def __init__(self, metadata: HttpResponseMetadata) -> None:
        self.calls: list[tuple[str, object]] = []
        self._metadata = metadata

    def inspect(
        self, url: str, custom_headers: HttpHeaders | None = None
    ) -> HttpResponseMetadata:
        self.calls.append((url, custom_headers))
        return self._metadata


def test_size_probe_thread_delegates_to_injected_http_client_not_raw_httpx() -> None:
    meta = HttpResponseMetadata(
        status_code=200,
        headers=HttpHeaders(),
        final_url="https://example.com/file.bin",
        content_length=12345,
        content_type="video/mp4",
    )
    fake_client = _FakeHttpClient(meta)
    thread = SizeProbeThread("https://example.com/file.bin", http_client=fake_client)  # type: ignore[arg-type]

    resolved: list[tuple[str, int]] = []
    content_types: list[str] = []
    thread.size_resolved.connect(
        lambda text, n: resolved.append((text, n))  # pyrefly: ignore[implicit-any-lambda]
    )
    thread.content_type_resolved.connect(content_types.append)

    thread.run()

    assert len(fake_client.calls) == 1
    assert fake_client.calls[0][0] == "https://example.com/file.bin"
    assert resolved == [(format_bytes_detailed(12345), 12345)]
    assert content_types == ["video/mp4"]


def test_confirmation_dialog_reclassifies_category_from_resolved_content_type(
    tmp_path: Path,
) -> None:
    dialog = DownloadConfirmationDialog(
        url="https://example.com/mystery-file",
        suggested_filename="mystery-file",  # no extension to hint a category
        default_dir=tmp_path,
        start_probe=False,
    )

    pdf_idx = dialog.category_combo.findData(DownloadCategory.DOCUMENTS)
    assert pdf_idx >= 0

    dialog._on_content_type_resolved("application/pdf")
    assert dialog.category_combo.currentIndex() == pdf_idx
    assert dialog._category_manually_changed is False

    dialog.close()


def test_confirmation_dialog_does_not_override_a_manually_chosen_category(
    tmp_path: Path,
) -> None:
    dialog = DownloadConfirmationDialog(
        url="https://example.com/mystery-file",
        suggested_filename="mystery-file",
        default_dir=tmp_path,
        start_probe=False,
    )

    archives_idx = dialog.category_combo.findData(DownloadCategory.ARCHIVES)
    assert archives_idx >= 0
    dialog.category_combo.setCurrentIndex(archives_idx)  # real user interaction
    assert dialog._category_manually_changed is True

    # The async probe later resolves a content-type that would normally
    # reclassify this as DOCUMENTS, but the user's own choice must stick.
    dialog._on_content_type_resolved("application/pdf")
    assert dialog.category_combo.currentIndex() == archives_idx

    dialog.close()


def test_build_youtube_format_choices_dedupes_by_resolution_and_skips_storyboards() -> None:
    raw_formats: list[dict[str, Any]] = [
        {"format_id": "sb0", "vcodec": "none", "acodec": "none", "ext": "mhtml"},  # storyboard
        {"format_id": "137", "vcodec": "avc1", "acodec": "none", "height": 1080, "ext": "mp4", "tbr": 4000},
        {"format_id": "137-dup", "vcodec": "avc1", "acodec": "none", "height": 1080, "ext": "mp4", "tbr": 2000},
        {"format_id": "136", "vcodec": "avc1", "acodec": "none", "height": 720, "ext": "mp4", "tbr": 2500},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
        {"format_id": "139", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 48},
    ]

    choices = _build_youtube_format_choices(raw_formats)

    video_ids = [c["format_id"] for c in choices if not c["is_audio_only"]]
    audio_ids = [c["format_id"] for c in choices if c["is_audio_only"]]
    assert video_ids == ["137", "136"]  # highest-tbr 1080p kept, 720p kept, storyboard skipped
    assert audio_ids == ["140"]  # higher-bitrate audio format kept over the lower one


def test_build_youtube_format_choices_caps_video_and_audio_counts() -> None:
    raw_formats: list[dict[str, Any]] = [
        {"format_id": f"v{h}", "vcodec": "avc1", "acodec": "none", "height": h, "ext": "mp4", "tbr": h}
        for h in range(100, 1100, 100)  # 10 distinct resolutions
    ] + [
        {"format_id": f"a{i}", "vcodec": "none", "acodec": "mp4a", "ext": f"ext{i}", "abr": i}
        for i in range(5)  # 5 distinct audio-only formats
    ]

    choices = _build_youtube_format_choices(raw_formats)

    assert sum(1 for c in choices if not c["is_audio_only"]) == 8
    assert sum(1 for c in choices if c["is_audio_only"]) == 3


def test_confirmation_dialog_shows_default_youtube_quality_picker(tmp_path: Path) -> None:
    dialog = DownloadConfirmationDialog(
        url="https://www.youtube.com/watch?v=abc123",
        suggested_filename="My Video",
        default_dir=tmp_path,
        metadata={"media_type": "YOUTUBE", "variant": {"kind": "youtube-page", "video_id": "abc123"}},
        start_probe=False,
    )

    assert dialog.variant_combo.isEnabled()
    assert dialog.variant_combo.count() == 1
    assert "Best Available" in dialog.variant_combo.itemText(0)

    dialog.close()


def test_confirmation_dialog_keeps_original_variant_when_youtube_default_is_kept(
    tmp_path: Path,
) -> None:
    original_variant = {"kind": "youtube-page", "video_id": "abc123"}
    dialog = DownloadConfirmationDialog(
        url="https://www.youtube.com/watch?v=abc123",
        suggested_filename="My Video",
        default_dir=tmp_path,
        metadata={"media_type": "YOUTUBE", "variant": original_variant},
        start_probe=False,
    )

    _url, _filename, _dest, _conns, _category, metadata = dialog.get_result()

    assert metadata["variant"] == original_variant
    dialog.close()


def test_confirmation_dialog_resolves_picked_youtube_format_into_variant(tmp_path: Path) -> None:
    dialog = DownloadConfirmationDialog(
        url="https://www.youtube.com/watch?v=abc123",
        suggested_filename="My Video",
        default_dir=tmp_path,
        metadata={"media_type": "YOUTUBE", "variant": {"kind": "youtube-page", "video_id": "abc123"}},
        start_probe=False,
    )

    # Simulate the probe thread resolving real formats mid-dialog.
    dialog._on_youtube_formats_resolved(
        [
            {"label": "1080p • mp4", "format_id": "137", "is_audio_only": False},
            {"label": "Audio only • m4a", "format_id": "140", "is_audio_only": True},
        ]
    )
    assert dialog.variant_combo.count() == 3  # default + 2 resolved choices

    dialog.variant_combo.setCurrentIndex(1)  # the 1080p choice
    _url, _filename, _dest, _conns, _category, metadata = dialog.get_result()

    assert metadata["variant"] == {
        "kind": "youtube-format",
        "format_id": "137",
        "is_audio_only": False,
        "video_id": "abc123",
    }
    dialog.close()


def test_no_tls_verification_disabled_anywhere_in_the_dialog_module() -> None:
    """CONF-03/05 regression guard: verify=False must never reappear here."""
    import app.presentation.dialogs.download_confirmation_dialog as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "verify=False" not in source
