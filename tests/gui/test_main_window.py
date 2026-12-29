"""Headless GUI tests using pytest-qt and QAbstractTableModel verification."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize
from pytestqt.qtbot import QtBot

from app.application.container import Container
from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import (
    create_download_id,
    create_segment_id,
)
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.configuration.app_settings import AppSettings
from app.presentation.delegates.segmented_progress_delegate import (
    SegmentedProgressBarDelegate,
)
from app.presentation.dialogs.download_details_dialog import DownloadDetailsDialog
from app.presentation.dialogs.help_dialog import HelpDialog
from app.presentation.dialogs.settings_dialog import SettingsDialog
from app.presentation.models.download_table_model import DownloadTableModel
from app.presentation.windows.main_window import MainWindow


def test_download_table_model_data_and_updates() -> None:
    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/test.zip"),
        destination_directory=Path("/tmp"),
        filename="test.zip",
        total_size=2_000_000,
        downloaded_bytes=1_000_000,
    )

    model = DownloadTableModel([download])
    assert model.rowCount() == 1
    assert model.columnCount() == 8

    # File name column
    assert model.data(model.index(0, 0)) == "test.zip"
    # Percentage column
    assert model.data(model.index(0, 2)) == "50.0%"
    # Status column
    assert model.data(model.index(0, 5)) == "PENDING"
    # Type column (new)
    assert model.data(model.index(0, 6)) == "PROGRESSIVE"
    # Category column (new)
    assert model.data(model.index(0, 7)) == "OTHER"

    # Test dynamic update
    model.update_progress(str(dl_id), 1_500_000, 2_000_000, 500_000.0, 1.0)
    assert model.data(model.index(0, 2)) == "75.0%"

    model.update_status(str(dl_id), "DOWNLOADING")
    assert model.data(model.index(0, 5)) == "DOWNLOADING"


def test_download_table_model_segment_progress_cache() -> None:
    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/test.zip"),
        destination_directory=Path("/tmp"),
        filename="test.zip",
        total_size=2_000_000,
    )
    model = DownloadTableModel([download])

    assert model.get_segment_progress(str(dl_id)) == []

    model.update_segment_progress(str(dl_id), "seg-0", 250, 1000)
    model.update_segment_progress(str(dl_id), "seg-1", 500, 1000)
    assert model.get_segment_progress(str(dl_id)) == [0.25, 0.5]

    # Updating an already-known segment overwrites its ratio rather than appending.
    model.update_segment_progress(str(dl_id), "seg-0", 1000, 1000)
    assert model.get_segment_progress(str(dl_id)) == [1.0, 0.5]

    # A terminal status clears the cache, same as the existing speed/ETA caches.
    model.update_status(str(dl_id), "COMPLETED")
    assert model.get_segment_progress(str(dl_id)) == []


def test_segmented_progress_delegate_paints_per_segment_data_without_crashing(
    qtbot: QtBot, tmp_path: Path
) -> None:
    from PySide6.QtGui import QPainter, QPixmap
    from PySide6.QtWidgets import QStyleOptionViewItem

    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/test.zip"),
        destination_directory=tmp_path,
        filename="test.zip",
        total_size=2_000_000,
        downloaded_bytes=750_000,
        status=DownloadStatus.DOWNLOADING,
    )
    model = DownloadTableModel([download])
    model.update_segment_progress(str(dl_id), "seg-0", 1_000_000, 1_000_000)
    model.update_segment_progress(str(dl_id), "seg-1", 500_000, 1_000_000)
    assert model.get_segment_progress(str(dl_id)) == [1.0, 0.5]

    delegate = SegmentedProgressBarDelegate()
    idx = model.index(0, 2)

    pixmap = QPixmap(200, 40)
    painter = QPainter(pixmap)
    opt = QStyleOptionViewItem()
    opt.rect = pixmap.rect()  # pyrefly: ignore[bad-assignment]
    delegate.paint(painter, opt, idx)
    painter.end()


def test_main_window_headless(qtbot: QtBot, tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "gui_test.db",
    )
    container = Container(settings)

    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    assert window.windowTitle().startswith("PyIDM")
    assert window.table_model.rowCount() == 0


def test_main_window_dual_mode_toggle(qtbot: QtBot, tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "gui_test2.db",
    )
    container = Container(settings)

    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    # Initial mode is Expanded Mode
    assert not window._is_compact_mode
    assert window.sidebar_widget.isVisible()
    assert not window.compact_sidebar_widget.isVisible()

    # Toggle to Compact Mode
    window.mode_toggle_btn.click()

    assert window._is_compact_mode
    assert not window.sidebar_widget.isVisible()
    assert window.compact_sidebar_widget.isVisible()

    # Toggle back to Expanded Mode
    window.mode_toggle_btn.click()

    assert not window._is_compact_mode
    assert window.sidebar_widget.isVisible()
    assert not window.compact_sidebar_widget.isVisible()


def test_main_window_search_filter(qtbot: QtBot, tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "gui_test3.db",
    )
    container = Container(settings)

    dl1 = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/alpha-setup.exe"),
        destination_directory=tmp_path,
        filename="alpha-setup.exe",
        status=DownloadStatus.COMPLETED,
        category=DownloadCategory.APPLICATIONS,
    )
    dl2 = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/beta-manual.pdf"),
        destination_directory=tmp_path,
        filename="beta-manual.pdf",
        status=DownloadStatus.PENDING,
        category=DownloadCategory.DOCUMENTS,
    )
    container.download_repo.save(dl1)
    container.download_repo.save(dl2)

    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    assert window.table_model.rowCount() == 2

    # Search for "alpha"
    window.search_edit.setText("alpha")
    assert window.table_model.rowCount() == 1
    assert window.table_model.data(window.table_model.index(0, 0)) == "alpha-setup.exe"

    # Clear search
    window.search_edit.setText("")
    assert window.table_model.rowCount() == 2


def test_download_details_dialog(qtbot: QtBot, tmp_path: Path) -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/movie.mkv"),
        destination_directory=tmp_path,
        filename="movie.mkv",
        total_size=10_000_000,
        downloaded_bytes=5_000_000,
        status=DownloadStatus.DOWNLOADING,
        etag='"etag123"',
    )
    seg = DownloadSegment(
        id=create_segment_id(),
        download_id=dl.id,
        segment_index=0,
        byte_range=ByteRange(0, 4_999_999),
        downloaded_bytes=5_000_000,
    )

    dlg = DownloadDetailsDialog(dl, [seg])
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.windowTitle().startswith("Download Details")


def test_settings_dialog(qtbot: QtBot, tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "test.db",
        default_connections=4,
    )
    dlg = SettingsDialog(settings)
    qtbot.addWidget(dlg)
    dlg.show()

    dlg.conns_per_dl_spin.setValue(8)
    dlg._save_and_accept()

    assert settings.default_connections == 8


def test_segmented_progress_delegate(tmp_path: Path) -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/test.zip"),
        destination_directory=tmp_path,
        filename="test.zip",
        total_size=2_000_000,
        downloaded_bytes=1_000_000,
    )
    model = DownloadTableModel([dl])
    delegate = SegmentedProgressBarDelegate()
    idx = model.index(0, 2)
    from PySide6.QtWidgets import QStyleOptionViewItem

    opt = QStyleOptionViewItem()
    size = delegate.sizeHint(opt, idx)
    assert isinstance(size, QSize)
    assert size.height() >= 32


def test_main_window_shows_error_on_download_failure(qtbot: QtBot, tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "gui_test_error.db",
    )
    container = Container(settings)

    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    container.signal_emitter.error_occurred.emit("some-download-id", "connection refused")

    assert window.footer_status_label.text() == "Download failed: connection refused"


def test_help_dialog(qtbot: QtBot) -> None:
    dlg = HelpDialog()
    qtbot.addWidget(dlg)
    dlg.show()
    assert dlg.windowTitle().startswith("PyIDM")


def test_theme_manager_and_switching(qtbot: QtBot, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication

    from app.presentation.icons import get_icon_manager
    from app.presentation.themes import ThemeManager

    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "test_theme.db",
        theme="dark",
    )
    container = Container(settings)
    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    app = QApplication.instance()
    assert isinstance(app, QApplication)

    # Verify widget object names for targeted high-contrast stylesheet rules
    assert window.compact_sidebar_widget.objectName() == "CompactSidebar"
    assert window.sort_btn.objectName() == "SortButton"
    assert window.mode_toggle_btn.objectName() == "CompactModeButton"

    icon_mgr = get_icon_manager()

    # Apply Light theme
    ThemeManager.apply_theme(app, "light")
    assert icon_mgr.current_theme == "light"
    window._update_all_icons()

    # Apply Dark theme
    ThemeManager.apply_theme(app, "dark")
    assert icon_mgr.current_theme == "dark"
    window._update_all_icons()

    # Verify SettingsDialog saving theme
    dlg = SettingsDialog(settings)
    qtbot.addWidget(dlg)
    dlg.theme_combo.setCurrentIndex(1)  # Light
    dlg._save_and_accept()
    assert settings.theme == "light"


def test_main_window_backward_compatibility_and_facade(qtbot: QtBot, tmp_path: Path) -> None:
    from app.presentation.windows.main_window import MainWindow as PresMainWindow
    from app.windows.main_window import MainWindow as WinMainWindow

    assert PresMainWindow is WinMainWindow

    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "test_compat.db",
    )
    container = Container(settings)
    window = WinMainWindow(container)
    qtbot.addWidget(window)
    window.show()

    # Verify all expected backward-compatible attributes exist and are accessible
    assert window.container is container
    assert window.icons is not None
    assert window.toolbar is not None
    assert window.table_model is not None
    assert window.table_view is not None
    assert window.progress_delegate is not None
    assert window.add_action is not None
    assert window.resume_action is not None
    assert window.pause_action is not None
    assert window.cancel_action is not None
    assert window.delete_action is not None
    assert window.settings_action is not None
    assert window.help_action is not None
    assert window.profile_combo is not None
    assert window.sort_btn is not None
    assert window.search_edit is not None
    assert window.mode_toggle_btn is not None
    assert window.sidebar_widget is not None
    assert window.compact_sidebar_widget is not None
    assert window.nav_list is not None
    assert window.cat_list is not None
    assert window.status_bar is not None
    assert window.footer_status_label is not None
    assert window.speed_indicator_label is not None
    assert window.item_all is not None
    assert window.item_downloading is not None
    assert window.item_waiting is not None
    assert window.item_finished is not None

    # Verify sort and filter methods
    window._sort_downloads("filename")
    window._set_nav_filter("ALL")
    window._on_search_changed("sample")
    assert window._search_query == "sample"
    window._on_search_changed("")
    assert window._search_query == ""


def test_pause_action_disabled_during_verifying_and_assembling(
    qtbot: QtBot, tmp_path: Path
) -> None:
    """AR-13/DEC-4: the toolbar's pause_action must mirror the context menu's
    Pause visibility rule (DOWNLOADING only), so a download can never be
    paused mid-VERIFYING/ASSEMBLING - a brief, near-atomic finalization phase
    where pausing is never meaningful."""
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "gui_test_pause_gate.db",
    )
    container = Container(settings)

    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/movie.mkv"),
        destination_directory=tmp_path,
        filename="movie.mkv",
        status=DownloadStatus.DOWNLOADING,
    )
    container.download_repo.save(dl)

    window = MainWindow(container)
    qtbot.addWidget(window)
    window.show()

    window.table_view.selectRow(0)
    assert window.pause_action.isEnabled()

    for blocked_status in (DownloadStatus.VERIFYING, DownloadStatus.ASSEMBLING):
        dl.status = blocked_status
        container.download_repo.save(dl)
        window._refresh_downloads()
        window.table_view.selectRow(0)
        assert not window.pause_action.isEnabled(), blocked_status

    dl.status = DownloadStatus.DOWNLOADING
    container.download_repo.save(dl)
    window._refresh_downloads()
    window.table_view.selectRow(0)
    assert window.pause_action.isEnabled()

    # No selection at all must also disable it (there is nothing to pause).
    window.table_view.clearSelection()
    window._update_action_states()
    assert not window.pause_action.isEnabled()
