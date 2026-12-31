"""Regression tests for Phase 4D hardening fixes.

Covers:
1. Asynchronous SettingsDialog._test_ai_connection() off the Qt UI thread.
2. VolumeControlTool.decrease() accurately reporting actual mute metadata.
3. UTF-8 BOM support in config.py reads (load_config) without corruption fallback.
"""

import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from eagle.core.config import AIConfig, EagleConfig, load_config, save_config
from eagle.tools.system import VolumeControlArgs, VolumeControlTool
from eagle.ui.settings_dialog import SettingsDialog


def _wait_for_condition(predicate: Any, qapp: Any, timeout: float = 3.0) -> bool:
    """Pump Qt events until predicate() returns True or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


class TestAsyncSettingsHealthCheck:
    """Verify SettingsDialog Test Connection executes off the Qt UI thread."""

    def test_health_check_is_non_blocking_and_updates_ui(self, qapp: Any, tmp_path: Path) -> None:
        started = threading.Event()
        release = threading.Event()
        mock_provider = MagicMock()

        def _slow_health() -> tuple[bool, str]:
            started.set()
            release.wait(timeout=3.0)
            return True, "Provider reachable"

        mock_provider.check_health.side_effect = _slow_health

        cfg = EagleConfig(ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b"))
        with (
            patch("eagle.ui.settings_dialog.get_credential", return_value=None),
            patch("eagle.services.ai_provider.get_ai_provider", return_value=mock_provider),
        ):
            dlg = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")
            try:
                t0 = time.monotonic()
                dlg._test_ai_connection()
                elapsed = time.monotonic() - t0

                # Must return immediately instead of blocking on check_health()
                assert elapsed < 0.25
                assert not dlg._test_conn_btn.isEnabled()
                assert dlg._conn_status_label.text() == "Testing connection..."
                assert started.wait(timeout=2.0)

                # Clicking again while in flight must not spawn a second thread
                first_thread = dlg._health_thread
                dlg._test_ai_connection()
                assert dlg._health_thread is first_thread

                # Unblock worker and verify UI updates on the main thread
                release.set()
                assert _wait_for_condition(lambda: dlg._test_conn_btn.isEnabled(), qapp)
                assert dlg._conn_status_label.text() == "✅ Provider reachable"
                assert first_thread is not None
                first_thread.join(timeout=1.0)
                assert not first_thread.is_alive()
            finally:
                release.set()
                dlg.reject()
                dlg.deleteLater()
                qapp.processEvents()

    def test_health_check_handles_unhealthy_and_exception(self, qapp: Any, tmp_path: Path) -> None:
        cfg = EagleConfig(ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b"))
        mock_provider = MagicMock()
        mock_provider.check_health.return_value = (False, "Invalid API key")

        with (
            patch("eagle.ui.settings_dialog.get_credential", return_value=None),
            patch("eagle.services.ai_provider.get_ai_provider", return_value=mock_provider),
        ):
            dlg = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")
            try:
                dlg._test_ai_connection()
                assert _wait_for_condition(lambda: dlg._test_conn_btn.isEnabled(), qapp)
                assert dlg._conn_status_label.text() == "❌ Invalid API key"

                mock_provider.check_health.side_effect = RuntimeError("Network down")
                dlg._test_ai_connection()
                assert _wait_for_condition(lambda: dlg._test_conn_btn.isEnabled(), qapp)
                assert dlg._conn_status_label.text() == "❌ Error: Network down"
            finally:
                dlg.reject()
                dlg.deleteLater()
                qapp.processEvents()

    def test_close_while_health_check_in_flight_is_safe(self, qapp: Any, tmp_path: Path) -> None:
        started = threading.Event()
        release = threading.Event()
        mock_provider = MagicMock()

        def _slow_health() -> tuple[bool, str]:
            started.set()
            release.wait(timeout=3.0)
            return True, "Late response"

        mock_provider.check_health.side_effect = _slow_health

        cfg = EagleConfig(ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b"))
        with (
            patch("eagle.ui.settings_dialog.get_credential", return_value=None),
            patch("eagle.services.ai_provider.get_ai_provider", return_value=mock_provider),
        ):
            dlg = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")
            dlg._test_ai_connection()
            assert started.wait(timeout=2.0)

            thread = dlg._health_thread
            dlg.reject()
            assert dlg._is_closing is True

            release.set()
            if thread is not None:
                thread.join(timeout=2.0)
                assert not thread.is_alive()

            qapp.processEvents()
            assert dlg._conn_status_label.text() == "Testing connection..."
            dlg.deleteLater()
            qapp.processEvents()


class TestVolumeDecreaseMuteMetadata:
    """Verify VolumeControlTool.decrease() reports real mute state without unmuting."""

    def _run_decrease_with_mute_state(self, initial_muted: int) -> tuple[Any, MagicMock]:
        endpoint = MagicMock()
        endpoint.GetMasterVolumeLevelScalar.return_value = 0.5
        endpoint.GetMute.return_value = initial_muted

        speakers = MagicMock()
        speakers.EndpointVolume = endpoint

        fake_pycaw_mod = types.ModuleType("pycaw.pycaw")
        fake_pycaw_mod.AudioUtilities = MagicMock(GetSpeakers=MagicMock(return_value=speakers))  # type: ignore[attr-defined]
        fake_pycaw_pkg = types.ModuleType("pycaw")
        fake_pycaw_pkg.pycaw = fake_pycaw_mod  # type: ignore[attr-defined]

        fake_pythoncom = types.ModuleType("pythoncom")
        fake_pythoncom.CoInitialize = MagicMock()  # type: ignore[attr-defined]
        fake_pythoncom.CoUninitialize = MagicMock()  # type: ignore[attr-defined]

        with patch.dict(
            sys.modules,
            {
                "pycaw": fake_pycaw_pkg,
                "pycaw.pycaw": fake_pycaw_mod,
                "pythoncom": fake_pythoncom,
            },
        ):
            tool = VolumeControlTool()
            result = tool.run(VolumeControlArgs(action="decrease", level=10))
        return result, endpoint

    def test_decrease_preserves_and_reports_muted_true(self) -> None:
        result, endpoint = self._run_decrease_with_mute_state(initial_muted=1)
        assert result.success is True
        assert result.metadata["volume"] == 40
        assert result.metadata["muted"] is True
        endpoint.GetMute.assert_called_once()
        endpoint.SetMute.assert_not_called()
        endpoint.SetMasterVolumeLevelScalar.assert_called_once_with(0.4, None)

    def test_decrease_reports_muted_false_when_unmuted(self) -> None:
        result, endpoint = self._run_decrease_with_mute_state(initial_muted=0)
        assert result.success is True
        assert result.metadata["volume"] == 40
        assert result.metadata["muted"] is False
        endpoint.GetMute.assert_called_once()
        endpoint.SetMute.assert_not_called()


class TestUtf8BomConfigSupport:
    """Verify load_config() accepts UTF-8 BOM files without triggering corruption recovery."""

    def test_load_config_accepts_utf8_bom_without_corrupted_file(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.json"
        payload = {
            "ai": {
                "provider": "groq",
                "model_name": "openai/gpt-oss-20b",
                "max_tokens": 2048,
                "offline_mode": False,
            },
            "security": {
                "allowed_directories": [str(tmp_path)],
            },
        }
        raw_bytes = b"\xef\xbb\xbf" + json.dumps(payload, indent=2).encode("utf-8")
        cfg_path.write_bytes(raw_bytes)

        loaded = load_config(config_path=cfg_path, raise_on_error=True)
        assert loaded.ai.provider == "groq"
        assert loaded.ai.model_name == "openai/gpt-oss-20b"
        assert loaded.ai.max_tokens == 2048
        assert loaded.ai.offline_mode is False
        assert str(tmp_path) in loaded.security.allowed_directories

        corrupted_files = list(tmp_path.glob("*.corrupted.*"))
        assert corrupted_files == []

    def test_save_config_writes_utf8_without_bom(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.json"
        cfg = EagleConfig(ai=AIConfig(provider="mock", model_name="mock-model"))
        save_config(cfg, config_path=cfg_path)

        raw = cfg_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert load_config(config_path=cfg_path, raise_on_error=True).ai.provider == "mock"
