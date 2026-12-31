# EAGLE — Windows Build & Packaging Guide

This guide details the complete build process, configuration, and reproducible workflow for packaging **EAGLE** (Enhanced Autonomous General-purpose Local Executive) v0.1.0 into a standalone, relocatable Windows 11 executable distribution.

---

## 1. Overview & Packaging Philosophy

EAGLE is designed as a modular desktop voice assistant targeting Windows 11. To deliver a seamless user experience without requiring end-users to install Python, configure CFFI compilers, or set up virtual environments, EAGLE utilizes **PyInstaller** configured in **onedir** directory collection mode.

### Key Packaging Decisions:
1. **Onedir Collection Mode (`COLLECT`)**:
   - Rather than packing all binaries into a single monolithic `.exe` that must decompress 150+ MB of DLLs into `%TEMP%` on every startup, EAGLE produces an application directory (`dist/EAGLE/`).
   - This achieves instantaneous launch speeds (<1 second) and prevents anti-virus scanning delays caused by runtime self-extraction.
2. **Windowed / Subsystem Mode (`console=False`)**:
   - Spawns as a native Windows GUI application without an ugly trailing black console window.
3. **Data and Configuration Isolation**:
   - Code assets and Qt resources are loaded via `eagle.core.paths.get_app_root()`, which gracefully detects whether the app is running in frozen PyInstaller mode (`sys._MEIPASS`) or raw source mode.
   - User configuration, persistent SQLite memory database, logs, and lockfile are stored alongside the project/installation root under `<project_root>/data/user_data/` (overrideable via `EAGLE_DATA_DIR`), keeping all persistent data on the project drive (`E:`).
   - Cache data is stored under `<project_root>/data/cache/` (overrideable via `EAGLE_CACHE_DIR`).
   - Application updates and reinstalls never overwrite user configuration or personal assistant history.
4. **Zero AI Model Bundling**:
   - AI models (e.g. Whisper base/small weights) are not baked into the installer package. This keeps the binary distribution compact (<80 MB) and allows models to download on demand or use system-installed engines (Windows SAPI5 for TTS, local Vosk/Whisper cache, or cloud AI providers).

---

## 2. Prerequisites & Build Environment

To build the executable from source, ensure the following prerequisites are installed on Windows 11 (or Windows 10 x64):

- **Python**: Version 3.13.1 (64-bit)
- **Virtual Environment**: `.venv` activated
- **Dependencies**: All core and dev dependencies installed:
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  pip install -r requirements.txt
  pip install -r requirements-dev.txt
  ```
- **PyInstaller**: Version `>=6.0.0` (installed via dev requirements)

---

## 3. PyInstaller Specification (`eagle.spec`)

The packaging rules are codified in [`eagle.spec`](../eagle.spec).

### Specification Structure:
- **Datas**:
  - `README.md` -> Application root.
  - `.env.example` -> Application root template.
- **Hidden Imports**:
  - `PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets` (Qt GUI toolkit)
  - `sounddevice`, `_cffi_backend`, `cffi` (Audio hardware capture)
  - `pyttsx3`, `pyttsx3.drivers.sapi5`, `win32com`, `comtypes` (Windows SAPI5 TTS)
  - `pydantic`, `pydantic_core` (Data validation and configuration schemas)
  - `psutil` (System telemetry and hardware monitoring)
  - `eagle.*` (All core submodules, tools, and services, including `eagle.core.secrets`, `eagle.services.memory`, and `eagle.tools.memory`)
  - `sqlite3` (Persistent memory and conversation history database)
  - `faster_whisper` data files bundled via `collect_data_files("faster_whisper")` (includes `silero_vad_v6.onnx`)
- **Excludes**:
  - `pytest`, `pytest_mock`, `_pytest`, `mypy`, `ruff`, `tkinter` (Development utilities stripped from release distribution).

---

## 4. Automated Staged Build Command

EAGLE includes a safe staged build orchestration script that **refuses to modify production `dist/`**, preserves any cached `models/` directory inside the staging target, and enforces quality gates prior to packaging:

```powershell
.\.venv\Scripts\python.exe scripts/build_windows.py
```

By default, builds are written to `build/staged_dist/EAGLE/EAGLE.exe` with work files in `build/staged_work/`. Custom isolated locations can be supplied via `--dist-dir` and `--work-dir`. Use `--dry-run` to verify paths without writing files.

### Script Execution Pipeline:
1. **Production Protection**: Rejects any `--dist-dir` that overlaps `dist/` (exit code `2`).
2. **Unit Test Verification**: Executes `python -m pytest tests/unit -p no:cacheprovider`.
3. **Code Quality Linting**: Runs `python -m ruff check --no-cache eagle tests`.
4. **Static Type Checking**: Runs `python -m mypy --no-incremental eagle tests`.
5. **Safe Staging Cleanup**: Removes old staging work files and stale staging entries while preserving `models/`.
6. **PyInstaller Compilation**: Invokes `python -m PyInstaller --clean --noconfirm --workpath=<work_dir> --distpath=<dist_dir> eagle.spec`.
7. **Integrity Checksums**: Verifies `EAGLE.exe` exists, calculates its SHA-256 hash, and writes `SHA256SUMS.txt` inside the staging directory only.

Promoting a verified staged build to production `dist\EAGLE\` is a separate, explicitly authorized operation performed only after creating a timestamped backup of the entire existing `dist\EAGLE\` directory.

---

## 5. Manual Build Command

If building manually without the orchestration script:

```powershell
# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Clean previous builds
Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue

# Compile using spec file
pyinstaller --clean --noconfirm eagle.spec

# Calculate SHA-256 hash
Get-FileHash -Algorithm SHA256 dist/EAGLE/EAGLE.exe | Out-File -Encoding utf8 dist/SHA256SUMS.txt
```

---

## 6. Output Artifacts

Upon successful build completion:

| Path | Description | Typical Size |
|---|---|---|
| `dist/EAGLE/` | Complete standalone application directory | ~150–220 MB |
| `dist/EAGLE/EAGLE.exe` | Main application launch executable | ~10–15 MB |
| `dist/EAGLE/_internal/` | Bundled Python runtime, CFFI, PySide6 DLLs, and libraries | ~140–200 MB |
| `dist/SHA256SUMS.txt` | Cryptographic SHA-256 hash file for release integrity | <1 KB |

---

## 7. Verification & Smoke Testing

To test the built binary on the local machine:

1. Launch directly:
   ```powershell
   .\dist\EAGLE\EAGLE.exe
   ```
2. Verify startup behavior:
   - PySide6 window appears with the Eagle-themed dark UI.
   - Microphone indicator displays `IDLE` or `LISTENING`.
   - Voice visualizer responds to audio input.
   - Settings dialog opens without errors.
   - User configuration is created in `<project_root>\data\user_data\config.json` (or `--config` / `EAGLE_DATA_DIR`).
   - Log entries are written to `<project_root>\data\user_data\logs\eagle.log`.

---

## 8. Troubleshooting Build Issues

- **Missing DLLs / CFFI Errors**:
  - Ensure Windows Universal C Runtime is installed.
  - Reinstall sounddevice with `pip install --force-reinstall sounddevice`.
- **PySide6 Plugin Not Found (`qt.qpa.plugin: Could not find the Qt platform plugin "windows"`)**:
  - The `eagle.spec` includes `PySide6.QtCore`, `PySide6.QtGui`, and `PySide6.QtWidgets`, which causes PyInstaller's built-in Qt hook to automatically bundle `platforms/qwindows.dll` into `_internal/PySide6/plugins/platforms/`.
- **Permission Errors on Clean**:
  - If `build/` or `dist/` cannot be deleted, ensure no previous instance of `EAGLE.exe` is still running in the background via Task Manager (`Stop-Process -Name EAGLE -Force`).
