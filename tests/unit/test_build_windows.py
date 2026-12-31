"""Unit tests for safe staged build behavior in scripts/build_windows.py (Phase 4A)."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _load_build_module() -> ModuleType:
    script_path = Path(__file__).resolve().parent.parent.parent / "scripts" / "build_windows.py"
    spec = importlib.util.spec_from_file_location("build_windows", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_staging_dir_is_outside_production_dist() -> None:
    bw = _load_build_module()
    default_dist = bw.default_staging_dist_dir()
    default_work = bw.default_work_dir()
    assert bw.is_production_dist_path(default_dist) is False
    assert default_dist.parent == bw.ROOT_DIR / "build"
    assert default_work.parent == bw.ROOT_DIR / "build"
    assert default_dist.drive.lower() == bw.ROOT_DIR.drive.lower()


def test_is_production_dist_path_blocks_prod_subpaths_and_parents(tmp_path: Path) -> None:
    bw = _load_build_module()
    fake_prod = tmp_path / "dist"
    fake_prod.mkdir()
    assert bw.is_production_dist_path(fake_prod, prod_dist=fake_prod) is True
    assert bw.is_production_dist_path(fake_prod / "EAGLE", prod_dist=fake_prod) is True
    assert bw.is_production_dist_path(tmp_path, prod_dist=fake_prod) is True
    assert bw.is_production_dist_path(tmp_path / "staged", prod_dist=fake_prod) is False


def test_main_refuses_production_dist_without_deleting_anything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bw = _load_build_module()
    prod_exe = bw.PROD_DIST_DIR / "EAGLE" / "EAGLE.exe"
    assert prod_exe.exists()

    rc = bw.main(["--dist-dir", str(bw.PROD_DIST_DIR)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "Refusing to build into protected production dist path" in err
    assert prod_exe.exists()


def test_main_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bw = _load_build_module()
    staged = tmp_path / "dry_dist"
    rc = bw.main(["--dist-dir", str(staged), "--work-dir", str(tmp_path / "dry_work"), "--dry-run"])
    assert rc == 0
    assert "[DRY-RUN]" in capsys.readouterr().out
    assert not staged.exists()


def test_clean_staging_preserves_models_directory(tmp_path: Path) -> None:
    bw = _load_build_module()
    app_dist = tmp_path / "EAGLE"
    whisper_dir = app_dist / "models" / "whisper" / "models--Systran--faster-whisper-base"
    whisper_dir.mkdir(parents=True)
    model_file = whisper_dir / "model.bin"
    model_file.write_bytes(b"cached-model-bytes")

    internal_dir = app_dist / "_internal"
    internal_dir.mkdir(parents=True)
    (internal_dir / "old.dll").write_bytes(b"old-dll")
    (app_dist / "EAGLE.exe").write_bytes(b"old-exe")

    removed = bw.clean_staging_preserving_models(app_dist)
    assert "EAGLE.exe" in removed
    assert "_internal" in removed
    assert "models" not in removed
    assert not (app_dist / "EAGLE.exe").exists()
    assert not internal_dir.exists()
    assert model_file.is_file()
    assert model_file.read_bytes() == b"cached-model-bytes"


def test_write_checksum_file_targets_staging_dir_only(tmp_path: Path) -> None:
    bw = _load_build_module()
    dist_dir = tmp_path / "staged"
    app_dir = dist_dir / "EAGLE"
    app_dir.mkdir(parents=True)
    exe_file = app_dir / "EAGLE.exe"
    payload = b"synthetic-exe-content"
    exe_file.write_bytes(payload)

    digest, checksum_path = bw.write_checksum_file(dist_dir, exe_file)
    expected = hashlib.sha256(payload).hexdigest()
    assert digest == expected
    assert checksum_path == dist_dir / "SHA256SUMS.txt"
    assert checksum_path.read_text(encoding="utf-8") == f"{expected}  EAGLE.exe\n"
