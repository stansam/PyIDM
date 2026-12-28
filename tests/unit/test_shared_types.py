"""Unit tests for shared primitives."""

from app.shared.types import Priority


def test_priority_ordering() -> None:
    assert Priority.LOW < Priority.NORMAL < Priority.HIGH < Priority.URGENT
