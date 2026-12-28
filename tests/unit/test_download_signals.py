"""Unit test for UI-03: DownloadSignalEmitter.report_segment_progress must actually emit."""

from __future__ import annotations

from app.application.signals.download_signals import DownloadSignalEmitter
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id


def test_report_segment_progress_emits_segment_progress_updated(qtbot) -> None:  # type: ignore[no-untyped-def]
    emitter = DownloadSignalEmitter()
    download_id = create_download_id()
    segment_id = create_segment_id()

    received: list[tuple[str, str, int, int]] = []
    emitter.segment_progress_updated.connect(
        lambda *args: received.append(args)  # pyrefly: ignore[implicit-any-lambda]
    )

    emitter.report_segment_progress(download_id, segment_id, 500, 1000)

    assert received == [(str(download_id), str(segment_id), 500, 1000)]
