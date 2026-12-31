"""Continuous listening state machine, audio lifecycle coordinator, and wake-word manager."""

import queue
import threading
import time
from enum import StrEnum
from typing import Any

from eagle.core.config import EagleConfig
from eagle.core.events import (
    AudioCaptureStartedEvent,
    AudioCaptureStoppedEvent,
    EventBus,
    ListeningStateChangedEvent,
    SpeechOutputFinishedEvent,
    SpeechOutputRequestedEvent,
    SpeechTranscribedEvent,
    StateChangedEvent,
    WakeWordDetectedEvent,
)
from eagle.core.exceptions import InvalidStateTransitionError
from eagle.core.logging import get_logger
from eagle.services.audio_capture import (
    AudioCaptureManager,
    calculate_rms_amplitude,
    pcm_to_wav_bytes,
)
from eagle.services.command_router import CommandRouter
from eagle.services.stt import BaseSTTEngine
from eagle.services.tts import BaseTTSEngine
from eagle.services.wake_word import BaseWakeWordEngine, get_wake_word_engine

logger = get_logger("services.listener")


class AssistantState(StrEnum):
    """Explicit states of the EAGLE continuous listening assistant."""

    IDLE = "IDLE"
    SLEEPING = "SLEEPING"
    LISTENING_FOR_WAKE_WORD = "LISTENING_FOR_WAKE_WORD"
    ACTIVE = "ACTIVE"
    CAPTURING_COMMAND = "CAPTURING_COMMAND"
    PROCESSING_COMMAND = "PROCESSING_COMMAND"
    SPEAKING = "SPEAKING"
    AWAITING_FOLLOWUP = "AWAITING_FOLLOWUP"
    PRIVACY_MUTED = "PRIVACY_MUTED"
    STOPPING = "STOPPING"
    ERROR = "ERROR"


VALID_TRANSITIONS: dict[AssistantState, set[AssistantState]] = {
    AssistantState.IDLE: {
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.ACTIVE,
        AssistantState.CAPTURING_COMMAND,
        AssistantState.PRIVACY_MUTED,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.SLEEPING: {
        AssistantState.ACTIVE,
        AssistantState.CAPTURING_COMMAND,
        AssistantState.SPEAKING,
        AssistantState.PRIVACY_MUTED,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.LISTENING_FOR_WAKE_WORD: {
        AssistantState.ACTIVE,
        AssistantState.CAPTURING_COMMAND,
        AssistantState.SPEAKING,
        AssistantState.PRIVACY_MUTED,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.ACTIVE: {
        AssistantState.CAPTURING_COMMAND,
        AssistantState.PROCESSING_COMMAND,
        AssistantState.SPEAKING,
        AssistantState.AWAITING_FOLLOWUP,
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.CAPTURING_COMMAND: {
        AssistantState.PROCESSING_COMMAND,
        AssistantState.AWAITING_FOLLOWUP,
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.PROCESSING_COMMAND: {
        AssistantState.SPEAKING,
        AssistantState.AWAITING_FOLLOWUP,
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.SPEAKING: {
        AssistantState.AWAITING_FOLLOWUP,
        AssistantState.ACTIVE,
        AssistantState.CAPTURING_COMMAND,  # User interruption / barge-in
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.AWAITING_FOLLOWUP: {
        AssistantState.ACTIVE,
        AssistantState.CAPTURING_COMMAND,
        AssistantState.PROCESSING_COMMAND,
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.PRIVACY_MUTED,
        AssistantState.IDLE,
        AssistantState.STOPPING,
        AssistantState.ERROR,
    },
    AssistantState.PRIVACY_MUTED: {
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.IDLE,
        AssistantState.STOPPING,
    },
    AssistantState.STOPPING: {
        AssistantState.IDLE,
    },
    AssistantState.ERROR: {
        AssistantState.IDLE,
        AssistantState.SLEEPING,
        AssistantState.LISTENING_FOR_WAKE_WORD,
        AssistantState.SPEAKING,
        AssistantState.STOPPING,
    },
}


def _is_startup_greeting_text(text: str, user_title: str = "boss") -> bool:
    """Return True only for exact time-based startup greetings (not ordinary AI replies)."""
    normalized = " ".join(text.lower().strip().split())
    title = (user_title or "boss").strip().lower()
    exact_greetings = {
        f"good morning, {title}!",
        f"good afternoon, {title}!",
        f"good evening, {title}!",
        f"good night, {title}!",
        f"good morning, {title}",
        f"good afternoon, {title}",
        f"good evening, {title}",
        f"good night, {title}",
    }
    return normalized in exact_greetings


class ContinuousListener:
    """Thread-safe continuous listening coordinator and state machine for EAGLE."""

    def __init__(
        self,
        config: EagleConfig | None = None,
        event_bus: EventBus | None = None,
        audio_capture: AudioCaptureManager | None = None,
        wake_word_engine: BaseWakeWordEngine | None = None,
        stt_engine: BaseSTTEngine | None = None,
        tts_engine: BaseTTSEngine | None = None,
        speech_worker: Any | None = None,
        command_router: CommandRouter | None = None,
        ai_orchestrator: Any | None = None,
    ) -> None:
        self.config = config or EagleConfig()
        self.event_bus = event_bus or EventBus()
        self.audio_capture = audio_capture or AudioCaptureManager(
            config=self.config.audio, event_bus=self.event_bus
        )
        self.stt_engine = stt_engine
        self.wake_word_engine = wake_word_engine or get_wake_word_engine(
            self.config, stt_engine=self.stt_engine
        )
        self.tts_engine = tts_engine
        self.speech_worker = speech_worker
        self.command_router = command_router
        self.ai_orchestrator = ai_orchestrator

        self._state = AssistantState.IDLE
        self._state_lock = threading.RLock()
        self._command_audio = bytearray()
        self._command_start_time: float = 0.0
        self._last_voice_time: float = 0.0
        self._frames_captured: int = 0
        self._is_active = False
        self._is_awaiting_activation_speech = False
        self._is_awaiting_followup_speech = False
        self._prev_state_before_speaking: AssistantState = AssistantState.IDLE
        self._followup_timer: threading.Timer | None = None
        self._is_privacy_mode = False

        # Asynchronous processing queue for audio commands
        self._process_queue: queue.Queue[bytes] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        # Wire event subscriptions
        self._wire_event_bus()

    @property
    def state(self) -> AssistantState:
        with self._state_lock:
            return self._state

    def is_active(self) -> bool:
        return self._is_active

    def transition_to(self, new_state: AssistantState, reason: str = "") -> None:
        """Enforce thread-safe state machine transitions and broadcast change events."""
        with self._state_lock:
            old_state = self._state
            if old_state == new_state:
                return

            allowed = VALID_TRANSITIONS.get(old_state, set())
            if new_state not in allowed:
                err_msg = (
                    f"Illegal state transition from {old_state.value} to {new_state.value}. "
                    f"Allowed: {[s.value for s in allowed]}"
                )
                logger.error(err_msg)
                raise InvalidStateTransitionError(err_msg)

            self._state = new_state
            logger.info(
                "Assistant state transition: %s -> %s (Reason: '%s')",
                old_state.value,
                new_state.value,
                reason or "normal",
            )

        # Broadcast events outside lock to prevent deadlocks
        self.event_bus.publish(
            StateChangedEvent(old_state=old_state.value, new_state=new_state.value)
        )
        self.event_bus.publish(
            ListeningStateChangedEvent(
                old_state=old_state.value,
                new_state=new_state.value,
                reason=reason,
            )
        )

    def start(self) -> None:
        """Start continuous listening coordinator and background worker."""
        with self._state_lock:
            if self._is_active:
                logger.debug("ContinuousListener is already active.")
                return

            self._is_active = True
            self._stop_event.clear()
            self._command_audio.clear()

            # Start background command processing worker
            self._worker_thread = threading.Thread(
                target=self._command_worker_loop,
                daemon=True,
                name="EAGLE-CommandWorker",
            )
            self._worker_thread.start()

            # Determine initial listening state
            if self.config.voice.wake_word_enabled and self.wake_word_engine.is_available():
                self.transition_to(
                    AssistantState.LISTENING_FOR_WAKE_WORD,
                    reason="continuous listening started with wake word",
                )
                self.audio_capture.start_recording(chunk_callback=self._on_audio_chunk)
                self.event_bus.publish(AudioCaptureStartedEvent(mode="wake_word"))
            else:
                self.transition_to(
                    AssistantState.IDLE,
                    reason="started without wake-word detection (manual/CLI mode)",
                )

    def stop(self) -> None:
        """Cleanly stop continuous listening, release microphone, and cancel pending tasks."""
        with self._state_lock:
            if not self._is_active:
                return
            self._is_active = False
            self.transition_to(AssistantState.STOPPING, reason="stop requested")

        self._stop_event.set()

        # Stop audio capture hardware stream
        try:
            self.audio_capture.stop_recording()
        except Exception as exc:
            logger.warning("Error stopping audio capture stream: %s", exc)

        # Interrupt active speech playback if speaking
        self.interrupt()

        # Cancel any active follow-up timer
        self._cancel_followup_timer()

        # Reset wake word engine buffers
        if self.wake_word_engine:
            self.wake_word_engine.reset()

        # Emit stopped event
        self.event_bus.publish(AudioCaptureStoppedEvent(frames_captured=self._frames_captured))

        with self._state_lock:
            self._command_audio.clear()
            self._is_awaiting_activation_speech = False
            self.transition_to(AssistantState.IDLE, reason="shutdown complete")

    def _cancel_followup_timer(self) -> None:
        """Cancel any active 5-second follow-up response window timer."""
        if self._followup_timer:
            try:
                self._followup_timer.cancel()
            except Exception:
                pass
            self._followup_timer = None

    def _handle_wake_word_detected(self) -> None:
        """Handle wake-word detection: transition to ACTIVE, speak greeting, prepare command capture."""
        logger.info("Wake word detected! Transitioning to ACTIVE.")
        self.event_bus.publish(
            WakeWordDetectedEvent(wake_phrase=self.wake_word_engine.wake_phrase)
        )
        self._cancel_followup_timer()

        with self._state_lock:
            self._command_audio.clear()
            self.transition_to(AssistantState.ACTIVE, reason="wake word detected")

        # Section 5.4 exact activation prompt: "Yes boss! How can I help you?"
        user_title = getattr(self.config.voice, "user_title", "boss")
        activation_text = f"Yes {user_title}! How can I help you?"

        self._is_awaiting_activation_speech = True
        self.event_bus.publish(SpeechOutputRequestedEvent(text=activation_text))

    def _start_followup_window(self) -> None:
        """Prompt user if further assistance is needed and begin 5-second response window."""
        with self._state_lock:
            if not self._is_active:
                return
            self._cancel_followup_timer()
            self.transition_to(
                AssistantState.AWAITING_FOLLOWUP,
                reason="awaiting follow-up user response (5s window)",
            )

        timeout = getattr(self.config.voice, "followup_timeout_seconds", 5.0) or 5.0
        self._followup_timer = threading.Timer(timeout, self._on_followup_timeout)
        self._followup_timer.daemon = True
        self._followup_timer.start()
        logger.debug("Started follow-up response window (%.1fs timeout)", timeout)

        user_title = getattr(self.config.voice, "user_title", "boss").capitalize()
        followup_prompt = f"{user_title}! Is there anything I can help you with?"

        self.event_bus.publish(SpeechOutputRequestedEvent(text=followup_prompt))

    def _on_followup_timeout(self) -> None:
        """Called when the 5-second response window expires without user input."""
        with self._state_lock:
            if self._state != AssistantState.AWAITING_FOLLOWUP:
                return
            logger.info("Follow-up response window expired (5s). Returning to SLEEPING mode.")
            self._command_audio.clear()
            self._resume_appropriate_state()

    def set_privacy_mode(self, enabled: bool) -> None:
        """Toggle strict microphone privacy mode (disables even wake-word listening)."""
        with self._state_lock:
            if self._is_privacy_mode == enabled:
                return
            self._is_privacy_mode = enabled
            self._cancel_followup_timer()

        if enabled:
            logger.info("Enabling strict microphone privacy mode.")
            try:
                self.audio_capture.stop_recording()
            except Exception as exc:
                logger.debug("Error stopping audio capture for privacy: %s", exc)
            with self._state_lock:
                self.transition_to(AssistantState.PRIVACY_MUTED, reason="privacy mode enabled")
        else:
            logger.info("Disabling microphone privacy mode, returning to SLEEPING mode.")
            try:
                self.audio_capture.start_recording(chunk_callback=self._on_audio_chunk)
            except Exception as exc:
                logger.warning("Error restarting audio capture after privacy: %s", exc)
            with self._state_lock:
                self._resume_appropriate_state()

    def is_privacy_mode(self) -> bool:
        """Return True if strict microphone privacy mode is active."""
        return self._is_privacy_mode

    def interrupt(self) -> None:
        """Safely interrupt active speech playback."""
        if self.speech_worker:
            try:
                self.speech_worker.interrupt()
            except Exception as exc:
                logger.debug("Error interrupting speech worker: %s", exc)
        elif self.tts_engine:
            try:
                self.tts_engine.stop()
            except Exception as exc:
                logger.debug("Error interrupting TTS engine: %s", exc)

    def start_manual_recording(self) -> None:
        """Trigger manual command recording (push-to-talk / CLI shortcut)."""
        with self._state_lock:
            if self._state == AssistantState.SPEAKING:
                self.interrupt()

            if self._state in (AssistantState.IDLE, AssistantState.LISTENING_FOR_WAKE_WORD):
                self._command_audio.clear()
                self._command_start_time = time.time()
                self._last_voice_time = time.time()
                self.transition_to(
                    AssistantState.CAPTURING_COMMAND, reason="manual capture initiated"
                )
                self.audio_capture.start_recording(chunk_callback=self._on_audio_chunk)
                self.event_bus.publish(AudioCaptureStartedEvent(mode="command"))

    def stop_manual_recording(self) -> None:
        """Finish manual command recording and dispatch for transcription & execution."""
        with self._state_lock:
            if self._state != AssistantState.CAPTURING_COMMAND:
                return
            pcm_bytes = bytes(self._command_audio)
            self._command_audio.clear()
            self.transition_to(AssistantState.PROCESSING_COMMAND, reason="manual capture finished")

        if pcm_bytes:
            self._process_queue.put(pcm_bytes)
        else:
            self._resume_appropriate_state()

    def _on_audio_chunk(self, pcm_chunk: bytes) -> None:
        """Handle real-time incoming 16-bit PCM chunk from microphone."""
        if not self._is_active:
            return

        with self._state_lock:
            current_state = self._state

        # 1. State: SLEEPING or LISTENING_FOR_WAKE_WORD (privacy: discard non-wake audio)
        if current_state in (AssistantState.SLEEPING, AssistantState.LISTENING_FOR_WAKE_WORD):
            detected = self.wake_word_engine.process_audio(pcm_chunk)
            if detected:
                self._handle_wake_word_detected()
            return

        # 2. State: AWAITING_FOLLOWUP (5-second response window)
        if current_state == AssistantState.AWAITING_FOLLOWUP:
            now = time.time()
            amp = calculate_rms_amplitude(pcm_chunk)
            vad_threshold = self.config.audio.vad_threshold

            detected = self.wake_word_engine.process_audio(pcm_chunk)
            if detected or (amp >= (vad_threshold * 0.05)):
                logger.info(
                    "User response detected during follow-up window. Continuing conversation."
                )
                self._cancel_followup_timer()
                with self._state_lock:
                    self._command_audio.clear()
                    self._command_audio.extend(pcm_chunk)
                    self._command_start_time = now
                    self._last_voice_time = now
                    self.transition_to(
                        AssistantState.CAPTURING_COMMAND,
                        reason="follow-up response received from user",
                    )
                self.event_bus.publish(AudioCaptureStartedEvent(mode="command"))
            return

        # 3. State: PRIVACY_MUTED (discards all audio)
        if current_state == AssistantState.PRIVACY_MUTED:
            return

        # 2. State: CAPTURING_COMMAND
        if current_state == AssistantState.CAPTURING_COMMAND:
            now = time.time()
            amp = calculate_rms_amplitude(pcm_chunk)

            # Update voice activity timestamp if speech detected
            vad_threshold = self.config.audio.vad_threshold
            if amp >= (vad_threshold * 0.05):
                self._last_voice_time = now

            with self._state_lock:
                self._command_audio.extend(pcm_chunk)
                self._frames_captured += 1
                command_len = len(self._command_audio)
                duration = command_len / (self.config.audio.sample_rate * 2)

                # Silence detection: trailing silence exceeded and min command duration recorded
                silence_timeout = self.config.voice.silence_timeout_seconds
                silence_elapsed = now - self._last_voice_time

                should_finish = False
                if duration >= 0.5 and silence_elapsed >= silence_timeout:
                    logger.debug(
                        "Command capture finished: silence elapsed (%.2fs)", silence_elapsed
                    )
                    should_finish = True
                elif duration >= self.config.voice.command_timeout_seconds:
                    logger.debug("Command capture finished: max duration reached (%.2fs)", duration)
                    should_finish = True

                if should_finish:
                    pcm_to_process = bytes(self._command_audio)
                    self._command_audio.clear()
                    self.transition_to(
                        AssistantState.PROCESSING_COMMAND, reason="command capture complete"
                    )

            if should_finish:
                self._process_queue.put(pcm_to_process)
            return

        # 3. State: SPEAKING (Self-speech suppression)
        if current_state == AssistantState.SPEAKING:
            # During assistant speech playback, ignore microphone inputs to prevent self-triggering
            return

    def _command_worker_loop(self) -> None:
        """Background worker thread processing captured audio commands."""
        while not self._stop_event.is_set():
            try:
                pcm_bytes = self._process_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            self._process_audio_command(pcm_bytes)
            self._process_queue.task_done()

    def _process_audio_command(self, pcm_bytes: bytes) -> None:
        """Transcribe and route captured voice command."""
        if not pcm_bytes or not self.stt_engine:
            self._resume_appropriate_state()
            return

        wav_bytes = pcm_to_wav_bytes(
            pcm_bytes,
            sample_rate=self.config.audio.sample_rate,
            channels=self.config.audio.channels,
        )

        try:
            result = self.stt_engine.transcribe(wav_bytes)
            text = result.text.strip()
            if not text:
                logger.debug("Captured speech was empty or unrecognized.")
                self._resume_appropriate_state()
                return

            logger.info(
                "Transcribed voice command: '%s' (Confidence: %.2f)", text, result.confidence
            )
            self.event_bus.publish(
                SpeechTranscribedEvent(
                    text=text,
                    is_final=True,
                    confidence=result.confidence,
                )
            )

            # If CommandRouter is not subscribed to EventBus, route via unified pipeline
            if self.command_router and not self.command_router.event_bus:
                self.command_router.handle_message(text, origin="voice")

        except Exception as exc:
            logger.error("Error processing voice command: %s", exc, exc_info=True)
            self.transition_to(AssistantState.ERROR, reason=f"processing error: {exc}")
            user_title = getattr(self.config.voice, "user_title", "boss")
            self.event_bus.publish(
                SpeechOutputRequestedEvent(
                    text=f"Sorry {user_title}, I ran into a processing error."
                )
            )

        # Check if we should return to listening (if no speech was requested)
        with self._state_lock:
            if self._state in (AssistantState.PROCESSING_COMMAND, AssistantState.ERROR):
                self._resume_appropriate_state()

    def _resume_appropriate_state(self) -> None:
        """Return to SLEEPING, PRIVACY_MUTED, or IDLE according to configuration."""
        with self._state_lock:
            if not self._is_active:
                return

            if self._is_privacy_mode:
                self.transition_to(AssistantState.PRIVACY_MUTED, reason="privacy mode active")
                return

            if (
                self.config.voice.continuous_listening
                and self.config.voice.wake_word_enabled
                and self.wake_word_engine.is_available()
            ):
                self.transition_to(
                    AssistantState.SLEEPING,
                    reason="continuous listening resumed in SLEEPING mode",
                )
            else:
                self.transition_to(AssistantState.IDLE, reason="listening cycle complete")

    def _wire_event_bus(self) -> None:
        """Subscribe to speech and system events for lifecycle coordination."""

        def on_speech_requested(event: SpeechOutputRequestedEvent) -> None:
            # Typed text mode interactions must not activate the continuous listener speaking/listening loop
            if getattr(event, "origin", "voice") == "text":
                return

            with self._state_lock:
                if self._is_active and self._state != AssistantState.SPEAKING:
                    # Do not transition out of AWAITING_FOLLOWUP for the follow-up prompt itself
                    if "is there anything i can help you with" in event.text.lower():
                        return
                    self._prev_state_before_speaking = self._state
                    self.transition_to(AssistantState.SPEAKING, reason="assistant speaking")

        def on_speech_finished(event: SpeechOutputFinishedEvent) -> None:
            with self._state_lock:
                t_lower = event.text.lower().strip()

                # If the follow-up prompt finished speaking while awaiting follow-up,
                # restart the timer so the user gets the full window after playback ends
                if "is there anything i can help you with" in t_lower:
                    if self._state == AssistantState.AWAITING_FOLLOWUP:
                        self._cancel_followup_timer()
                        timeout = getattr(self.config.voice, "followup_timeout_seconds", 5.0) or 5.0
                        self._followup_timer = threading.Timer(timeout, self._on_followup_timeout)
                        self._followup_timer.daemon = True
                        self._followup_timer.start()
                    return

                # If listener is not actively in SPEAKING state, do not trigger follow-up window
                if self._state != AssistantState.SPEAKING:
                    return

                if self._is_awaiting_activation_speech:
                    self._is_awaiting_activation_speech = False
                    self._command_audio.clear()
                    self._command_start_time = time.time()
                    self._last_voice_time = time.time()
                    self.transition_to(
                        AssistantState.CAPTURING_COMMAND,
                        reason="ready for user command after activation prompt",
                    )
                    self.event_bus.publish(AudioCaptureStartedEvent(mode="command"))
                    return

                # Match exact startup greeting format only (do not skip follow-up for normal
                # AI responses that happen to start with "Good morning..." etc.)
                if _is_startup_greeting_text(
                    event.text,
                    user_title=getattr(self.config.voice, "user_title", "boss"),
                ):
                    self._resume_appropriate_state()
                    return

                if self._state == AssistantState.SPEAKING:
                    self._start_followup_window()

        self.event_bus.subscribe(SpeechOutputRequestedEvent, on_speech_requested)
        self.event_bus.subscribe(SpeechOutputFinishedEvent, on_speech_finished)

    def feed_simulated_audio(self, pcm_chunk: bytes) -> None:
        """Test helper to simulate microphone audio input deterministically."""
        self._on_audio_chunk(pcm_chunk)
