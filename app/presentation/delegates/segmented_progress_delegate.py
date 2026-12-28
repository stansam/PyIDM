"""Custom QStyledItemDelegate rendering multi-segment progress bars."""

from __future__ import annotations

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem
from typing_extensions import override

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus


class SegmentedProgressBarDelegate(QStyledItemDelegate):
    """Paints hardware-accelerated segmented progress bars directly into table cells."""

    # Color palette matching dark modern UI (page.jfif / compact.jfif)
    BG_COLOR = QColor("#27272a")  # Zinc-800
    BORDER_COLOR = QColor("#3f3f46")  # Zinc-700
    TEXT_COLOR = QColor("#f4f4f5")  # Zinc-100

    COLOR_COMPLETED = QColor("#10b981")  # Emerald-500
    COLOR_DOWNLOADING = QColor("#3b82f6")  # Blue-500
    COLOR_PAUSED = QColor("#f59e0b")  # Amber-500
    COLOR_FAILED = QColor("#ef4444")  # Red-500
    COLOR_DEFAULT = QColor("#64748b")  # Slate-500

    @override
    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        """Paint custom progress bar when rendering the Progress column."""
        opt = option  # type: QStyleOptionViewItem

        data_obj = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data_obj, Download):
            super().paint(painter, opt, index)
            return

        download: Download = data_obj

        # Calculate progress ratio - S36B: Use progress_ratio property
        ratio = download.progress_ratio

        color = self.COLOR_DEFAULT
        if download.status == DownloadStatus.COMPLETED:
            color = self.COLOR_COMPLETED
        elif download.status in (
            DownloadStatus.DOWNLOADING,
            DownloadStatus.INSPECTING,
            DownloadStatus.ASSEMBLING,
            DownloadStatus.VERIFYING,
        ):
            color = self.COLOR_DOWNLOADING
        elif download.status in (
            DownloadStatus.PAUSED,
            DownloadStatus.PAUSING,
            DownloadStatus.QUEUED,
        ):
            color = self.COLOR_PAUSED
        elif download.status in (DownloadStatus.FAILED, DownloadStatus.CANCELLED):
            color = self.COLOR_FAILED

        # UI-03: per-segment ratios, when the model has live data for this
        # download's active segments. Falls back to the single aggregate bar
        # below for single-connection downloads or before the first chunk
        # of any segment has arrived.
        segment_ratios: list[float] = []
        model = index.model()
        if model is not None and hasattr(model, "get_segment_progress"):
            segment_ratios = model.get_segment_progress(str(download.id))

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Draw selection background if selected.
        # PySide6's .pyi stubs declare QStyleOption's attributes with the
        # legacy `x = ...  # type: T` comment form rather than `x: T = ...`;
        # mypy understands that form (hence no mypy ignore is needed here),
        # but pyrefly does not, so it infers these attributes as the literal
        # `...` (EllipsisType) and needs its own, separate suppression.
        if opt.state & QStyle.StateFlag.State_Selected:  # pyrefly: ignore[unsupported-operation]
            painter.fillRect(opt.rect, opt.palette.highlight())  # pyrefly: ignore[no-matching-overload, missing-attribute]

        # Inner bar bounds with margins
        margin_x = 8
        margin_y = 6
        bar_rect = QRect(
            opt.rect.x() + margin_x,  # pyrefly: ignore[missing-attribute]
            opt.rect.y() + margin_y,  # pyrefly: ignore[missing-attribute]
            max(0, opt.rect.width() - (margin_x * 2)),  # pyrefly: ignore[missing-attribute]
            max(0, opt.rect.height() - (margin_y * 2)),  # pyrefly: ignore[missing-attribute]
        )

        radius = 4

        # Background track
        painter.setPen(self.BORDER_COLOR)
        painter.setBrush(self.BG_COLOR)
        painter.drawRoundedRect(bar_rect, radius, radius)

        if len(segment_ratios) > 1:
            self._paint_segmented_fill(painter, bar_rect, segment_ratios, color)
        else:
            # Single aggregate bar: no live per-segment data yet (or only one segment).
            fill_width = int(bar_rect.width() * ratio)
            if fill_width > 0:
                fill_rect = QRect(bar_rect.x(), bar_rect.y(), fill_width, bar_rect.height())
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawRoundedRect(fill_rect, radius, radius)

        # Progress text label (e.g. "75.4%")
        pct_text = (
            f"{ratio * 100.0:.1f}%"
            if download.total_size > 0 or download.status == DownloadStatus.COMPLETED
            else "--"
        )
        painter.setPen(self.TEXT_COLOR)
        font = QFont(opt.font) if isinstance(opt.font, QFont) else QFont()
        font.setPointSize(max(8, font.pointSize() - 1))
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(bar_rect, Qt.AlignmentFlag.AlignCenter, pct_text)

        painter.restore()

    def _paint_segmented_fill(
        self,
        painter: QPainter,
        bar_rect: QRect,
        segment_ratios: list[float],
        color: QColor,
    ) -> None:
        """Paint one filled box per segment, each sized to its own byte range share."""
        count = len(segment_ratios)
        gap = 1
        slot_width = (bar_rect.width() - gap * (count - 1)) / count
        if slot_width <= 0:
            return

        x = float(bar_rect.x())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        for seg_ratio in segment_ratios:
            fill_width = int(slot_width * max(0.0, min(1.0, seg_ratio)))
            if fill_width > 0:
                painter.drawRect(QRect(int(x), bar_rect.y(), fill_width, bar_rect.height()))
            x += slot_width + gap

    @override
    def sizeHint(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        """Provide comfortable row height for progress bar painting."""
        base_size = super().sizeHint(option, index)
        return QSize(base_size.width(), max(base_size.height(), 32))
