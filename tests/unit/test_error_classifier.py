"""Unit tests for ErrorClassifier's handling of ResourceChangedError."""

import threading

from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.exceptions.domain_errors import ResourceChangedError
from app.engine.retry.retry_coordinator import ErrorClassifier, RetryCoordinator


def test_resource_changed_error_classifies_as_resource_changed() -> None:
    exc = ResourceChangedError("https://example.com/file.zip")
    assert ErrorClassifier.classify(exc) == FailureCategory.RESOURCE_CHANGED


def test_resource_changed_category_is_not_retryable() -> None:
    coordinator = RetryCoordinator(threading.Event())
    assert coordinator.is_retryable(FailureCategory.RESOURCE_CHANGED) is False
