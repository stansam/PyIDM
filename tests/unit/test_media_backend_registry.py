"""Unit tests for the HLS/DASH/Mux/YouTube orphan-recovery breadcrumb registry."""

from __future__ import annotations

from pathlib import Path

from app.domain.downloads.value_objects.ids import create_download_id
from app.engine.recovery import media_backend_registry


def test_load_all_on_missing_registry_returns_empty_dict(tmp_path: Path) -> None:
    assert media_backend_registry.load_all(tmp_path) == {}


def test_register_then_load_all_round_trips(tmp_path: Path) -> None:
    download_id = create_download_id()
    destination = tmp_path / "Downloads"

    media_backend_registry.register(tmp_path, download_id, destination)

    entries = media_backend_registry.load_all(tmp_path)
    assert entries == {str(download_id): destination}


def test_register_overwrites_existing_entry_for_same_download_id(tmp_path: Path) -> None:
    download_id = create_download_id()
    media_backend_registry.register(tmp_path, download_id, tmp_path / "first")
    media_backend_registry.register(tmp_path, download_id, tmp_path / "second")

    entries = media_backend_registry.load_all(tmp_path)
    assert entries == {str(download_id): tmp_path / "second"}


def test_register_preserves_other_entries(tmp_path: Path) -> None:
    id_a = create_download_id()
    id_b = create_download_id()
    media_backend_registry.register(tmp_path, id_a, tmp_path / "a")
    media_backend_registry.register(tmp_path, id_b, tmp_path / "b")

    entries = media_backend_registry.load_all(tmp_path)
    assert entries == {str(id_a): tmp_path / "a", str(id_b): tmp_path / "b"}


def test_unregister_removes_entry(tmp_path: Path) -> None:
    download_id = create_download_id()
    media_backend_registry.register(tmp_path, download_id, tmp_path / "dest")

    media_backend_registry.unregister(tmp_path, download_id)

    assert media_backend_registry.load_all(tmp_path) == {}


def test_unregister_on_missing_registry_is_a_no_op(tmp_path: Path) -> None:
    media_backend_registry.unregister(tmp_path, create_download_id())
    assert media_backend_registry.load_all(tmp_path) == {}


def test_unregister_unknown_id_leaves_other_entries_untouched(tmp_path: Path) -> None:
    known_id = create_download_id()
    media_backend_registry.register(tmp_path, known_id, tmp_path / "dest")

    media_backend_registry.unregister(tmp_path, create_download_id())

    assert media_backend_registry.load_all(tmp_path) == {str(known_id): tmp_path / "dest"}
