"""IDM-style Download Confirmation Dialog prompting for filename, destination, and start options."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.services.category_classifier import CategoryClassifier
from app.domain.downloads.services.filename_resolver import FilenameResolver
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.presentation.icons import (
    IconColor,
    IconName,
    IconSize,
    get_icon_manager,
)

_PROBE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def format_bytes_detailed(bytes_val: int) -> str:
    """Format bytes into human-readable size with exact byte breakdown."""
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(bytes_val)
    unit_idx = 0
    while val >= 1024 and unit_idx < len(units) - 1:
        val /= 1024
        unit_idx += 1
    decimals = 2 if unit_idx > 0 else 0
    formatted_exact = f"{bytes_val:,} bytes"
    return f"{val:.{decimals}f} {units[unit_idx]} ({formatted_exact})"


class SizeProbeThread(QThread):
    """Background worker that actively queries HTTP headers or stream manifests for exact file size."""

    size_resolved = Signal(str, int)
    content_type_resolved = Signal(str)

    def __init__(
        self,
        url: str,
        http_client: HttpStreamClient,
        page_url: str | None = None,
        headers: dict[str, str] | None = None,
        cookies: str | None = None,
    ) -> None:
        super().__init__()
        self.url = url
        self.http_client = http_client
        self.page_url = page_url
        self.custom_headers = headers or {}
        self.cookies = cookies or ""

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"User-Agent": _PROBE_USER_AGENT}
        # S24B: Use custom headers from metadata
        headers.update(self.custom_headers)
        if self.cookies:
            headers["Cookie"] = self.cookies
        if self.page_url:
            headers["Referer"] = self.page_url
        return headers

    def run(self) -> None:
        try:
            # 1. HLS playlist check
            lower_url = self.url.lower().split("?")[0]
            if lower_url.endswith(".m3u8"):
                self._probe_hls()
                return

            if self.isInterruptionRequested():
                return

            # CONF-05: reuse the shared, already-tested HttpStreamClient.inspect()
            # (HEAD then a single-byte Range probe) instead of a second, weaker
            # raw-httpx reimplementation of the same HEAD/Range logic.
            try:
                meta = self.http_client.inspect(self.url, HttpHeaders(self._build_headers()))
            except Exception:
                return

            if self.isInterruptionRequested():
                return

            if meta.content_length and meta.content_length > 0:
                self.size_resolved.emit(
                    format_bytes_detailed(meta.content_length), meta.content_length
                )
            if meta.content_type:
                # CONF-04: content_type is only known once this async probe
                # resolves; let the dialog re-classify the category with it.
                self.content_type_resolved.emit(meta.content_type)
        except Exception:
            pass

    def _probe_hls(self) -> None:
        try:
            headers = self._build_headers()

            with httpx.Client(follow_redirects=True, timeout=5.0) as client:
                resp = client.get(self.url, headers=headers)
                if resp.status_code == 200:
                    text = resp.text
                    if "#EXT-X-STREAM-INF" in text:
                        bandwidths = [
                            int(m.group(1)) for m in re.finditer(r"BANDWIDTH=(\d+)", text)
                        ]
                        bw_info = (
                            f"{max(bandwidths) // 1000} kbps" if bandwidths else "Multi-Quality"
                        )
                        self.size_resolved.emit(
                            f"HLS Master ({len(bandwidths)} Streams, Max {bw_info})", 0
                        )
                        return
                    elif "#EXTINF" in text:
                        durations = [
                            float(m.group(1)) for m in re.finditer(r"#EXTINF:([\d.]+)", text)
                        ]
                        total_sec = sum(durations)
                        est_bytes = int(2500000 * total_sec / 8)
                        mins = int(total_sec // 60)
                        secs = int(total_sec % 60)
                        time_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
                        self.size_resolved.emit(
                            f"{format_bytes_detailed(est_bytes)} ({time_str} stream)",
                            est_bytes,
                        )
                        return
        except Exception:
            pass


class DownloadConfirmationDialog(QDialog):
    """Prominent IDM-style download prompt displaying file details and destination."""

    def __init__(
        self,
        url: str,
        http_client: HttpStreamClient | None = None,
        suggested_filename: str | None = None,
        default_dir: Path | None = None,
        size_str: str | None = None,
        page_url: str | None = None,
        default_connections: int = 4,
        start_probe: bool = True,
        metadata: dict[str, object] | None = None,  # S22A, S25B: Rich metadata from Node 2
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.icons = get_icon_manager()
        self.raw_url = url
        self.http_client = http_client or HttpStreamClient()
        self.page_url = page_url
        self.metadata = metadata or {}
        self.selected_dir = default_dir or (Path.home() / "Downloads" / "PyIDM")
        self.start_immediately = True
        self._probe_thread: SizeProbeThread | None = None
        # CONF-04: once the user picks a category themselves, the async probe's
        # content-type-based reclassification must not overwrite their choice.
        self._category_manually_changed = False

        self.setWindowTitle("Download File Info — PyIDM")
        self.setWindowIcon(self.icons.get(IconName.DOWNLOAD, IconColor.PRIMARY))
        self.resize(580, 350)  # Slightly taller for variant picker
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(10)

        # 1. URL Row
        self.url_edit = QLineEdit(self.raw_url)
        self.url_edit.setReadOnly(True)
        self.url_edit.addAction(
            self.icons.get(IconName.LINK, IconColor.MUTED, IconSize.SMALL),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        form.addRow("URL:", self.url_edit)

        # 2. File Name & Extension Preservation Row
        # S27B: Trust container from metadata (authoritative from Node 1 normaliser)
        container_from_meta = self.metadata.get("container")
        if container_from_meta and isinstance(container_from_meta, str):
            self.expected_extension = f".{container_from_meta.lstrip('.')}"
            # When container is from metadata, derive initial_name from suggested_filename or URL
            try:
                parsed_url = DownloadUrl.parse(self.raw_url)
                initial_name = FilenameResolver.resolve(suggested_filename, parsed_url, set())
            except Exception:
                initial_name = suggested_filename or "download.mp4"
        else:
            try:
                parsed_url = DownloadUrl.parse(self.raw_url)
                initial_name = FilenameResolver.resolve(suggested_filename, parsed_url, set())
            except Exception:
                initial_name = suggested_filename or "download.mp4"

            raw_suffix = Path(initial_name).suffix.lower()
            if raw_suffix in (".m3u8", ".mpd"):
                initial_name = f"{Path(initial_name).stem}.mp4"
                self.expected_extension = ".mp4"
            elif raw_suffix in {
                ".mp4",
                ".webm",
                ".mkv",
                ".mov",
                ".avi",
                ".ts",
                ".m4a",
                ".mp3",
                ".flv",
            }:
                self.expected_extension = raw_suffix
            else:
                self.expected_extension = raw_suffix if raw_suffix else ".mp4"

        stem = Path(initial_name).stem if Path(initial_name).suffix else initial_name
        self.filename_stem_edit = QLineEdit(stem)
        self.filename_stem_edit.addAction(
            self.icons.get(IconName.FILE, IconColor.PRIMARY, IconSize.SMALL),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self.filename_stem_edit.setToolTip(
            "Edit file name (file extension and type are preserved automatically)"
        )

        # File format dropdown - S27B: Lock to metadata container, no user override
        self.ext_combo = QComboBox()
        self.ext_combo.addItem(self.expected_extension)
        self.ext_combo.setCurrentText(self.expected_extension)
        self.ext_combo.setEnabled(False)  # Locked - container is authoritative from Node 1
        self.ext_combo.setToolTip("File format (determined by source)")

        fn_layout = QHBoxLayout()
        fn_layout.addWidget(self.filename_stem_edit, 1)
        fn_layout.addWidget(self.ext_combo, 0)
        form.addRow("File Name:", fn_layout)

        # 3. Save To Row
        dir_layout = QHBoxLayout()
        self.dir_edit = QLineEdit(str(self.selected_dir))
        self.dir_edit.setReadOnly(True)
        browse_btn = QPushButton("Browse...")
        browse_btn.setIcon(
            self.icons.get(IconName.FOLDER_OPEN, IconColor.SECONDARY, IconSize.SMALL)
        )
        browse_btn.clicked.connect(self._on_browse)
        dir_layout.addWidget(self.dir_edit)
        dir_layout.addWidget(browse_btn)
        form.addRow("Save To:", dir_layout)

        # 4. Details Row (File Size, Category, Variant, Live)
        details_layout = QHBoxLayout()
        clean_size = size_str.strip() if size_str and size_str.strip() else ""
        if clean_size and "Unknown" not in clean_size and "Master" not in clean_size:
            size_display = clean_size
        else:
            size_display = "Probing file size..."

        self.size_label = QLabel(f"<b>{size_display}</b>")
        self.size_label.setStyleSheet("color: #38bdf8;")
        details_layout.addWidget(self.size_label)

        details_layout.addSpacing(24)
        details_layout.addWidget(QLabel("Category:"))
        self.category_combo = QComboBox()
        for cat in DownloadCategory:
            self.category_combo.addItem(cat.value.capitalize(), cat)
        # Classify automatically
        self._initial_name = initial_name
        detected_cat = CategoryClassifier.classify(None, initial_name)
        cat_idx = self.category_combo.findData(detected_cat)
        if cat_idx >= 0:
            self.category_combo.setCurrentIndex(cat_idx)
        # Connected after the initial programmatic setCurrentIndex above, so
        # only a real user interaction (or the one later setCurrentIndex call
        # this flag itself guards) ever marks the category as manually chosen.
        self.category_combo.currentIndexChanged.connect(self._on_category_manually_changed)
        details_layout.addWidget(self.category_combo)

        # S25B: Variant picker for HLS/DASH
        self.variant_combo = QComboBox()
        self.variant_combo.setEnabled(False)
        variant = self.metadata.get("variant")
        if variant and isinstance(variant, dict):
            media_type = self.metadata.get("media_type")
            if media_type in ("HLS", "DASH"):
                self.variant_combo.setEnabled(True)
                # For now, show the variant quality/label
                quality = variant.get("quality_label") or variant.get("quality") or "Auto"
                self.variant_combo.addItem(f"{quality} (selected by browser)")
                # Could add more variants if we had the full list

        details_layout.addSpacing(24)
        details_layout.addWidget(QLabel("Quality:"))
        details_layout.addWidget(self.variant_combo)

        # Live indicator
        is_live = self.metadata.get("is_live", False)
        if is_live:
            live_label = QLabel("🔴 LIVE")
            live_label.setStyleSheet("color: #ef4444; font-weight: bold;")
            details_layout.addWidget(live_label)

        details_layout.addSpacing(24)
        details_layout.addWidget(QLabel("Connections:"))
        self.conn_spin = QSpinBox()
        self.conn_spin.setRange(1, 32)
        self.conn_spin.setValue(default_connections)
        details_layout.addWidget(self.conn_spin)
        form.addRow("Details:", details_layout)

        layout.addLayout(form)
        layout.addStretch()

        # 5. Bottom Action Buttons: 'Start Download' and 'Cancel'
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self.start_btn = QPushButton("Start Download")
        self.start_btn.setDefault(True)
        self.start_btn.setStyleSheet("font-weight: bold; padding: 6px 18px;")
        self.start_btn.setIcon(self.icons.get(IconName.RESUME, IconColor.SUCCESS, IconSize.SMALL))
        self.start_btn.clicked.connect(self._on_start_now)
        btn_layout.addWidget(self.start_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setStyleSheet("padding: 6px 14px;")
        self.cancel_btn.clicked.connect(self._on_cancel)
        btn_layout.addWidget(self.cancel_btn)

        layout.addLayout(btn_layout)

        # Launch size probe worker thread if requested
        if start_probe:
            # S24B: Pass headers/cookies from metadata to probe thread
            headers = self.metadata.get("headers")
            cookies = self.metadata.get("cookies")
            if isinstance(headers, dict):
                headers_typed: dict[str, str] = {str(k): str(v) for k, v in headers.items()}
            else:
                headers_typed = {}
            cookies_str = str(cookies) if cookies else ""
            self._probe_thread = SizeProbeThread(
                self.raw_url,
                http_client=self.http_client,
                page_url=self.page_url,
                headers=headers_typed,
                cookies=cookies_str,
            )
            self._probe_thread.size_resolved.connect(self._on_size_resolved)
            self._probe_thread.content_type_resolved.connect(self._on_content_type_resolved)
            self._probe_thread.start()

    def _on_size_resolved(self, formatted_size: str, _size_bytes: int) -> None:
        """Dynamically update the size label when the exact byte count is retrieved."""
        self.size_label.setText(f"<b>{formatted_size}</b>")
        self.size_label.setStyleSheet("color: #4ade80;")

    def _on_category_manually_changed(self) -> None:
        self._category_manually_changed = True

    def _on_content_type_resolved(self, content_type: str) -> None:
        """CONF-04: re-classify the category once the async probe learns the
        real content-type, unless the user has already picked one themselves."""
        if self._category_manually_changed:
            return
        detected_cat = CategoryClassifier.classify(content_type, self._initial_name)
        cat_idx = self.category_combo.findData(detected_cat)
        if cat_idx >= 0 and cat_idx != self.category_combo.currentIndex():
            self.category_combo.blockSignals(True)
            self.category_combo.setCurrentIndex(cat_idx)
            self.category_combo.blockSignals(False)

    def _on_browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Save Directory", str(self.selected_dir)
        )
        if chosen:
            self.selected_dir = Path(chosen)
            self.dir_edit.setText(str(self.selected_dir))

    def _on_start_now(self) -> None:
        if self._validate():
            self.start_immediately = True
            self.accept()

    def _on_cancel(self) -> None:
        self.start_immediately = False
        self.reject()

    def _validate(self) -> bool:
        if not self.filename_stem_edit.text().strip():
            QMessageBox.warning(self, "Invalid Filename", "File name cannot be empty.")
            return False
        return True

    def closeEvent(self, event: object) -> None:  # noqa: N802
        if self._probe_thread is not None and self._probe_thread.isRunning():
            self._probe_thread.requestInterruption()
            self._probe_thread.quit()
            self._probe_thread.wait(2000)
        super().closeEvent(event)  # type: ignore[arg-type]

    def get_result(self) -> tuple[str, str, Path, int, DownloadCategory, dict[str, object]]:
        """Returns (url, filename, destination_directory, connections, category, metadata).

        Guarantees that file type and file extension are strictly preserved upon renaming.
        """
        clean_stem = FilenameResolver.sanitize(self.filename_stem_edit.text().strip())
        chosen_ext = self.ext_combo.currentText().strip()

        # If user included extension in stem field, remove it to prevent duplicates (e.g. video.mp4.mp4)
        if chosen_ext and clean_stem.lower().endswith(chosen_ext.lower()):
            clean_stem = clean_stem[: -len(chosen_ext)]

        final_filename = f"{clean_stem}{chosen_ext}"
        category_data = self.category_combo.currentData()
        # Ensure category is a DownloadCategory enum (defensive: currentData() should return enum)
        if isinstance(category_data, DownloadCategory):
            category = category_data
        elif isinstance(category_data, str):
            try:
                category = DownloadCategory(category_data.upper())
            except ValueError:
                category = DownloadCategory.OTHER
        else:
            category = DownloadCategory.OTHER

        # Return metadata for downstream use
        returned_metadata = {
            "media_type": self.metadata.get("media_type"),
            "variant": self.metadata.get("variant"),
            "companion_audio_url": self.metadata.get("companion_audio_url"),
            "is_live": self.metadata.get("is_live"),
            "codecs": self.metadata.get("codecs"),
            "cookies": self.metadata.get("cookies"),
            "headers": self.metadata.get("headers"),
        }

        return (
            self.url_edit.text().strip(),
            final_filename,
            self.selected_dir,
            self.conn_spin.value(),
            category,
            returned_metadata,
        )
