"""Unit tests for DownloadConfirmationDialog extension preservation and size formatting."""

from pathlib import Path

from PySide6.QtWidgets import QApplication

from app.presentation.dialogs.download_confirmation_dialog import (
    DownloadConfirmationDialog,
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



def test_confirmation_dialog_preserves_filename_when_extension_is_empty(qtbot, tmp_path):
    from app.presentation.dialogs.download_confirmation_dialog import DownloadConfirmationDialog

    dialog = DownloadConfirmationDialog(
        url="https://example.com/stream",
        suggested_filename="my_video",
        default_dir=tmp_path,
    )
    qtbot.addWidget(dialog)
    dialog.filename_stem_edit.setText("my_video")
    dialog.ext_combo.setEditable(True)
    dialog.ext_combo.setCurrentText("")
    _, final_filename, _, _, _, _ = dialog.get_result()
    assert final_filename == "my_video"
    dialog.close()
