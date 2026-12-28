"""Regression tests for AddDownloadDialog filename sanitization (CONF-01) and
default-connections wiring (UI-04)."""

from pathlib import Path

from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from app.presentation.dialogs.add_download_dialog import AddDownloadDialog

_app = QApplication.instance() or QApplication([])


def test_add_download_dialog_sanitizes_path_traversal_filename(qtbot: QtBot, tmp_path: Path) -> None:
    dialog = AddDownloadDialog(default_dir=tmp_path)
    qtbot.addWidget(dialog)

    dialog.url_edit.setText("https://example.com/file.zip")
    dialog.filename_edit.setText("../../Desktop/evil.exe")

    dialog._validate_and_accept()

    url, filename, dest_dir, _ = dialog.get_result()
    assert filename == "evil.exe"
    assert (dest_dir / filename).resolve().parent == tmp_path.resolve()


def test_add_download_dialog_falls_back_safely_for_all_traversal_filename(
    qtbot: QtBot, tmp_path: Path
) -> None:
    dialog = AddDownloadDialog(default_dir=tmp_path)
    qtbot.addWidget(dialog)

    dialog.url_edit.setText("https://example.com/file.zip")
    dialog.filename_edit.setText("../../")

    dialog._validate_and_accept()

    _, filename, dest_dir, _ = dialog.get_result()
    assert filename == "download.bin"
    assert (dest_dir / filename).resolve().parent == tmp_path.resolve()


def test_add_download_dialog_defaults_connections_from_settings(qtbot: QtBot, tmp_path: Path) -> None:
    dialog = AddDownloadDialog(default_dir=tmp_path, default_connections=8)
    qtbot.addWidget(dialog)

    assert dialog.conn_spin.value() == 8


def test_add_download_dialog_falls_back_to_four_connections_by_default(
    qtbot: QtBot, tmp_path: Path
) -> None:
    dialog = AddDownloadDialog(default_dir=tmp_path)
    qtbot.addWidget(dialog)

    assert dialog.conn_spin.value() == 4
