"""Integration tests for HTTPX streaming client against mock test server."""

import pytest

from app.domain.exceptions.domain_errors import RangeNotSupportedError, ResourceChangedError
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from tests.fixtures.mock_http_server import MockHttpHandler, MockHttpServer


def test_http_stream_client_range_inspection() -> None:
    server = MockHttpServer()
    server.start()
    try:
        client = HttpStreamClient()
        meta = client.inspect(server.url)
        assert meta.status_code == 200
        assert meta.content_length == len(MockHttpHandler.payload)
        assert meta.accept_ranges is True
        assert meta.etag == MockHttpHandler.etag

        # Stream partial byte range [0, 999]
        chunks = list(client.stream_range(server.url, start_byte=0, end_byte=999))
        data = b"".join(chunks)
        assert len(data) == 1000
        assert data == MockHttpHandler.payload[0:1000]

        # Stream second byte range [1000, 1999]
        chunks2 = list(client.stream_range(server.url, start_byte=1000, end_byte=1999))
        data2 = b"".join(chunks2)
        assert len(data2) == 1000
        assert data2 == MockHttpHandler.payload[1000:2000]

        client.close()
    finally:
        server.stop()


def test_stream_range_resumes_normally_when_etag_matches() -> None:
    server = MockHttpServer()
    server.start()
    try:
        client = HttpStreamClient()
        etag = MockHttpHandler.etag

        chunks = list(
            client.stream_range(server.url, start_byte=1000, end_byte=1999, etag=etag)
        )
        data = b"".join(chunks)
        assert data == MockHttpHandler.payload[1000:2000]

        client.close()
    finally:
        server.stop()


def test_stream_range_raises_when_resource_changed_since_etag_was_recorded() -> None:
    server = MockHttpServer()
    server.start()
    try:
        client = HttpStreamClient()
        stale_etag = '"stale-etag-from-before-the-change"'
        assert stale_etag != MockHttpHandler.etag

        stream = client.stream_range(server.url, start_byte=1000, end_byte=1999, etag=stale_etag)
        with pytest.raises(ResourceChangedError):
            list(stream)

        client.close()
    finally:
        server.stop()


def test_stream_range_does_not_send_if_range_from_byte_zero() -> None:
    # start_byte == 0 is a fresh request, not a resume; a stale/absent etag must
    # not block it, even though it would mismatch If-Range semantics.
    server = MockHttpServer()
    server.start()
    try:
        client = HttpStreamClient()
        chunks = list(
            client.stream_range(
                server.url, start_byte=0, end_byte=999, etag='"totally-wrong-etag"'
            )
        )
        data = b"".join(chunks)
        assert data == MockHttpHandler.payload[0:1000]

        client.close()
    finally:
        server.stop()


def test_stream_range_raises_range_not_supported_when_server_ignores_range_for_a_partial_segment() -> None:
    # A multi-segment download's segment 0 requests only a slice of the file
    # (start_byte == 0, but end_byte short of the last byte). If the server
    # ignores Range entirely and returns the full body as 200, the worker
    # would otherwise write the whole file into this one small segment.
    server = MockHttpServer()
    server.start()
    MockHttpHandler.support_ranges = False
    try:
        client = HttpStreamClient()
        stream = client.stream_range(server.url, start_byte=0, end_byte=999)
        with pytest.raises(RangeNotSupportedError):
            list(stream)

        client.close()
    finally:
        MockHttpHandler.support_ranges = True
        server.stop()


def test_stream_range_single_segment_full_file_200_is_not_mistaken_for_unsupported_range() -> None:
    # A legitimate single-segment download requests [0, total-1]. Even if the
    # server has no Range support and answers 200, the body size matches the
    # requested size exactly, so this must succeed rather than raise.
    server = MockHttpServer()
    server.start()
    MockHttpHandler.support_ranges = False
    try:
        client = HttpStreamClient()
        total = len(MockHttpHandler.payload)
        chunks = list(client.stream_range(server.url, start_byte=0, end_byte=total - 1))
        data = b"".join(chunks)
        assert data == MockHttpHandler.payload

        client.close()
    finally:
        MockHttpHandler.support_ranges = True
        server.stop()
