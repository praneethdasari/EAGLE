"""Speech-to-Text (STT) service and engine abstractions for EAGLE."""

import io
import wave
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from eagle.core.config import AudioConfig
from eagle.core.exceptions import TranscriptionError
from eagle.core.logging import get_logger
from eagle.core.paths import get_models_dir

logger = get_logger("services.stt")


@dataclass
class TranscriptionResult:
    """Standardized result of a speech-to-text operation."""

    text: str
    language: str = "en"
    confidence: float = 1.0
    duration_seconds: float = 0.0

    @property
    def is_empty(self) -> bool:
        """Return True if transcription contains no words."""
        return not bool(self.text.strip())


class BaseSTTEngine(ABC):
    """Abstract interface for speech transcription engines."""

    @abstractmethod
    def transcribe(self, audio_bytes: bytes) -> TranscriptionResult:
        """Transcribe raw PCM/WAV audio bytes into text.

        Raises:
            TranscriptionError: If audio decoding or transcription fails.
        """
        raise NotImplementedError

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if the engine and its dependencies/models are ready."""
        raise NotImplementedError


class MockSTTEngine(BaseSTTEngine):
    """Deterministic mock STT engine for unit testing and offline environments."""

    def __init__(
        self, default_response: str = "Hello EAGLE", preset_text: str | None = None
    ) -> None:
        self.default_response = preset_text if preset_text is not None else default_response
        self._queued_responses: list[str] = []
        self._call_count = 0

    def queue_response(self, text: str) -> None:
        """Queue a specific text response for the next transcribe call."""
        self._queued_responses.append(text)

    def transcribe(self, audio_bytes: bytes) -> TranscriptionResult:
        self._call_count += 1
        if self._queued_responses:
            text = self._queued_responses.pop(0)
        else:
            text = self.default_response

        logger.debug("MockSTT transcribed %d bytes to '%s'", len(audio_bytes), text)
        return TranscriptionResult(
            text=text,
            language="en",
            confidence=0.99,
            duration_seconds=1.0,
        )

    def is_available(self) -> bool:
        return True

    @property
    def call_count(self) -> int:
        return self._call_count


def _is_silero_vad_error(exc: Exception) -> bool:
    """Detect if an exception is specifically caused by missing or unreadable Silero VAD assets."""
    exc_str = str(exc).lower()
    return (
        "silero_vad" in exc_str
        or "silero" in exc_str
        or ("onnxruntimeerror" in exc_str and "no_suchfile" in exc_str)
        or type(exc).__name__ == "NoSuchFile"
    )


class FasterWhisperSTT(BaseSTTEngine):
    """Local Speech-to-Text engine using faster-whisper (CTranslate2)."""

    def __init__(
        self,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
        download_root: Path | str | None = None,
        local_files_only: bool = False,
    ) -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.download_root = (
            Path(download_root) if download_root is not None else get_models_dir() / "whisper"
        )
        self.local_files_only = local_files_only
        self._model: Any = None

    def is_model_cached(self) -> bool:
        """Check whether the model weights exist locally in download_root."""
        if not self.download_root.exists():
            return False

        # Look for faster-whisper model directories or direct model files
        matches = list(self.download_root.glob(f"*{self.model_size}*"))
        if matches:
            return True

        # Check HuggingFace hub cache subdirectories if applicable
        hub_dir = self.download_root / f"models--Systran--faster-whisper-{self.model_size}"
        return hub_dir.exists()

    def list_cached_models(self) -> list[str]:
        """Scan download_root for cached Whisper models."""
        if not self.download_root.exists():
            return []
        found: set[str] = set()
        for p in self.download_root.iterdir():
            name = p.name.lower()
            for size in ("tiny", "base", "small", "medium", "large"):
                if size in name:
                    found.add(size)
        return sorted(found)

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return

        if self.local_files_only and not self.is_model_cached():
            raise TranscriptionError(
                f"Faster-whisper model '{self.model_size}' is not cached in '{self.download_root}'. "
                "In offline mode, speech models must be pre-downloaded.",
                details={"model_size": self.model_size, "download_root": str(self.download_root)},
            )

        try:
            # PyAV 14+ removed metadata_errors parameter from av.open.
            # faster-whisper 1.2.1 still passes metadata_errors="ignore".
            # Patch av.open if necessary to preserve compatibility.
            try:
                import av

                if not getattr(av, "_eagle_patched", False):
                    _orig_av_open = av.open

                    def _safe_av_open(*args: Any, **kwargs: Any) -> Any:
                        kwargs.pop("metadata_errors", None)
                        return _orig_av_open(*args, **kwargs)

                    av.open = _safe_av_open  # type: ignore[assignment]
                    av._eagle_patched = True  # type: ignore[attr-defined]
            except ImportError:
                pass

            from faster_whisper import WhisperModel

            logger.info(
                "Loading faster-whisper model '%s' from %s on %s...",
                self.model_size,
                self.download_root,
                self.device,
            )
            self._model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                download_root=str(self.download_root),
                local_files_only=self.local_files_only,
            )
        except ImportError as exc:
            raise TranscriptionError(
                "faster-whisper is not installed. Run 'pip install faster-whisper'."
            ) from exc
        except Exception as exc:
            raise TranscriptionError(
                f"Failed to load faster-whisper model '{self.model_size}': {exc}"
            ) from exc

    def transcribe(self, audio_bytes: bytes) -> TranscriptionResult:
        self._ensure_loaded()
        if not audio_bytes:
            return TranscriptionResult(text="", confidence=0.0)

        def _prepare_audio() -> Any:
            try:
                with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                    if (
                        wf.getnchannels() == 1
                        and wf.getsampwidth() == 2
                        and wf.getframerate() == 16000
                    ):
                        frames = wf.readframes(wf.getnframes())
                        return (
                            np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
                        )
                    else:
                        return io.BytesIO(audio_bytes)
            except Exception:
                return io.BytesIO(audio_bytes)

        try:
            try:
                audio_input = _prepare_audio()
                segments, info = self._model.transcribe(
                    audio_input,
                    beam_size=5,
                    language="en",
                    vad_filter=True,
                )
                text_chunks = [segment.text.strip() for segment in segments]
            except Exception as vad_exc:
                if _is_silero_vad_error(vad_exc):
                    logger.warning(
                        "Silero VAD asset unavailable (%s). Falling back to transcription with vad_filter=False.",
                        vad_exc,
                    )
                    audio_input_fallback = _prepare_audio()
                    segments, info = self._model.transcribe(
                        audio_input_fallback,
                        beam_size=5,
                        language="en",
                        vad_filter=False,
                    )
                    text_chunks = [segment.text.strip() for segment in segments]
                else:
                    raise

            full_text = " ".join(text_chunks).strip()
            confidence = float(info.avg_logprob) if hasattr(info, "avg_logprob") else 1.0

            return TranscriptionResult(
                text=full_text,
                language=info.language or "en",
                confidence=confidence,
                duration_seconds=float(info.duration) if hasattr(info, "duration") else 0.0,
            )
        except Exception as exc:
            logger.error("Transcription failed: %s", exc, exc_info=True)
            raise TranscriptionError(f"STT transcription failed: {exc}") from exc

    def is_available(self) -> bool:
        try:
            import faster_whisper  # noqa: F401

            return True
        except ImportError:
            return False


def create_stt_engine(
    config: AudioConfig,
    offline_mode: bool = False,
    download_root: Path | str | None = None,
) -> BaseSTTEngine:
    """Factory creating the appropriate STT engine based on configuration."""
    if config.stt_model_size.lower() == "mock":
        return MockSTTEngine()

    # If faster-whisper is available, use it; otherwise fallback gracefully to Mock with warning
    faster_whisper_engine = FasterWhisperSTT(
        model_size=config.stt_model_size,
        download_root=download_root or (get_models_dir() / "whisper"),
        local_files_only=offline_mode,
    )
    if faster_whisper_engine.is_available():
        return faster_whisper_engine

    logger.warning("Local faster-whisper not detected; defaulting to MockSTTEngine.")
    return MockSTTEngine(default_response="")
