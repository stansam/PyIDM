"""Shared primitives, types, and constants for PyIDM."""

from __future__ import annotations

import enum


class Priority(enum.IntEnum):
    """Execution priority levels for downloads and queues."""

    LOW = 1
    NORMAL = 2
    HIGH = 3
    URGENT = 4
