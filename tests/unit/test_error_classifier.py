"""Unit tests for ErrorClassifier's handling of ResourceChangedError."""

import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx

from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.exceptions.domain_errors import RangeNotSupportedError, ResourceChangedError
from app.engine.retry.retry_coordinator import ErrorClassifier, RetryCoordinator


def _rate_limited_error(retry_after: str | None) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com/file.zip")
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    response = httpx.Response(429, headers=headers, request=request)
    return httpx.HTTPStatusError("rate limited", request=request, response=response)


def test_resource_changed_error_classifies_as_resource_changed() -> None:
    exc = ResourceChangedError("https://example.com/file.zip")
    assert ErrorClassifier.classify(exc) == FailureCategory.RESOURCE_CHANGED


def test_resource_changed_category_is_not_retryable() -> None:
    coordinator = RetryCoordinator(threading.Event())
    assert coordinator.is_retryable(FailureCategory.RESOURCE_CHANGED) is False


def test_range_not_supported_error_classifies_as_range_not_supported() -> None:
    exc = RangeNotSupportedError("https://example.com/file.zip")
    assert ErrorClassifier.classify(exc) == FailureCategory.RANGE_NOT_SUPPORTED


def test_range_not_supported_category_is_not_retryable() -> None:
    coordinator = RetryCoordinator(threading.Event())
    assert coordinator.is_retryable(FailureCategory.RANGE_NOT_SUPPORTED) is False


def test_extract_retry_after_parses_delay_seconds_grammar() -> None:
    exc = _rate_limited_error("120")
    assert ErrorClassifier.extract_retry_after(exc) == 120.0


def test_extract_retry_after_parses_http_date_grammar() -> None:
    target = datetime.now(UTC) + timedelta(seconds=90)
    exc = _rate_limited_error(format_datetime(target, usegmt=True))
    delay = ErrorClassifier.extract_retry_after(exc)
    assert delay is not None
    assert 85.0 <= delay <= 90.0


def test_extract_retry_after_returns_none_for_malformed_header() -> None:
    exc = _rate_limited_error("not-a-valid-value")
    assert ErrorClassifier.extract_retry_after(exc) is None


def test_extract_retry_after_returns_none_when_header_absent() -> None:
    exc = _rate_limited_error(None)
    assert ErrorClassifier.extract_retry_after(exc) is None


def test_extract_retry_after_returns_none_for_non_429_status() -> None:
    request = httpx.Request("GET", "https://example.com/file.zip")
    response = httpx.Response(503, headers={"Retry-After": "30"}, request=request)
    exc = httpx.HTTPStatusError("server error", request=request, response=response)
    assert ErrorClassifier.extract_retry_after(exc) is None


def test_extract_retry_after_returns_none_for_non_http_status_error() -> None:
    assert ErrorClassifier.extract_retry_after(ResourceChangedError("https://example.com")) is None
