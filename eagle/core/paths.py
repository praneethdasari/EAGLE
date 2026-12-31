"""Filesystem path resolution, frozen packaging detection, and user data isolation."""

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True if running inside a PyInstaller frozen bundle."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def get_app_root() -> Path:
    """Return the base application directory.

    In development mode: returns repository root containing 'eagle'.
    In frozen PyInstaller mode: returns the temporary bundle extraction directory (_MEIPASS).
    """
    if is_frozen():
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    # In source mode: eagle/core/paths.py -> parent(core) -> parent(eagle) -> parent(repo root)
    return Path(__file__).resolve().parent.parent.parent


def get_executable_dir() -> Path:
    """Return directory containing the active executable or Python interpreter."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_project_root() -> Path:
    """Return the persistent EAGLE installation/project root directory.

    - In source mode: repository root containing 'eagle'.
    - In frozen mode inside '<root>/dist/EAGLE/': returns '<root>' so user data
      survives executable upgrades/replacements.
    - In standalone frozen mode elsewhere: returns the executable directory.
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if exe_dir.parent.name.lower() == "dist":
            return exe_dir.parent.parent
        return exe_dir
    return Path(__file__).resolve().parent.parent.parent


def get_user_data_dir() -> Path:
    """Return persistent user data directory kept alongside EAGLE (on E: drive).

    Precedence:
    1. EAGLE_DATA_DIR environment variable (if defined and non-empty).
    2. '<project_root>/data/user_data' (keeps config, memory DB, logs, and lockfile on E:).
    """
    env_dir = os.environ.get("EAGLE_DATA_DIR")
    if env_dir and env_dir.strip():
        path = Path(env_dir.strip()).expanduser().resolve()
    else:
        path = get_project_root() / "data" / "user_data"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def get_user_cache_dir() -> Path:
    """Return persistent user cache directory kept alongside EAGLE (on E: drive).

    Precedence:
    1. EAGLE_CACHE_DIR environment variable (if defined and non-empty).
    2. '<project_root>/data/cache'.
    """
    env_dir = os.environ.get("EAGLE_CACHE_DIR")
    if env_dir and env_dir.strip():
        path = Path(env_dir.strip()).expanduser().resolve()
    else:
        path = get_project_root() / "data" / "cache"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def get_default_config_path() -> Path:
    """Return path to primary configuration file.

    Precedence Hierarchy:
    1. Explicit CLI argument (--config) handled by callers / CLI parser.
    2. EAGLE_CONFIG_PATH environment variable (if defined and non-empty).
    3. Portable mode: './config.json' in current working directory (if it exists).
    4. Persistent user data directory: '<project_root>/data/user_data/config.json' (on E:).
    """
    env_cfg = os.environ.get("EAGLE_CONFIG_PATH")
    if env_cfg and env_cfg.strip():
        return Path(env_cfg.strip()).resolve()

    local_cfg = Path("config.json")
    if local_cfg.is_file():
        return local_cfg.resolve()

    return get_user_data_dir() / "config.json"


def get_logs_dir() -> Path:
    """Return directory for persistent application log files."""
    logs_dir = get_user_data_dir() / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return logs_dir


def get_models_dir() -> Path:
    r"""Return directory for local offline models (faster-whisper, openWakeWord).

    Preserves storage architecture on E: drive:
    - In source mode: E:\Desktop\anti gravity projects\EAGLE\models
    - In frozen PyInstaller mode: <executable_dir>\models
    """
    if is_frozen():
        models_dir = get_executable_dir() / "models"
    else:
        models_dir = get_app_root() / "models"
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return models_dir


def get_known_folder(folder_name: str, fallback_relative_to_home: str) -> Path:
    """Dynamically resolve Windows Known Folders via User Shell Folders registry or fallback."""
    if sys.platform == "win32":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                raw_val, _ = winreg.QueryValueEx(key, folder_name)
                expanded = os.path.expandvars(str(raw_val))
                target = Path(expanded).resolve()
                if target.exists():
                    return target
        except Exception:
            pass
    return (Path.home() / fallback_relative_to_home).resolve()


def get_desktop_dir() -> Path:
    """Return user's Desktop directory, dynamically resolving relocated drives (e.g. E:\\Desktop)."""
    return get_known_folder("Desktop", "Desktop")


def get_documents_dir() -> Path:
    """Return user's Documents directory, dynamically resolving relocated drives."""
    return get_known_folder("Personal", "Documents")


def get_downloads_dir() -> Path:
    """Return user's Downloads directory, dynamically resolving relocated drives."""
    return get_known_folder("{374DE290-123F-4565-9164-39C4925E467B}", "Downloads")

