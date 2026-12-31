"""Unit tests verifying EAGLE stores persistent data, cache, and logs alongside its project root."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from eagle.core import paths
from eagle.core.config import MemoryConfig
from eagle.services.memory import resolve_memory_db_path


def test_source_mode_user_data_and_cache_live_under_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EAGLE_DATA_DIR", raising=False)
    monkeypatch.delenv("EAGLE_CACHE_DIR", raising=False)
    monkeypatch.delenv("EAGLE_CONFIG_PATH", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)

    root = paths.get_project_root()
    assert paths.get_user_data_dir() == root / "data" / "user_data"
    assert paths.get_user_cache_dir() == root / "data" / "cache"
    assert paths.get_logs_dir() == root / "data" / "user_data" / "logs"
    assert resolve_memory_db_path(MemoryConfig()) == root / "data" / "user_data" / "eagle_memory.db"


def test_frozen_dist_build_uses_parent_project_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = tmp_path / "EAGLE_ROOT"
    fake_exe = fake_root / "dist" / "EAGLE" / "EAGLE.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"")

    monkeypatch.delenv("EAGLE_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert paths.get_project_root() == fake_root.resolve()
    assert paths.get_user_data_dir() == (fake_root / "data" / "user_data").resolve()


def test_frozen_staged_build_stays_isolated_from_production_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_staged = tmp_path / "build" / "staged_dist" / "EAGLE" / "EAGLE.exe"
    fake_staged.parent.mkdir(parents=True)
    fake_staged.write_bytes(b"")

    monkeypatch.delenv("EAGLE_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_staged))

    assert paths.get_project_root() == fake_staged.parent.resolve()
    assert paths.get_user_data_dir() == (fake_staged.parent / "data" / "user_data").resolve()


def test_env_overrides_data_and_cache_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_data = tmp_path / "custom_data"
    custom_cache = tmp_path / "custom_cache"
    monkeypatch.setenv("EAGLE_DATA_DIR", str(custom_data))
    monkeypatch.setenv("EAGLE_CACHE_DIR", str(custom_cache))

    assert paths.get_user_data_dir() == custom_data.resolve()
    assert paths.get_user_cache_dir() == custom_cache.resolve()
