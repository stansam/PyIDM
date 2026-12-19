"""Tests for database constraints."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.persistence.database import create_sqlite_engine, init_database, create_session_factory
from app.infrastructure.persistence.models import DownloadModel, DownloadSegmentModel
from app.infrastructure.persistence.repositories import SqlDownloadRepository, SqlSegmentRepository
from sqlalchemy.orm import scoped_session


class TestDatabaseConstraints:
    """Tests for database constraints."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = Path(tempfile.mkdtemp())
        self.db_path = self.temp_dir / "test.db"
        
        self.engine = create_sqlite_engine(self.db_path)
        init_database(self.engine)
        self.session_factory = create_session_factory(self.engine)
        
        self.download_repo = SqlDownloadRepository(self.session_factory)
        self.segment_repo = SqlSegmentRepository(self.session_factory, self.temp_dir)

    def teardown_method(self):
        """Clean up."""
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_unique_segment_index_constraint(self):
        """Test duplicate segment index insert raises IntegrityError."""
        download_id = create_download_id()
        
        # Create download
        download = DownloadModel(
            id=str(download_id),
            url="http://example.com/file.zip",
            destination_directory=str(self.temp_dir),
            filename="file.zip",
            status=DownloadStatus.DOWNLOADING.value,
            strategy=DownloadStrategy.SEGMENTED.value,
            total_size=10000,
            downloaded_bytes=0,
            created_at=1000000,
        )
        
        with self.session_factory() as session:
            session.merge(download)
            session.commit()
        
        # Create first segment
        seg1 = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id=str(download_id),
            segment_index=0,
            start_byte=0,
            end_byte=4999,
            downloaded_bytes=5000,
            status=SegmentStatus.COMPLETED.value,
            temp_file_path=None,
        )
        
        with self.session_factory() as session:
            session.merge(seg1)
            session.commit()
        
        # Try to create second segment with same index
        seg2 = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id=str(download_id),
            segment_index=0,  # Duplicate!
            start_byte=5000,
            end_byte=9999,
            downloaded_bytes=5000,
            status=SegmentStatus.COMPLETED.value,
            temp_file_path=None,
        )
        
        with self.session_factory() as session:
            session.merge(seg2)
            with pytest.raises(IntegrityError):
                session.commit()

    def test_download_status_check_constraint(self):
        """Test invalid download status raises IntegrityError."""
        download_id = create_download_id()
        
        download = DownloadModel(
            id=str(download_id),
            url="http://example.com/file.zip",
            destination_directory=str(self.temp_dir),
            filename="file.zip",
            status="INVALID_STATUS",  # Invalid!
            strategy=DownloadStrategy.SEGMENTED.value,
            total_size=10000,
            downloaded_bytes=0,
            created_at=1000000,
        )
        
        with self.session_factory() as session:
            session.merge(download)
            with pytest.raises(IntegrityError):
                session.commit()

    def test_segment_status_check_constraint(self):
        """Test invalid segment status raises IntegrityError."""
        download_id = create_download_id()
        
        # Create download first
        download = DownloadModel(
            id=str(download_id),
            url="http://example.com/file.zip",
            destination_directory=str(self.temp_dir),
            filename="file.zip",
            status=DownloadStatus.DOWNLOADING.value,
            strategy=DownloadStrategy.SEGMENTED.value,
            total_size=10000,
            downloaded_bytes=0,
            created_at=1000000,
        )
        
        with self.session_factory() as session:
            session.merge(download)
            session.commit()
        
        # Create segment with invalid status
        seg = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id=str(download_id),
            segment_index=0,
            start_byte=0,
            end_byte=4999,
            downloaded_bytes=5000,
            status="INVALID_STATUS",  # Invalid!
            temp_file_path=None,
        )
        
        with self.session_factory() as session:
            session.merge(seg)
            with pytest.raises(IntegrityError):
                session.commit()

    def test_cascade_delete(self):
        """Test segments deleted with download."""
        download_id = create_download_id()
        
        download = DownloadModel(
            id=str(download_id),
            url="http://example.com/file.zip",
            destination_directory=str(self.temp_dir),
            filename="file.zip",
            status=DownloadStatus.DOWNLOADING.value,
            strategy=DownloadStrategy.SEGMENTED.value,
            total_size=10000,
            downloaded_bytes=0,
            created_at=1000000,
        )
        
        with self.session_factory() as session:
            session.merge(download)
            session.commit()
        
        # Create segments
        seg1 = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id=str(download_id),
            segment_index=0,
            start_byte=0,
            end_byte=4999,
            downloaded_bytes=5000,
            status=SegmentStatus.COMPLETED.value,
            temp_file_path=None,
        )
        seg2 = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id=str(download_id),
            segment_index=1,
            start_byte=5000,
            end_byte=9999,
            downloaded_bytes=5000,
            status=SegmentStatus.COMPLETED.value,
            temp_file_path=None,
        )
        
        with self.session_factory() as session:
            session.merge(seg1)
            session.merge(seg2)
            session.commit()
        
        # Verify segments exist
        with self.session_factory() as session:
            from sqlalchemy import select
            stmt = select(DownloadSegmentModel).where(DownloadSegmentModel.download_id == str(download_id))
            segments = session.scalars(stmt).all()
            assert len(segments) == 2
        
        # Delete download
        with self.session_factory() as session:
            from sqlalchemy import delete
            stmt = delete(DownloadModel).where(DownloadModel.id == str(download_id))
            session.execute(stmt)
            session.commit()
        
        # Verify segments are deleted (cascade)
        with self.session_factory() as session:
            from sqlalchemy import select
            stmt = select(DownloadSegmentModel).where(DownloadSegmentModel.download_id == str(download_id))
            segments = session.scalars(stmt).all()
            assert len(segments) == 0

    def test_foreign_key_enforcement(self):
        """Test orphaned segments prevented."""
        # Try to create segment with non-existent download_id
        seg = DownloadSegmentModel(
            id=str(create_segment_id()),
            download_id="00000000-0000-0000-0000-000000000000",  # Non-existent
            segment_index=0,
            start_byte=0,
            end_byte=4999,
            downloaded_bytes=5000,
            status=SegmentStatus.COMPLETED.value,
            temp_file_path=None,
        )
        
        with self.session_factory() as session:
            session.merge(seg)
            with pytest.raises(IntegrityError):
                session.commit()

    def test_valid_statuses_accepted(self):
        """Test all valid statuses are accepted."""
        # Test all valid download statuses
        for status in DownloadStatus:
            download_id = create_download_id()
            download = DownloadModel(
                id=str(download_id),
                url="http://example.com/file.zip",
                destination_directory=str(self.temp_dir),
                filename="file.zip",
                status=status.value,
                strategy=DownloadStrategy.SEGMENTED.value,
                total_size=10000,
                downloaded_bytes=0,
                created_at=1000000,
            )
            
            with self.session_factory() as session:
                session.merge(download)
                session.commit()  # Should not raise
            
            # Clean up for next iteration
            with self.session_factory() as session:
                from sqlalchemy import delete
                stmt = delete(DownloadModel).where(DownloadModel.id == str(download_id))
                session.execute(stmt)
                session.commit()
        
        # Test all valid segment statuses
        download_id = create_download_id()
        download = DownloadModel(
            id=str(download_id),
            url="http://example.com/file.zip",
            destination_directory=str(self.temp_dir),
            filename="file.zip",
            status=DownloadStatus.DOWNLOADING.value,
            strategy=DownloadStrategy.SEGMENTED.value,
            total_size=10000,
            downloaded_bytes=0,
            created_at=1000000,
        )
        
        with self.session_factory() as session:
            session.merge(download)
            session.commit()
        
        for status in SegmentStatus:
            seg = DownloadSegmentModel(
                id=str(create_segment_id()),
                download_id=str(download_id),
                segment_index=0,
                start_byte=0,
                end_byte=4999,
                downloaded_bytes=5000,
                status=status.value,
                temp_file_path=None,
            )
            
            with self.session_factory() as session:
                session.merge(seg)
                session.commit()  # Should not raise
            
            # Clean up
            with self.session_factory() as session:
                from sqlalchemy import delete
                stmt = delete(DownloadSegmentModel).where(DownloadSegmentModel.id == str(seg.id))
                session.execute(stmt)
                session.commit()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])