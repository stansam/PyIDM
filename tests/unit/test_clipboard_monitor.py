"""Unit tests for ClipboardMonitor.set_enabled (UI-04: live settings toggle)."""

from PySide6.QtWidgets import QApplication

from app.infrastructure.system.clipboard_monitor import ClipboardMonitor

_app = QApplication.instance() or QApplication([])


def test_set_enabled_false_detaches_listener_and_stops_callbacks() -> None:
    calls: list[str] = []
    monitor = ClipboardMonitor(on_url_detected=calls.append, enabled=True)

    assert monitor._clipboard is not None

    monitor.set_enabled(False)

    assert monitor.enabled is False
    assert monitor._clipboard is None


def test_set_enabled_true_reattaches_listener_when_previously_disabled() -> None:
    calls: list[str] = []
    monitor = ClipboardMonitor(on_url_detected=calls.append, enabled=False)

    assert monitor.enabled is False
    assert monitor._clipboard is None

    monitor.set_enabled(True)

    # pyrefly narrows monitor.enabled to Literal[False] from the assertion
    # above and (incorrectly) treats it as still true after set_enabled()
    # mutates it in place; bool() sidesteps that false positive.
    assert bool(monitor.enabled) is True
    assert monitor._clipboard is not None


def test_set_enabled_true_is_a_no_op_when_already_attached() -> None:
    monitor = ClipboardMonitor(on_url_detected=lambda _url: None, enabled=True)
    first_clipboard = monitor._clipboard

    monitor.set_enabled(True)

    assert monitor._clipboard is first_clipboard
