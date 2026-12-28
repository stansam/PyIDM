"""PySide6 TableModel managing download rows with efficient cell repainting."""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPersistentModelIndex, Qt
from typing_extensions import override

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.file_size import FileSize
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.presentation.icons import (
    IconColor,
    IconManager,
    IconName,
    IconSize,
    get_icon_manager,
)


class DownloadTableModel(QAbstractTableModel):
    """Qt TableModel for the main download dashboard."""

    COLUMNS = [
        "File Name",
        "Size",
        "Progress",
        "Speed",
        "ETA",
        "Status",
        "Type",  # S38A: Media type badge (HLS/DASH/PROGRESSIVE/LIVE)
        "Category",
    ]

    def __init__(
        self,
        downloads: list[Download] | None = None,
        icons: IconManager | None = None,
    ) -> None:
        super().__init__()
        self._downloads: list[Download] = downloads or []
        self._speeds: dict[str, float] = {}
        self._etas: dict[str, float] = {}
        self._segment_progress: dict[str, dict[str, float]] = {}
        self._icons = icons or get_icon_manager()

    @override
    def rowCount(  # noqa: N802
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return len(self._downloads)

    @override
    def columnCount(  # noqa: N802
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        return len(self.COLUMNS)

    @override
    def headerData(  # noqa: N802
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> object:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.COLUMNS[section]
        return None

    @override
    def data(  # noqa: N802
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if not index.isValid() or index.row() >= len(self._downloads):
            return None

        dl = self._downloads[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DecorationRole:
            if col == 0:
                return self._icons.get(
                    self._get_category_icon(dl.category),
                    IconColor.PRIMARY,
                    IconSize.COMPACT,
                )
            return None

        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return dl.filename
            if col == 1:
                return FileSize(dl.total_size).formatted
            if col == 2:
                # S36B: Use progress_ratio property from Download entity
                ratio = dl.progress_ratio
                if dl.total_size > 0:
                    return f"{ratio * 100.0:.1f}%"
                if dl.status == DownloadStatus.COMPLETED:
                    return "100.0%"
                return f"{FileSize(dl.downloaded_bytes).formatted}"
            if col == 3:
                bps = self._speeds.get(str(dl.id), 0.0)
                return DownloadSpeed(bps).formatted if bps > 0 else "--"
            if col == 4:
                eta = self._etas.get(str(dl.id), -1.0)
                if eta > 0:
                    m, s = divmod(int(eta), 60)
                    h, m = divmod(m, 60)
                    return f"{h:02d}:{m:02d}:{s:02d}"
                return "--"
            if col == 5:
                return dl.status.value
            if col == 6:
                # S38A: Media type badge
                if dl.is_live:
                    return "LIVE"
                if dl.media_type:
                    return dl.media_type
                return "PROGRESSIVE"
            if col == 7:
                return dl.category.value

        if role == Qt.ItemDataRole.UserRole:
            return dl

        return None

    def set_downloads(self, downloads: list[Download]) -> None:
        self.beginResetModel()
        self._downloads = list(downloads)
        self.endResetModel()

    def get_download(self, row: int) -> Download | None:
        if 0 <= row < len(self._downloads):
            return self._downloads[row]
        return None

    def update_progress(
        self,
        download_id: str,
        downloaded_bytes: int,
        total_bytes: int,
        speed_bps: float,
        eta_sec: float,
    ) -> None:
        for row, dl in enumerate(self._downloads):
            if str(dl.id) == download_id:
                dl.downloaded_bytes = downloaded_bytes
                if total_bytes > 0:
                    dl.total_size = total_bytes
                self._speeds[download_id] = speed_bps
                self._etas[download_id] = eta_sec

                idx_start = self.index(row, 2)
                idx_end = self.index(row, 4)
                self.dataChanged.emit(idx_start, idx_end, [Qt.ItemDataRole.DisplayRole])
                break

    def update_status(self, download_id: str, status_str: str) -> None:
        for row, dl in enumerate(self._downloads):
            if str(dl.id) == download_id:
                # This mirrors a status the engine already validated and persisted
                # (delivered here via Qt signal); set_status() falls back to a
                # direct assignment rather than reject it, since the UI's locally
                # cached copy of dl's prior status is not reliably in lockstep
                # with the real transition history (ARCH-01).
                dl.set_status(DownloadStatus(status_str))
                # S37A: Invalidate speed/ETA caches on terminal status
                if dl.status in (
                    DownloadStatus.COMPLETED,
                    DownloadStatus.FAILED,
                    DownloadStatus.CANCELLED,
                ):
                    self._speeds.pop(str(dl.id), None)
                    self._etas.pop(str(dl.id), None)
                    self._segment_progress.pop(str(dl.id), None)
                idx = self.index(row, 5)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DisplayRole])
                break

    def update_segment_progress(
        self, download_id: str, segment_id: str, downloaded_bytes: int, total_bytes: int
    ) -> None:
        """Record a segment's current ratio for per-segment progress bar rendering."""
        ratio = downloaded_bytes / total_bytes if total_bytes > 0 else 0.0
        self._segment_progress.setdefault(download_id, {})[segment_id] = ratio

        for row, dl in enumerate(self._downloads):
            if str(dl.id) == download_id:
                idx = self.index(row, 2)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.UserRole])
                break

    def get_segment_progress(self, download_id: str) -> list[float]:
        """Return the current per-segment progress ratios for a download, in report order."""
        return list(self._segment_progress.get(download_id, {}).values())

    @staticmethod
    def _get_category_icon(category: DownloadCategory) -> IconName:
        """Map DownloadCategory to corresponding semantic icon identifier."""
        mapping = {
            DownloadCategory.DOCUMENTS: IconName.DOCUMENT,
            DownloadCategory.ARCHIVES: IconName.ARCHIVE,
            DownloadCategory.VIDEOS: IconName.VIDEO,
            DownloadCategory.AUDIO: IconName.AUDIO,
            DownloadCategory.APPLICATIONS: IconName.APPLICATION,
            DownloadCategory.OTHER: IconName.OTHER_FILE,
        }
        return mapping.get(category, IconName.FILE)
