"""Unit tests for eagle.services.stt."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from eagle.core.config import AudioConfig
from eagle.core.exceptions import TranscriptionError
from eagle.services.stt import (
    FasterWhisperSTT,
    MockSTTEngine,
    TranscriptionResult,
    _is_silero_vad_error,
    create_stt_engine,
)


def test_transcription_result_properties() -> None:
    """Verify TranscriptionResult attributes and is_empty logic."""
    res_empty = TranscriptionResult(text="   ")
    assert res_empty.is_empty is True

    res_valid = TranscriptionResult(text="Open calculator", language="en", confidence=0.98)
    assert res_valid.is_empty is False
    assert res_valid.text == "Open calculator"
    assert res_valid.confidence == 0.98


def test_mock_stt_engine_responses() -> None:
    """Verify MockSTTEngine default and queued response behavior."""
    engine = MockSTTEngine(default_response="Default response")
    assert engine.is_available() is True
    assert engine.call_count == 0

    # Default response
    r1 = engine.transcribe(b"dummy_pcm_audio")
    assert r1.text == "Default response"
    assert engine.call_count == 1

    # Queued responses
    engine.queue_response("First queued command")
    engine.queue_response("Second queued command")

    r2 = engine.transcribe(b"audio")
    assert r2.text == "First queued command"

    r3 = engine.transcribe(b"audio")
    assert r3.text == "Second queued command"

    # Falls back to default after queue is consumed
    r4 = engine.transcribe(b"audio")
    assert r4.text == "Default response"
    assert engine.call_count == 4


def test_create_stt_engine_factory() -> None:
    """Verify create_stt_engine factory initializes Mock or Whisper."""
    cfg_mock = AudioConfig(stt_model_size="mock")
    engine = create_stt_engine(cfg_mock)
    assert isinstance(engine, MockSTTEngine)


def test_faster_whisper_empty_audio_handling() -> None:
    """Verify FasterWhisperSTT handles empty audio bytes gracefully."""
    engine = FasterWhisperSTT(model_size="tiny")
    # Mock _model directly to avoid downloading whisper model in offline unit test
    engine._model = object()

    result = engine.transcribe(b"")
    assert result.is_empty is True
    assert result.confidence == 0.0


def test_faster_whisper_import_failure(mocker: MockerFixture) -> None:
    """Verify TranscriptionError is raised when faster_whisper is not installed."""
    mocker.patch("builtins.__import__", side_effect=ImportError("No module named 'faster_whisper'"))
    engine = FasterWhisperSTT(model_size="tiny")
    with pytest.raises(TranscriptionError) as exc_info:
        engine._ensure_loaded()
    assert "faster-whisper is not installed" in str(exc_info.value)


def test_is_silero_vad_error_detection() -> None:
    """Verify _is_silero_vad_error identifies Silero VAD asset failures accurately."""
    err1 = RuntimeError("[ONNXRuntimeError] : 3 : NO_SUCHFILE : Load model from silero_vad_v6.onnx failed")
    assert _is_silero_vad_error(err1) is True

    err2 = FileNotFoundError("silero_vad model file not found")
    assert _is_silero_vad_error(err2) is True

    err3 = ValueError("Unrelated error in audio processing")
    assert _is_silero_vad_error(err3) is False


def test_faster_whisper_vad_fallback_on_silero_error() -> None:
    """Verify FasterWhisperSTT falls back to vad_filter=False on Silero VAD asset failure."""
    engine = FasterWhisperSTT(model_size="tiny")
    mock_model = MagicMock()

    class FakeSegment:
        text = "Hello world from fallback"

    class FakeInfo:
        language = "en"
        avg_logprob = -0.1
        duration = 2.0

    call_count = 0

    def mock_transcribe(*args: Any, **kwargs: Any) -> tuple[list[FakeSegment], FakeInfo]:
        nonlocal call_count
        call_count += 1
        if kwargs.get("vad_filter") is True:
            raise RuntimeError(
                "[ONNXRuntimeError] : 3 : NO_SUCHFILE : Load model from silero_vad_v6.onnx failed"
            )
        return [FakeSegment()], FakeInfo()

    mock_model.transcribe.side_effect = mock_transcribe
    engine._model = mock_model

    result = engine.transcribe(b"dummy_pcm_wav_audio")
    assert result.text == "Hello world from fallback"
    assert result.confidence == -0.1
    assert call_count == 2  # 1st call failed with vad_filter=True, 2nd succeeded with vad_filter=False


def test_faster_whisper_does_not_fallback_on_unrelated_error() -> None:
    """Verify FasterWhisperSTT does not fallback on unrelated errors."""
    engine = FasterWhisperSTT(model_size="tiny")
    mock_model = MagicMock()
    mock_model.transcribe.side_effect = ValueError("Invalid buffer shape")
    engine._model = mock_model

    with pytest.raises(TranscriptionError) as exc_info:
        engine.transcribe(b"dummy_pcm_wav_audio")
    assert "Invalid buffer shape" in str(exc_info.value)
    assert mock_model.transcribe.call_count == 1
