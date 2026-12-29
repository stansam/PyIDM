"""Mappers converting between SQLAlchemy ORM models and pure domain entities."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import (
    parse_download_id,
    parse_queue_id,
    parse_segment_id,
)
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.persistence.models import DownloadModel, DownloadSegmentModel
from app.shared.types import Priority

logger = logging.getLogger(__name__)


class ModelMapper:
    """Bidirectional mapping between Domain Entities and SQLAlchemy Models."""

    @staticmethod
    def to_download_model(entity: Download) -> DownloadModel:
        retry_policy_dict: dict[str, float | int | bool] = {
            "max_attempts": entity.retry_policy.max_attempts,
            "base_delay_seconds": entity.retry_policy.base_delay_seconds,
            "max_delay_seconds": entity.retry_policy.max_delay_seconds,
            "multiplier": entity.retry_policy.multiplier,
            "jitter": entity.retry_policy.jitter,
        }
        return DownloadModel(
            id=str(entity.id),
            url=entity.url.raw,
            destination_directory=str(entity.destination_directory),
            filename=entity.filename,
            status=entity.status.value,
            strategy=entity.strategy.value if entity.strategy else None,
            total_size=entity.total_size,
            downloaded_bytes=entity.downloaded_bytes,
            connection_count=entity.connection_count,
            priority=int(entity.priority),
            category=entity.category.value,
            queue_id=str(entity.queue_id) if entity.queue_id else None,
            etag=entity.etag,
            last_modified=entity.last_modified,
            content_type=entity.content_type,
            custom_headers=json.dumps(entity.custom_headers.to_dict()),
            error_message=entity.error_message,
            error_category=entity.error_category.value if entity.error_category else None,
            speed_limit_bps=entity.speed_limit_bps,
            created_at=int(entity.created_at.timestamp() * 1000),
            started_at=int(entity.started_at.timestamp() * 1000) if entity.started_at else None,
            completed_at=int(entity.completed_at.timestamp() * 1000)
            if entity.completed_at
            else None,
            media_type=entity.media_type,
            variant=json.dumps(entity.variant) if entity.variant is not None else None,
            companion_audio_url=entity.companion_audio_url,
            is_live=entity.is_live,
            codecs=entity.codecs,
            expected_checksum=entity.expected_checksum,
            checksum_algo=entity.checksum_algo,
            retry_policy=json.dumps(retry_policy_dict),
        )

    @staticmethod
    def to_download_entity(model: DownloadModel) -> Download:
        headers_dict: dict[str, str] = {}
        if model.custom_headers:
            try:
                headers_dict = json.loads(model.custom_headers)
            except json.JSONDecodeError as e:
                logger.warning(
                    f"Failed to decode custom_headers for download {model.id}: {e}. "
                    f"Raw data: {model.custom_headers[:200]}"
                )
                headers_dict = {}
            except Exception as e:
                logger.warning(f"Unexpected error decoding custom_headers for download {model.id}: {e}")
                headers_dict = {}

        variant_dict: dict[str, object] | None = None
        if model.variant:
            try:
                parsed_variant: object = json.loads(model.variant)
                variant_dict = parsed_variant if isinstance(parsed_variant, dict) else None
            except json.JSONDecodeError as e:
                logger.warning(
                    f"Failed to decode variant for download {model.id}: {e}. "
                    f"Raw data: {model.variant[:200]}"
                )
                variant_dict = None
            except Exception as e:
                logger.warning(f"Unexpected error decoding variant for download {model.id}: {e}")
                variant_dict = None

        retry_policy = RetryPolicy()
        if model.retry_policy:
            try:
                parsed_retry_policy: object = json.loads(model.retry_policy)
                if isinstance(parsed_retry_policy, dict):
                    defaults = RetryPolicy()
                    retry_policy = RetryPolicy(
                        max_attempts=int(
                            parsed_retry_policy.get("max_attempts", defaults.max_attempts)
                        ),
                        base_delay_seconds=float(
                            parsed_retry_policy.get(
                                "base_delay_seconds", defaults.base_delay_seconds
                            )
                        ),
                        max_delay_seconds=float(
                            parsed_retry_policy.get(
                                "max_delay_seconds", defaults.max_delay_seconds
                            )
                        ),
                        multiplier=float(
                            parsed_retry_policy.get("multiplier", defaults.multiplier)
                        ),
                        jitter=bool(parsed_retry_policy.get("jitter", defaults.jitter)),
                    )
            except json.JSONDecodeError as e:
                logger.warning(
                    f"Failed to decode retry_policy for download {model.id}: {e}. "
                    f"Raw data: {model.retry_policy[:200]}"
                )
                retry_policy = RetryPolicy()
            except Exception as e:
                logger.warning(f"Unexpected error decoding retry_policy for download {model.id}: {e}")
                retry_policy = RetryPolicy()

        return Download(
            id=parse_download_id(model.id),
            url=DownloadUrl.parse(model.url),
            destination_directory=Path(model.destination_directory),
            filename=model.filename,
            status=DownloadStatus(model.status),
            strategy=DownloadStrategy(model.strategy) if model.strategy else None,
            total_size=model.total_size,
            downloaded_bytes=model.downloaded_bytes,
            connection_count=model.connection_count,
            priority=Priority(model.priority),
            category=DownloadCategory(model.category),
            queue_id=parse_queue_id(model.queue_id) if model.queue_id else None,
            custom_headers=HttpHeaders(headers_dict),
            etag=model.etag,
            last_modified=model.last_modified,
            content_type=model.content_type,
            error_message=model.error_message,
            error_category=FailureCategory(model.error_category) if model.error_category else None,
            speed_limit_bps=model.speed_limit_bps,
            created_at=datetime.fromtimestamp(model.created_at / 1000.0, tz=UTC),
            started_at=datetime.fromtimestamp(model.started_at / 1000.0, tz=UTC)
            if model.started_at
            else None,
            completed_at=datetime.fromtimestamp(model.completed_at / 1000.0, tz=UTC)
            if model.completed_at
            else None,
            media_type=model.media_type,
            variant=variant_dict,
            companion_audio_url=model.companion_audio_url,
            is_live=model.is_live,
            codecs=model.codecs,
            expected_checksum=model.expected_checksum,
            checksum_algo=model.checksum_algo,
            retry_policy=retry_policy,
        )

    @staticmethod
    def to_segment_model(entity: DownloadSegment) -> DownloadSegmentModel:
        return DownloadSegmentModel(
            id=str(entity.id),
            download_id=str(entity.download_id),
            segment_index=entity.segment_index,
            start_byte=entity.byte_range.start,
            end_byte=entity.byte_range.end,
            downloaded_bytes=entity.downloaded_bytes,
            status=entity.status.value,
            temp_file_path=str(entity.temp_file_path) if entity.temp_file_path else None,
            retry_count=entity.retry_count,
            started_at=int(entity.started_at.timestamp() * 1000) if entity.started_at else None,
            completed_at=int(entity.completed_at.timestamp() * 1000)
            if entity.completed_at
            else None,
        )

    @staticmethod
    def to_segment_entity(model: DownloadSegmentModel) -> DownloadSegment:
        return DownloadSegment(
            id=parse_segment_id(model.id),
            download_id=parse_download_id(model.download_id),
            segment_index=model.segment_index,
            byte_range=ByteRange(start=model.start_byte, end=model.end_byte),
            status=SegmentStatus(model.status),
            downloaded_bytes=model.downloaded_bytes,
            temp_file_path=Path(model.temp_file_path) if model.temp_file_path else None,
            retry_count=model.retry_count,
            started_at=datetime.fromtimestamp(model.started_at / 1000.0, tz=UTC)
            if model.started_at
            else None,
            completed_at=datetime.fromtimestamp(model.completed_at / 1000.0, tz=UTC)
            if model.completed_at
            else None,
        )
