"""Safe staged build and packaging script for EAGLE on Windows.

Safety guarantees:
1. Stages into an isolated temporary directory outside production `dist/` by default.
2. Refuses to target or delete production `dist/` or `dist/EAGLE/`.
3. Preserves any existing `models/` directory (e.g. cached Whisper models) when
   cleaning a staging target.
4. Writes `SHA256SUMS.txt` only inside the staging directory.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
PROD_DIST_DIR = (ROOT_DIR / "dist").resolve()


def default_staging_dist_dir() -> Path:
    """Return the default isolated staging distribution directory on the project drive (outside dist/)."""
    return (ROOT_DIR / "build" / "staged_dist").resolve()


def default_work_dir() -> Path:
    """Return the default isolated PyInstaller build work directory on the project drive."""
    return (ROOT_DIR / "build" / "staged_work").resolve()


def is_production_dist_path(target_dist: Path, prod_dist: Path = PROD_DIST_DIR) -> bool:
    """Return True if target_dist equals or overlaps the protected production `dist/` tree."""
    resolved_target = target_dist.resolve()
    resolved_prod = prod_dist.resolve()
    if resolved_target == resolved_prod:
        return True
    try:
        resolved_target.relative_to(resolved_prod)
        return True
    except ValueError:
        pass
    try:
        resolved_prod.relative_to(resolved_target)
        return True
    except ValueError:
        return False


def compute_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest for a file."""
    sha = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(65536):
            sha.update(chunk)
    return sha.hexdigest()


def run_cmd(cmd: list[str], description: str) -> None:
    """Run a subprocess command and exit if it fails."""
    print(f"\n[BUILD] {description}...")
    print(f"  Command: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=ROOT_DIR)
    if result.returncode != 0:
        print(
            f"\n[ERROR] {description} failed with exit code {result.returncode}!", file=sys.stderr
        )
        sys.exit(result.returncode)


def _safe_rmtree(path: Path) -> None:
    """Safely remove a directory tree, clearing read-only attributes on Windows."""

    def _on_exc(func: Any, fpath: str, _exc_info: Any) -> None:
        try:
            os.chmod(fpath, stat.S_IWRITE)
            func(fpath)
        except Exception:
            pass

    if path.exists():
        shutil.rmtree(path, onexc=_on_exc)


def clean_staging_preserving_models(app_dist_dir: Path) -> list[str]:
    """Remove stale executable/runtime items inside a staging `EAGLE/` dir while keeping `models/`.

    Returns the list of removed entry names.
    """
    removed: list[str] = []
    if not app_dist_dir.exists():
        return removed

    for entry in app_dist_dir.iterdir():
        if entry.name.lower() == "models":
            continue
        if entry.is_dir():
            _safe_rmtree(entry)
        else:
            try:
                entry.unlink()
            except OSError:
                os.chmod(entry, stat.S_IWRITE)
                entry.unlink()
        removed.append(entry.name)
    return removed


def write_checksum_file(dist_dir: Path, exe_path: Path) -> tuple[str, Path]:
    """Write SHA256SUMS.txt inside the staging `dist_dir` (never production `dist/`)."""
    exe_hash = compute_sha256(exe_path)
    checksum_file = dist_dir / "SHA256SUMS.txt"
    checksum_file.write_text(f"{exe_hash}  {exe_path.name}\n", encoding="utf-8")
    return exe_hash, checksum_file


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a staged EAGLE Windows executable without modifying production dist/."
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Staging output directory (must NOT be production dist/).",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="PyInstaller temporary build work directory.",
    )
    parser.add_argument(
        "--skip-checks",
        action="store_true",
        help="Skip pytest, Ruff, and Mypy pre-build checks.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate paths and print the staged build plan without modifying any files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dist_dir = (args.dist_dir or default_staging_dist_dir()).resolve()
    work_dir = (args.work_dir or default_work_dir()).resolve()
    app_dist = dist_dir / "EAGLE"

    print("=" * 70)
    print("  EAGLE — Safe Staged Windows Packaging & Build Automation")
    print("=" * 70)

    # Hard safety guard: never allow targeting or wiping production dist/
    if is_production_dist_path(dist_dir):
        print(
            f"\n[ERROR] Refusing to build into protected production dist path: {dist_dir}\n"
            "  Production dist/ (and models/whisper/) must only be updated through a separate\n"
            "  backed-up promotion procedure. Specify an isolated --dist-dir instead.",
            file=sys.stderr,
        )
        return 2

    spec_file = ROOT_DIR / "eagle.spec"
    if not spec_file.exists():
        print(f"[ERROR] Spec file not found at {spec_file}", file=sys.stderr)
        return 1

    print(f"[INFO] Python executable: {sys.executable}")
    print(f"[INFO] Python version: {sys.version.split()[0]}")
    print(f"[INFO] Platform: {sys.platform}")
    print(f"[INFO] Protected production dist: {PROD_DIST_DIR}")
    print(f"[INFO] Staging dist directory:    {dist_dir}")
    print(f"[INFO] Work directory:            {work_dir}")

    if args.dry_run:
        print("\n[DRY-RUN] Verified staging path is isolated from production dist/.")
        print(f"[DRY-RUN] Existing models/ preserved under: {app_dist / 'models'}")
        print("[DRY-RUN] No files were deleted, written, or built.")
        return 0

    python_exe = sys.executable

    # 1. Pre-build quality checks
    if not args.skip_checks:
        run_cmd([python_exe, "-m", "pytest", "tests/unit", "-p", "no:cacheprovider"], "Running Automated Unit Tests")
        run_cmd(
            [python_exe, "-m", "ruff", "check", "--no-cache", "eagle", "tests"],
            "Checking Code Quality (Ruff)",
        )
        run_cmd(
            [python_exe, "-m", "mypy", "--no-incremental", "eagle", "tests"],
            "Checking Static Types (Mypy)",
        )

    # 2. Clean only stale build/staging artifacts, preserving any cached models/ directory
    if work_dir.exists():
        print(f"[INFO] Removing old staging work directory: {work_dir}")
        _safe_rmtree(work_dir)
    if app_dist.exists():
        removed = clean_staging_preserving_models(app_dist)
        print(f"[INFO] Cleaned staging entries (preserved models/): {removed}")
    dist_dir.mkdir(parents=True, exist_ok=True)

    # 3. Invoke PyInstaller strictly into isolated staging directories
    run_cmd(
        [
            python_exe,
            "-m",
            "PyInstaller",
            "--clean",
            "--noconfirm",
            f"--workpath={work_dir}",
            f"--distpath={dist_dir}",
            str(spec_file),
        ],
        "Building Standalone Staged Windows Executable via PyInstaller",
    )

    # 4. Verify Build Output
    exe_path = app_dist / "EAGLE.exe"
    if not exe_path.exists():
        print(f"[ERROR] Executable not found at expected path: {exe_path}", file=sys.stderr)
        return 1

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    exe_hash, checksum_file = write_checksum_file(dist_dir, exe_path)

    print("\n[SUCCESS] Staged executable generated successfully:")
    print(f"  Path: {exe_path}")
    print(f"  Size: {size_mb:.2f} MB")
    print(f"  SHA-256: {exe_hash}")
    print(f"  Checksums saved to: {checksum_file}")
    print(f"  Production dist/ untouched: {PROD_DIST_DIR}")
    print("\n" + "=" * 70)
    print("  Staged Build Complete (NOT promoted to production)")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
