"""Modularized MainWindow coordinating components, controllers, and services."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QItemSelection, QPoint, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStatusBar,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from app.application.container import Container
from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.services.category_classifier import CategoryClassifier
from app.domain.downloads.services.filename_resolver import FilenameResolver
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.domain.exceptions.domain_errors import DuplicateDownloadError
from app.infrastructure.system.clipboard_monitor import ClipboardMonitor
from app.presentation.delegates.segmented_progress_delegate import (
    SegmentedProgressBarDelegate,
)
from app.presentation.dialogs.download_confirmation_dialog import (
    DownloadConfirmationDialog,
)
from app.presentation.icons import (
    IconColor,
    IconName,
    get_icon_manager,
)
from app.presentation.models.download_table_model import DownloadTableModel
from app.presentation.themes import ThemeManager
from app.windows.main.components.compact_sidebar import CompactSidebarWidget
from app.windows.main.components.download_table import DownloadTableView
from app.windows.main.components.expanded_sidebar import ExpandedSidebarWidget
from app.windows.main.components.status_bar import MainStatusBar
from app.windows.main.components.toolbar import MainToolbar
from app.windows.main.controllers.context_menu import TableContextMenuController
from app.windows.main.controllers.download_actions import DownloadActionsController
from app.windows.main.controllers.download_filter import DownloadFilterController
from app.windows.main.controllers.download_sort import DownloadSortController
from app.windows.main.services.file_open import FileOpenService


class MainWindow(QMainWindow):
    """Main application window presenting the download dashboard and dual-mode controls."""

    def __init__(self, container: Container) -> None:
        super().__init__()
        self.container = container
        self.icons = get_icon_manager()

        # Controllers
        self._filter_ctrl = DownloadFilterController()
        self._sort_ctrl = DownloadSortController()
        self._actions_ctrl = DownloadActionsController()
        self._context_menu_ctrl = TableContextMenuController()
        self._file_service = FileOpenService()

        self.setWindowTitle("PyIDM — Python Internet Download Manager")
        self.setWindowIcon(self.icons.get(IconName.DOWNLOAD, IconColor.PRIMARY))
        self.resize(1080, 640)

        self._is_compact_mode: bool = False

        # Central Layout
        self._central_widget = QWidget()
        self._main_layout = QVBoxLayout(self._central_widget)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(0)
        self.setCentralWidget(self._central_widget)

        # 1. Header Toolbar Component
        self._toolbar_comp = MainToolbar(
            icons=self.icons,
            on_add=self._on_add_download,
            on_resume=self._on_resume_selected,
            on_pause=self._on_pause_selected,
            on_cancel=self._on_cancel_selected,
            on_delete=self._on_delete_selected,
            on_sort=self._sort_downloads,
            on_settings=self._on_open_settings,
            on_help=self._on_open_help,
            on_toggle_mode=self._toggle_view_mode,
            on_search_changed=self._on_search_changed,
            parent=self,
        )
        self.addToolBar(self._toolbar_comp)

        # 2. Main Body Splitter
        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        # 2a. Expanded Sidebar Component
        self._expanded_sidebar = ExpandedSidebarWidget(
            icons=self.icons,
            on_nav_filter_clicked=self._on_nav_filter_clicked,
            on_category_filter_clicked=self._on_category_filter_clicked,
            parent=self,
        )
        self.splitter.addWidget(self._expanded_sidebar)

        # 2b. Compact Sidebar Component
        self._compact_sidebar = CompactSidebarWidget(
            icons=self.icons,
            on_filter_all=lambda: self._set_nav_filter("ALL"),
            on_filter_waiting=lambda: self._set_nav_filter("WAITING"),
            on_filter_finished=lambda: self._set_nav_filter("FINISHED"),
            on_add=self._on_add_download,
            on_settings=self._on_open_settings,
            parent=self,
        )
        self._compact_sidebar.setVisible(False)
        self.splitter.addWidget(self._compact_sidebar)

        # 2c. Table View Component
        self._table_comp = DownloadTableView(
            icons=self.icons,
            on_double_clicked=self._on_table_double_clicked,
            on_context_menu_requested=self._show_context_menu,
            parent=self,
        )
        self.splitter.addWidget(self._table_comp)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setStretchFactor(2, 1)
        self._main_layout.addWidget(self.splitter)

        selection_model = self._table_comp.selectionModel()
        if selection_model is not None:
            selection_model.selectionChanged.connect(self._on_selection_changed)

        # 3. Footer Status Bar Component
        self._status_bar_comp = MainStatusBar(parent=self)
        self.setStatusBar(self._status_bar_comp)

        # Wire Signals from Engine Adapter
        self.container.signal_emitter.progress_updated.connect(self._on_progress_updated)
        self.container.signal_emitter.status_changed.connect(self._on_status_changed)
        self.container.signal_emitter.browser_download_requested.connect(
            self._on_browser_download_requested
        )
        self.container.signal_emitter.download_added.connect(self._on_download_added)
        self.container.signal_emitter.error_occurred.connect(self._on_download_error)
        self.container.signal_emitter.segment_progress_updated.connect(
            self.table_model.update_segment_progress
        )

        # Setup Clipboard Monitor
        if self.container.settings.enable_clipboard_monitor:
            self._clipboard_monitor: ClipboardMonitor | None = ClipboardMonitor(
                on_url_detected=self._on_clipboard_url_detected,
                enabled=True,
            )
        else:
            self._clipboard_monitor = None

        self._refresh_downloads()

    # -------------------------------------------------------------------------
    # Backward-Compatible Public Widget Attributes
    # -------------------------------------------------------------------------

    @property
    def toolbar(self) -> QToolBar:
        return self._toolbar_comp

    @property
    def table_model(self) -> DownloadTableModel:
        return self._table_comp.table_model

    @property
    def table_view(self) -> QTableView:
        return self._table_comp

    @property
    def progress_delegate(self) -> SegmentedProgressBarDelegate:
        return self._table_comp.progress_delegate

    @property
    def add_action(self) -> QAction:
        return self._toolbar_comp.add_action

    @property
    def resume_action(self) -> QAction:
        return self._toolbar_comp.resume_action

    @property
    def pause_action(self) -> QAction:
        return self._toolbar_comp.pause_action

    @property
    def cancel_action(self) -> QAction:
        return self._toolbar_comp.cancel_action

    @property
    def delete_action(self) -> QAction:
        return self._toolbar_comp.delete_action

    @property
    def settings_action(self) -> QAction:
        return self._toolbar_comp.settings_action

    @property
    def help_action(self) -> QAction:
        return self._toolbar_comp.help_action

    @property
    def profile_combo(self) -> QComboBox:
        return self._toolbar_comp.profile_combo

    @property
    def sort_btn(self) -> QPushButton:
        return self._toolbar_comp.sort_btn

    @property
    def search_edit(self) -> QLineEdit:
        return self._toolbar_comp.search_edit

    @property
    def mode_toggle_btn(self) -> QPushButton:
        return self._toolbar_comp.mode_toggle_btn

    @property
    def sidebar_widget(self) -> QWidget:
        return self._expanded_sidebar

    @property
    def compact_sidebar_widget(self) -> QWidget:
        return self._compact_sidebar

    @property
    def nav_list(self) -> QListWidget:
        return self._expanded_sidebar.nav_list

    @property
    def cat_list(self) -> QListWidget:
        return self._expanded_sidebar.cat_list

    @property
    def item_all(self) -> QListWidgetItem:
        return self._expanded_sidebar.item_all

    @property
    def item_downloading(self) -> QListWidgetItem:
        return self._expanded_sidebar.item_downloading

    @property
    def item_waiting(self) -> QListWidgetItem:
        return self._expanded_sidebar.item_waiting

    @property
    def item_finished(self) -> QListWidgetItem:
        return self._expanded_sidebar.item_finished

    @property
    def status_bar(self) -> QStatusBar:
        return self._status_bar_comp

    @property
    def footer_status_label(self) -> QLabel:
        return self._status_bar_comp.footer_status_label

    @property
    def speed_indicator_label(self) -> QLabel:
        return self._status_bar_comp.speed_indicator_label

    @property
    def _current_filter(self) -> str:
        return self._filter_ctrl.current_filter

    @_current_filter.setter
    def _current_filter(self, value: str) -> None:
        self._filter_ctrl.current_filter = value

    @property
    def _search_query(self) -> str:
        return self._filter_ctrl.search_query

    @_search_query.setter
    def _search_query(self, value: str) -> None:
        self._filter_ctrl.search_query = value

    # -------------------------------------------------------------------------
    # Backward-Compatible Methods & Event Handlers
    # -------------------------------------------------------------------------

    def _toggle_view_mode(self) -> None:
        """Toggle between Expanded Mode (page.jfif) and Compact Mode (compact.jfif)."""
        self._is_compact_mode = self.mode_toggle_btn.isChecked()
        if self._is_compact_mode:
            self.mode_toggle_btn.setText("Expanded Mode")
            self._toolbar_comp.update_icons(self.icons, is_compact_mode=True)
            self._expanded_sidebar.setVisible(False)
            self._compact_sidebar.setVisible(True)
            self.profile_combo.setVisible(False)
            self.sort_btn.setVisible(False)
            self.resize(840, 500)
        else:
            self.mode_toggle_btn.setText("Compact Mode")
            self._toolbar_comp.update_icons(self.icons, is_compact_mode=False)
            self._expanded_sidebar.setVisible(True)
            self._compact_sidebar.setVisible(False)
            self.profile_combo.setVisible(True)
            self.sort_btn.setVisible(True)
            self.resize(1080, 640)

    def _refresh_downloads(self) -> None:
        """Fetch all downloads from database, calculate counts, and apply current filters."""
        all_downloads = self.container.download_repo.get_all()

        # Update sidebar badge counters
        c_all, c_active, c_waiting, c_done = self._filter_ctrl.compute_badge_counts(all_downloads)
        self._expanded_sidebar.update_counts(c_all, c_active, c_waiting, c_done)

        # Apply navigation and search query filters
        filtered = self._filter_ctrl.apply(all_downloads)
        self.table_model.set_downloads(filtered)
        self._update_action_states()

    def _on_nav_filter_clicked(self, item: QListWidgetItem) -> None:
        self._filter_ctrl.current_filter = self._filter_ctrl.parse_nav_item_text(item.text())
        self._refresh_downloads()

    def _set_nav_filter(self, filter_name: str) -> None:
        self._filter_ctrl.set_nav_filter(filter_name)
        self._refresh_downloads()

    def _on_category_filter_clicked(self, item: QListWidgetItem) -> None:
        self._filter_ctrl.current_filter = self._filter_ctrl.parse_category_item_text(item.text())
        self._refresh_downloads()

    def _on_search_changed(self, text: str) -> None:
        self._filter_ctrl.set_search_query(text)
        self._refresh_downloads()

    def _sort_downloads(self, key: str) -> None:
        downloads = self.container.download_repo.get_all()
        sorted_downloads = self._sort_ctrl.sort(downloads, key)
        self.table_model.set_downloads(sorted_downloads)

    def _on_add_download(self, initial_url: str | None = None) -> None:
        dl = self._actions_ctrl.prompt_add_download(
            parent=self,
            default_dir=self.container.settings.download_dir,
            initial_url=initial_url,
            default_connections=self.container.settings.default_connections,
        )
        if dl is not None:
            self._register_and_enqueue(dl)

    def _register_and_enqueue(self, dl: Download, interactive: bool = True) -> Download | None:
        """Persist a new download and hand it to the queue scheduler instead of
        starting it directly, so the global concurrency limit is respected
        (ARCH-04: delegates to the shared DownloadRegistrationService so this
        logic stays in sync with the browser REST API and native-messaging
        entry points).

        `dl` is a locally-built draft entity (its filename already finalized
        by whichever dialog produced it, so filename resolution is skipped
        here); the actually-registered Download is returned, which callers
        must use for its id, since the service assigns a fresh one. Returns
        None if an interactive duplicate prompt was declined.

        When `interactive` is False (the no-confirmation-dialog browser path, which
        must stay non-blocking), a colliding destination is allowed through rather
        than popping a dialog with no one necessarily there to answer it.
        """
        service = self.container.download_registration_service
        try:
            registered = service.register(
                dl.url,
                dl.filename,
                dl.destination_directory,
                connection_count=dl.connection_count,
                custom_headers=dl.custom_headers,
                category=dl.category,
                media_type=dl.media_type,
                variant=dl.variant,
                companion_audio_url=dl.companion_audio_url,
                is_live=dl.is_live,
                codecs=dl.codecs,
                resolve_filename=False,
                interactive_duplicate_check=interactive,
            )
        except DuplicateDownloadError:
            reply = QMessageBox.question(
                self,
                "Duplicate Download",
                f"'{dl.filename}' is already queued or downloading to this folder.\n\n"
                "Add another copy anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return None
            registered = service.register(
                dl.url,
                dl.filename,
                dl.destination_directory,
                connection_count=dl.connection_count,
                custom_headers=dl.custom_headers,
                category=dl.category,
                media_type=dl.media_type,
                variant=dl.variant,
                companion_audio_url=dl.companion_audio_url,
                is_live=dl.is_live,
                codecs=dl.codecs,
                resolve_filename=False,
                interactive_duplicate_check=False,
            )

        self._refresh_downloads()
        return registered

    def _on_browser_download_requested(
        self,
        url_str: str,
        filename_str: str,
        page_url: str,
        size_str: str,
        connections: int,
        metadata: dict[str, object] | None = None,
    ) -> None:
        """Handle incoming download request from browser extension (S21B, S22A)."""
        self.showNormal()
        self.raise_()
        self.activateWindow()

        metadata = metadata or {}

        if self.container.settings.show_browser_download_dialog:
            dialog = DownloadConfirmationDialog(
                url=url_str,
                http_client=self.container.http_client,
                suggested_filename=filename_str or None,
                default_dir=self.container.settings.download_dir,
                size_str=size_str or None,
                page_url=page_url or None,
                default_connections=connections or self.container.settings.default_connections,
                metadata=metadata,  # S22A, S25B: Pass rich metadata to dialog
                parent=self,
            )
            if dialog.exec() == QDialog.DialogCode.Accepted:
                # S23A: get_result now returns (url, filename, dir, connections, category, metadata)
                final_url, final_name, dest_dir, conns, category, returned_metadata = (
                    dialog.get_result()
                )
                try:
                    url = DownloadUrl.parse(final_url)
                except Exception:
                    self.container.signal_emitter.browser_download_confirmed.emit(
                        "cancelled", "", "", "", "", 0
                    )
                    return

                _SAFE_BROWSER_HEADERS = {"user-agent", "origin", "accept", "accept-language", "referer", "cookie"}
                raw_headers = returned_metadata.get("headers")
                safe_headers: dict[str, str] = {}
                if isinstance(raw_headers, dict):
                    for k, v in raw_headers.items():
                        if isinstance(k, str) and isinstance(v, str) and k.lower() in _SAFE_BROWSER_HEADERS:
                            safe_headers[k] = v
                headers = HttpHeaders(safe_headers)
                if page_url:
                    headers = headers.with_header("Referer", page_url)
                # S15: Add cookies from metadata
                cookies_val = returned_metadata.get("cookies")
                if isinstance(cookies_val, str) and cookies_val:
                    headers = headers.with_header("Cookie", cookies_val)

                # Extract and type-narrow metadata values for mypy
                media_type_val = returned_metadata.get("media_type")
                variant_val = returned_metadata.get("variant")
                companion_audio_val = returned_metadata.get("companion_audio_url")
                codecs_val = returned_metadata.get("codecs")

                dl = Download(
                    id=create_download_id(),
                    url=url,
                    destination_directory=dest_dir,
                    filename=final_name,
                    custom_headers=headers,
                    connection_count=conns,
                    category=category,  # S23A: Set category from dialog
                    # S22A: Store rich metadata on download entity
                    media_type=media_type_val if isinstance(media_type_val, str) else None,
                    variant=variant_val if isinstance(variant_val, dict) else None,
                    companion_audio_url=companion_audio_val
                    if isinstance(companion_audio_val, str)
                    else None,
                    is_live=bool(returned_metadata.get("is_live")),
                    codecs=codecs_val if isinstance(codecs_val, str) else None,
                )
                registered = self._register_and_enqueue(dl)
                if registered is None:
                    return
                # S28A: Emit confirmed signal for synchronous API wait
                self.container.signal_emitter.browser_download_confirmed.emit(
                    "accepted", str(registered.id), final_url, final_name, str(dest_dir), conns
                )
            else:
                # User cancelled
                self.container.signal_emitter.browser_download_confirmed.emit(
                    "cancelled", "", "", "", "", 0
                )
        else:
            try:
                url = DownloadUrl.parse(url_str)
            except Exception:
                return

            headers = HttpHeaders()
            if page_url:
                headers = headers.with_header("Referer", page_url)
            cookies_val = metadata.get("cookies")
            if isinstance(cookies_val, str) and cookies_val:
                headers = headers.with_header("Cookie", cookies_val)

            existing_names = {d.filename for d in self.container.download_repo.get_all()}
            final_name = FilenameResolver.resolve(filename_str, url, existing_names)

            media_type_val = metadata.get("media_type")
            variant_val = metadata.get("variant")
            companion_audio_val = metadata.get("companion_audio_url")
            codecs_val = metadata.get("codecs")

            self.container.download_registration_service.register(
                url,
                final_name,
                self.container.settings.download_dir,
                connection_count=connections or self.container.settings.default_connections,
                custom_headers=headers,
                category=CategoryClassifier.classify(
                    media_type_val if isinstance(media_type_val, str) else None, final_name
                ),
                media_type=media_type_val if isinstance(media_type_val, str) else None,
                variant=variant_val if isinstance(variant_val, dict) else None,
                companion_audio_url=companion_audio_val
                if isinstance(companion_audio_val, str)
                else None,
                is_live=bool(metadata.get("is_live")),
                codecs=codecs_val if isinstance(codecs_val, str) else None,
                resolve_filename=False,
                interactive_duplicate_check=False,
            )
            self._refresh_downloads()

    def _on_clipboard_url_detected(self, detected_url: str) -> None:
        """Invoked when user copies an HTTP/HTTPS URL with active clipboard monitor."""
        reply = QMessageBox.question(
            self,
            "Download Link Detected",
            f"PyIDM detected a download URL on your clipboard:\n\n{detected_url}\n\nWould you like to download this file?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._on_add_download(initial_url=detected_url)

    def _get_selected_download(self) -> Download | None:
        selected = self.table_view.selectionModel().selectedRows()
        if not selected:
            return None
        return self.table_model.get_download(selected[0].row())

    def _on_selection_changed(
        self, selected: QItemSelection, deselected: QItemSelection
    ) -> None:
        del selected, deselected
        self._update_action_states()

    def _update_action_states(self) -> None:
        """Keep the toolbar's pause_action in sync with the selected download's
        status, mirroring the context menu's Pause visibility rule (AR-13) so
        the two surfaces never disagree on when Pause applies."""
        dl = self._get_selected_download()
        can_pause = dl is not None and TableContextMenuController.is_pausable(dl.status)
        self.pause_action.setEnabled(can_pause)

    def _on_resume_selected(self) -> None:
        dl = self._get_selected_download()
        if dl is not None:
            self.container.download_manager.resume_download(dl.id)

    def _on_pause_selected(self) -> None:
        dl = self._get_selected_download()
        if dl is not None:
            self.container.download_manager.pause_download(dl.id)

    def _on_cancel_selected(self) -> None:
        dl = self._get_selected_download()
        if dl is not None:
            self.container.download_manager.cancel_download(dl.id)

    def _on_refresh_link_selected(self) -> None:
        dl = self._get_selected_download()
        if dl is None:
            return
        new_url = self._actions_ctrl.prompt_refresh_link(self, dl)
        if new_url is None:
            return
        if self.container.download_manager.refresh_download_link(dl.id, new_url):
            self.container.download_manager.start_download(dl.id)
            self._refresh_downloads()
        else:
            QMessageBox.warning(
                self,
                "Refresh Link Failed",
                "Could not update the download link. It may be invalid, or the "
                "download may currently be active.",
            )

    def _on_delete_selected(self) -> None:
        dl = self._get_selected_download()
        if dl is None:
            return
        if self._actions_ctrl.prompt_confirm_delete(self, dl.filename):
            self.container.download_manager.cancel_download(dl.id)
            self.container.download_repo.delete(dl.id)
            self._refresh_downloads()

    def _on_open_settings(self) -> None:
        if self._actions_ctrl.show_settings(self, self.container.settings):
            self.container.save_settings()
            self.container.apply_settings()

            if self._clipboard_monitor is not None:
                self._clipboard_monitor.set_enabled(
                    self.container.settings.enable_clipboard_monitor
                )
            elif self.container.settings.enable_clipboard_monitor:
                self._clipboard_monitor = ClipboardMonitor(
                    on_url_detected=self._on_clipboard_url_detected,
                    enabled=True,
                )

            app = QApplication.instance()
            if isinstance(app, QApplication):
                ThemeManager.apply_theme(app, self.container.settings.theme)
            self._update_all_icons()

    def _update_all_icons(self) -> None:
        """Refresh all icons across toolbar, sidebars, and views when theme changes."""
        self._toolbar_comp.update_icons(self.icons, self._is_compact_mode)
        self._expanded_sidebar.update_icons(self.icons)
        self._compact_sidebar.update_icons(self.icons)
        self.table_view.viewport().update()

    def _on_open_help(self) -> None:
        self._actions_ctrl.show_help(self)

    def _on_table_double_clicked(self) -> None:
        self._on_show_details()

    def _on_show_details(self) -> None:
        dl = self._get_selected_download()
        if dl is None:
            return
        self._actions_ctrl.show_details(self, dl, self.container.segment_repo)

    def _show_context_menu(self, pos: QPoint) -> None:
        dl = self._get_selected_download()
        if dl is None:
            return

        global_pos = self.table_view.viewport().mapToGlobal(pos)
        self._context_menu_ctrl.show_context_menu(
            parent=self,
            pos=global_pos,
            download=dl,
            icons=self.icons,
            on_resume=self._on_resume_selected,
            on_pause=self._on_pause_selected,
            on_cancel=self._on_cancel_selected,
            on_open_folder=self._open_folder,
            on_open_file=self._open_file,
            on_copy_link=self._copy_link,
            on_refresh_link=self._on_refresh_link_selected,
            on_select_completed=self._select_completed,
            on_select_failed=self._select_failed,
            on_select_all=self.table_view.selectAll,
            on_show_details=self._on_show_details,
            on_delete=self._on_delete_selected,
        )

    def _select_completed(self) -> None:
        for row in range(self.table_model.rowCount()):
            dl = self.table_model.get_download(row)
            if dl is not None and dl.status == DownloadStatus.COMPLETED:
                self.table_view.selectRow(row)

    def _select_failed(self) -> None:
        for row in range(self.table_model.rowCount()):
            dl = self.table_model.get_download(row)
            if dl is not None and dl.status in (DownloadStatus.FAILED, DownloadStatus.CANCELLED):
                self.table_view.selectRow(row)

    def _copy_link(self, url: str) -> None:
        self._file_service.copy_link(url)

    def _open_folder(self, path: Path) -> None:
        self._file_service.open_folder(self, path)

    def _open_file(self, file_path: Path) -> None:
        self._file_service.open_file(self, file_path)

    def _on_progress_updated(
        self,
        download_id: str,
        downloaded_bytes: int,
        total_bytes: int,
        speed_bps: float,
        eta_sec: float,
    ) -> None:
        self.table_model.update_progress(
            download_id, downloaded_bytes, total_bytes, speed_bps, eta_sec
        )
        self._status_bar_comp.set_speed(speed_bps)

    def _on_status_changed(self, download_id: str, status_str: str) -> None:
        self.table_model.update_status(download_id, status_str)
        self._refresh_downloads()

    def _on_download_added(self, _download_id: str) -> None:
        self._refresh_downloads()

    def _on_download_error(self, _download_id: str, error_message: str) -> None:
        self._status_bar_comp.set_status(f"Download failed: {error_message}")
