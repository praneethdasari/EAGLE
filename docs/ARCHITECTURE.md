# EAGLE Architecture & System Design

## 1. Overview

**EAGLE** (Enhanced Autonomous General-purpose Local Executive) is an online-first, provider-independent AI desktop assistant with local voice processing and Windows automation, designed for future optional offline AI operation. It follows strict separation of concerns across audio input/output, AI reasoning, desktop automation, and user interface.

```mermaid
graph TD
    User([User]) <-->|Voice / Audio| AudioCapture[Audio Capture & STT]
    User <-->|Text & GUI| GUI[PySide6 Desktop Interface]
    
    AudioCapture -->|SpeechEvent| EventBus[Event Bus / Orchestrator]
    GUI -->|TextInputEvent| EventBus
    
    EventBus <-->|Query & Context| AIProvider[AI Reasoning Service]
    AIProvider <-->|ToolCallRequest| ToolRegistry[Tool Allowlist & Registry]
    
    ToolRegistry -->|Permission Check| PermManager[Permission & Safety Engine]
    PermManager -->|Execute if Approved| DesktopTools[Desktop & System Tools]
    DesktopTools -->|ToolResult| EventBus
    
    EventBus -->|SpeechResponse| TTSService[Text-to-Speech Engine]
    TTSService -->|Audio Output| User
    EventBus -->|UIUpdateEvent| GUI
```

---

## 2. Subsystem Directory Structure

```text
EAGLE/
├── AGENTS.md                  # Persistent instructions for AI agents
├── README.md                  # Project overview, installation, and usage
├── CHANGELOG.md               # Versioned change history
├── pyproject.toml             # Build, linting, formatting, and test settings
├── requirements.txt           # Production dependencies
├── requirements-dev.txt       # Development & testing dependencies
├── .env.example               # Template for optional API keys
├── .gitignore                 # Strict rules to prevent secret/artifact leakage
│
├── docs/                      # Comprehensive technical documentation
│   ├── ARCHITECTURE.md        # This document
│   ├── SETUP.md               # Setup and environment walkthrough
│   ├── DEVELOPMENT.md         # Developer guide, style guide, and test conventions
│   ├── SECURITY.md            # Threat model, safety rules, permission system
│   ├── FEATURE_STATUS.md      # Truthful matrix of features and statuses
│   ├── DECISIONS.md           # Architecture Decision Records (ADRs)
│   ├── TASK_LOG.md            # Development task logs with commit SHAs
│   └── IMPLEMENTATION_PLAN.md # Milestone tracker
│
├── eagle/                     # Main application package
│   ├── __init__.py
│   ├── main.py                # Entry point
│   │
│   ├── core/                  # Core infrastructure
│   │   ├── __init__.py
│   │   ├── config.py          # Pydantic configuration model and loader
│   │   ├── logging.py         # Structured logging with secret redaction
│   │   ├── exceptions.py      # Custom exception hierarchy
│   │   └── events.py          # Decoupled publish/subscribe event bus
│   │
│   ├── services/              # External interfaces and service clients
│   │   ├── __init__.py
│   │   ├── audio_capture.py   # Microphone listener and VAD
│   │   ├── stt.py             # Speech-to-Text abstraction
│   │   ├── tts.py             # Text-to-Speech abstraction
│   │   ├── wake_word.py       # Wake word engine
│   │   └── ai_provider.py     # Pluggable AI reasoning providers
│   │
│   ├── tools/                 # Safe system automation tools
│   │   ├── __init__.py
│   │   ├── base.py            # BaseTool abstraction and schemas
│   │   ├── registry.py        # Tool registry and allowlist enforcement
│   │   ├── apps.py            # Application launcher
│   │   ├── web.py             # Web browsing and search
│   │   ├── files.py           # Sandboxed file operations
│   │   └── system.py          # Safe system telemetry
│   │
│   └── ui/                    # PySide6 desktop user interface
│       ├── __init__.py
│       ├── main_window.py     # Main application window
│       ├── widgets/           # Visualizer, transcript, status cards
│       ├── styles/            # QSS / dark eagle styling
│       └── dialogs/           # Permission confirmations, settings
│
└── tests/                     # Automated test suite
    ├── __init__.py
    ├── conftest.py            # Pytest fixtures and mocks
    ├── unit/                  # Fast, offline unit tests
    └── integration/           # Real component interaction tests
```

---

## 3. Core Subsystems & Responsibilities

### 3.1 `eagle.core.config`
- Single source of truth for all runtime settings.
- Uses Pydantic v2 for data validation, field constraints, and schema coercion.
- **Configuration Path Precedence**:
  1. Explicit CLI argument (`--config <path>`) passed to `main.py` and `load_config()`.
  2. `EAGLE_CONFIG_PATH` environment variable (if set and non-empty).
  3. Portable mode: `./config.json` in the current working directory.
  4. Standard persistent user data directory: `%APPDATA%\EAGLE\config.json` (or `~/.eagle/config.json` on non-Windows).
- **Atomic Configuration Writes (`save_config`)**:
  - Writes configuration to a unique temporary file in the target directory (`<name>.tmp.<pid>_<uuid>`).
  - Calls `flush()` and `os.fsync()` to ensure operating system and hardware disk synchronization.
  - Validates the serialized configuration on disk against `EagleConfig` schema before replacing active files.
  - Atomically replaces the target configuration using `os.replace()`, eliminating truncation risks on crash or power loss.
  - Cleans up leftover temporary files reliably.
- **Automatic Backup Rotation**:
  - Before modifying an existing configuration, validates the active file.
  - If valid, atomically rotates it to `<name>.bak` (`config.json.bak`).
  - If the active configuration is already corrupted or incomplete, it is never copied over an existing valid backup.
- **Automatic Corruption Recovery (`load_config`)**:
  - Detects missing, empty (0 bytes), malformed JSON, or schema-invalid configurations.
  - Automatically recovers from `<name>.bak` if the primary configuration is unusable.
  - On recovery, preserves the corrupted file as `<name>.corrupted.<timestamp>` for diagnosis, restores the valid primary configuration atomically, and logs the recovery event.
  - If both primary and backup configurations are unusable, preserves both files with timestamps, logs the error, and falls back to safe default settings (`EagleConfig`), ensuring Windows startup and the single-instance guard (`eagle.lock`) never fail.
- **Dynamic Documents Reconciliation**:
  - Automatically reconciles relocated Windows Known Folders (e.g. `E:\Documents`) without granting unrestricted filesystem access.

### 3.2 `eagle.core.logging`
- Formats logs into human-readable console output and structured disk logs.
- Includes a token/key sanitizer filter to prevent API keys or secrets from leaking to disk or standard output.

### 3.3 `eagle.core.exceptions`
- Hierarchy:
  - `EagleError` (Root)
    - `ConfigurationError`
    - `AudioError` (e.g. `MicrophoneNotFoundError`, `TranscriptionError`, `SpeechSynthesisError`)
    - `AIProviderError` (e.g. `ModelUnavailableError`, `RateLimitError`)
    - `ToolError` (e.g. `ToolNotFoundError`, `ToolExecutionError`, `PermissionDeniedError`, `SecurityViolationError`)

### 3.4 `eagle.core.events`
- Event-driven communication decouples UI, audio processing, and AI execution.
- Prevents tight coupling or circular imports between services.

### 3.5 `eagle.tools`
- Every tool inherits from `BaseTool` with typed Pydantic parameters schema and structured `ToolResult`.
- The `ToolRegistry` enforces an allowlist: only explicitly registered tools can ever be executed.
- Sensitive tools require an explicit confirmation token or approval callback before execution.
- **`LaunchAppTool` (`eagle/tools/apps.py`)**:
  - Validates requested application against `SecurityConfig.allowed_applications`.
  - Rejects path traversal sequences and untrusted executable path overrides.
  - Spawns subprocesses detached using argument arrays (`[executable]`), never raw shell strings (`shell=False`).
- **`OpenWebsiteTool` (`eagle/tools/web.py`)**:
  - Enforces HTTP/HTTPS protocol validation, blocking dangerous schemes (`file:`, `javascript:`, `data:`, `ftp:`).
  - Sanitizes hostnames, blocks embedded user/password credentials, and opens URLs in the operating system default browser.
- **`WebSearchTool` (`eagle/tools/web.py`)**:
  - Formats natural language web queries across configurable search providers (Google, DuckDuckGo, Bing).
  - Inspects queries to prevent accidental leakage of local file paths, API keys, bearer tokens, or secrets.
- **`ListFilesTool` (`eagle/tools/files.py`)**:
  - Sandboxed directory reader restricted strictly to `SecurityConfig.allowed_directories`.
  - Blocks `..` traversal and symlink escapes using canonical path resolution (`Path.resolve()`).
  - Returns structured, human-readable directory listings with file sizes, timestamps, and entry limits.
- **`InspectFileTool` (`eagle/tools/files.py`)**:
  - Inspects file metadata (size, created, modified, type, symlink status) within allowed boundaries.
  - Non-destructive and strictly read-only; does not modify files or read arbitrary file contents.
- **`SystemInfoTool` (`eagle/tools/system.py`)**:
  - Reads non-invasive telemetry metrics: operating system platform, CPU utilization and cores, RAM usage, and battery level via `psutil`.
  - Supports topic-based filtering (`battery`, `cpu`, `memory`, `platform`, `all`). Gracefully handles unavailable sensors.

### 3.6 `eagle.services`
- **Audio Capture (`audio_capture.py`)**: Safely enumerates microphones via `sounddevice`, captures mono 16-bit PCM streams, calculates RMS amplitude for UI audio visualizers, and packages data into WAV containers.
- **Speech-to-Text (`stt.py`)**: Abstract `BaseSTTEngine` with implementations for local `FasterWhisperSTT` (CTranslate2) and offline `MockSTTEngine`. Features local model caching on E: drive, Silero VAD asset packaging (`collect_data_files('faster_whisper')`), and a resilient graceful fallback that catches missing/unreadable VAD ONNX asset errors and retries transcription with `vad_filter=False` to ensure uninterrupted speech recognition.
- **Text-to-Speech (`tts.py`)**: Abstract `BaseTTSEngine` providing Windows SAPI5 voice output via `Pyttsx3TTSEngine` with immediate `stop()` speech interruption support and offline `MockTTSEngine`.
- **Command Router (`command_router.py`)**: Normalizes input speech/text, extracts conversational fillers, classifies intents (`SYSTEM_CONTROL`, `APP_LAUNCH`, `WEB_SEARCH`, `WEB_OPEN`, `SYSTEM_INFO`, `FILE_OPERATION`, `CONVERSATION`), and dispatches events via the `EventBus`.

### 3.7 `eagle.services.ai_provider`
- **AI Provider Abstraction (`BaseAIProvider`)**: Clean pluggable interface defining `generate_response(messages, tools)`, `is_available()`, and `check_health()`.
- **Online-First Architecture**: Default configuration activates OpenAI (`gpt-4o-mini`) as the primary cloud reasoning provider, with full support for Groq (`llama-3.3-70b-versatile`) and future Gemini/Anthropic cloud endpoints.
- **Provider Health & Connectivity Check (`check_health()`)**: Proactively tests endpoint reachability and credentials against official models endpoints (e.g. `GET /v1/models` with Bearer auth) without consuming completion tokens.
- **Dynamic Reconfiguration (`reconfigure()`)**: Dynamically updates active providers and model configurations in memory when modified via GUI Settings without restarting the application.
- **Zero Silent Fallback**: Strictly prohibits silently substituting Mock AI or another provider in production; if credentials or network are unavailable, clear diagnostic speech and UI feedback are returned.
- **OpenAI-Compatible Client (`OpenAICompatibleProvider`)**: Universal REST client supporting OpenAI, Groq, local Ollama, and OpenAI-compatible endpoints with configurable timeouts, retries, and comprehensive HTTP/network error mapping (`AuthenticationError`, `NetworkTimeoutError`, `RateLimitExceededError`, `ModelUnavailableError`, `InvalidResponseError`).
- **Conversation Context Management (`ConversationManager`)**: Sliding-window context manager enforcing configurable `max_conversation_turns` while permanently preserving the baseline system persona prompt.
- **AI Orchestrator (`AIOrchestrator`)**:
  - Dynamically extracts tool schemas from `ToolRegistry` and presents them as standard function definitions.
  - Coordinates multi-turn tool loops up to `max_tool_iterations` per turn.
  - Emits `ToolExecutionRequestedEvent`, executes actions safely via `ToolRegistry`, appends structured `role="tool"` results, and summarizes outcomes to the user.
  - Catches provider errors (`AuthenticationError`, `NetworkTimeoutError`, `RateLimitExceededError`, `ModelUnavailableError`) and emits clear, user-friendly spoken feedback.


### 3.8 `eagle.services.wake_word` & `eagle.services.continuous_listener`
- **Wake Word Engines (`eagle/services/wake_word.py`)**:
  - `BaseWakeWordEngine`: Core interface for streaming chunk evaluation (`process_audio(pcm_data)`), readiness check, and buffer reset.
  - `SlidingSTTWakeWordEngine`: Completely local, offline keyword detection combining vocal RMS energy gating with sliding-window speech-to-text recognition and cooldown debounce.
  - `OpenWakeWordEngine`: Optional integration with ONNX-based openWakeWord models; automatically falls back to sliding STT if optional dependencies are omitted.
  - `MockWakeWordEngine`: Deterministic test engine supporting programmatic, frame-count, and synthetic keyword triggers for automated test suites.
  - `get_wake_word_engine()`: Configuration-driven factory returning the appropriate engine based on `EagleConfig`.
- **Continuous Listening & State Machine (`eagle/services/continuous_listener.py`)**:
  - `AssistantState`: Explicit state enumeration (`IDLE`, `LISTENING_FOR_WAKE_WORD`, `CAPTURING_COMMAND`, `PROCESSING_COMMAND`, `SPEAKING`, `STOPPING`, `ERROR`).
  - `VALID_TRANSITIONS`: Strict transition table; illegal state shifts raise `InvalidStateTransitionError`.
  - `ContinuousListener`: Thread-safe coordinator running background command worker queue, detecting trailing silence and maximum command duration timeouts, suppressing self-speech, and interrupting TTS on user barge-in.
  - Broadcasts `WakeWordDetectedEvent`, `ListeningStateChangedEvent`, `AudioCaptureStartedEvent`, and `AudioCaptureStoppedEvent` across the `EventBus`.

### 3.9 `eagle.ui` — PySide6 Desktop Interface
- **Theme & Palette (`eagle/ui/theme.py`)**: Custom Eagle Dark aesthetic featuring deep obsidian (`#0B0E14`), deep slate (`#151922`), cyber cyan (`#00E5FF`), and eagle gold (`#FFB300`) with dynamic QSS stylesheet generation for all Qt widgets.
- **Audio Visualizer & Microphone Indicator (`eagle/ui/visualizer.py`)**:
  - `AudioVisualizerWidget`: Real-time 32-bar animated equalizer reacting to live microphone RMS amplitude with smooth decay interpolation.
  - `MicrophoneIndicatorWidget`: Clickable pill badge with pulsating status glow for all assistant states (`LISTENING_FOR_WAKE_WORD`, `CAPTURING_COMMAND`, `PROCESSING_COMMAND`, `SPEAKING`, `IDLE`).
- **Conversation History Feed (`eagle/ui/conversation.py`)**:
  - `ConversationFeedWidget`: Scrollable container displaying formatted conversation bubbles and tool execution cards.
  - `MessageBubble`: Differentiated user and assistant speech bubbles with timestamps and rich text formatting.
  - `ToolExecutionCard`: Structured expandable card displaying tool names, execution duration, status badges, parameter previews, and structured output formatting.
- **Status Panel (`eagle/ui/status_panel.py`)**: Live sidebar displaying current assistant state, system telemetry (CPU load and RAM utilization via `psutil`), active AI provider/model, and tool security permissions.
- **Input Bar (`eagle/ui/input_bar.py`)**: Bottom docked fallback text entry bar with send button, microphone listening toggle button, and clear history controls.
- **Settings Dialog (`eagle/ui/settings_dialog.py`)**: 4-tab preferences modal enabling runtime customization of Voice/Audio, AI Providers, Security Allowlists, and UI layout with JSON persistence via `save_config()`.
- **EventBus Qt Bridge (`eagle/ui/bridge.py`)**: `EventBusQtBridge(QObject)` translating decoupled `EventBus` events into Qt signals, ensuring all UI updates occur safely on the main Qt GUI thread.
- **Main Window (`eagle/ui/main_window.py`)**: Central window orchestrating all components, keyboard shortcuts (`Ctrl+M`, `Ctrl+L`, `Ctrl+,`), background worker processing, and clean application shutdown.

---

### 3.10 Packaging & Path Architecture (eagle.core.paths & eagle.spec)
- **Runtime Detection (eagle/core/paths.py)**: is_frozen() inspects sys.frozen and sys._MEIPASS to discern between running from raw source vs. bundled PyInstaller package.
- **Resource Resolution**: get_app_root() locates assets in the PyInstaller extraction folder or repository root.
- **Data Isolation**: User configurations are persistently stored in %APPDATA%\EAGLE\config.json, logs in %APPDATA%\EAGLE\logs\eagle.log, and model caches in %LOCALAPPDATA%\EAGLE\models\, ensuring application updates never overwrite user settings.
- **PyInstaller Specification (eagle.spec)**: Configured in onedir mode (COLLECT) with console=False for zero-terminal launch, bundling hidden imports (sounddevice, pyttsx3, pydantic, psutil, PySide6) and stripping development utilities (pytest, mypy, 
uff, 	kinter).
- **Automated Packaging (scripts/build_windows.py)**: Automated build runner enforcing unit test pass, ruff lint clean, and mypy type checks before compiling the Windows binary and generating cryptographic SHA-256 checksums (dist/SHA256SUMS.txt).

---

### 3.11 Ollama Local AI Provider & Offline Execution Model
- **`OllamaProvider` (`eagle/services/ai_provider.py`)**:
  - Extends `OpenAICompatibleProvider` with Ollama-specific lifecycle management and local diagnostic health checks.
  - Runtime validation: `is_installed()` inspects Windows registry and `%PATH%` for `ollama.exe`; `is_server_running()` queries `http://localhost:11434/api/version`.
  - Model discovery: `get_available_models()` fetches installed local models via `http://localhost:11434/api/tags`; `is_model_available(name)` validates specific tags (e.g. `qwen2.5:3b`, `llama3.2:3b`).
  - Dual tool-calling engine: attempts native OpenAI-compatible structured tool schemas (`tools` parameter) first; gracefully falls back to inline JSON extraction if smaller quantized models produce inline argument dictionaries.
  - Descriptive error classification: maps unreachable servers to actionable suggestions (`"Ollama server is not running on http://localhost:11434..."`) and missing models to specific pull instructions (`"Model '...' not found. Pull it using 'ollama run ...'"`).
- **Strict Offline Mode Policy (`OfflinePolicyViolationError`)**:
  - When `ai.offline_mode` is enabled, all outbound calls to cloud AI endpoints (OpenAI, Groq, custom external hosts) are strictly intercepted and blocked with `OfflinePolicyViolationError`.
  - Guarantees zero background telemetry, data leakage, or external dependency at runtime.
- **Local Speech Recognition (`FasterWhisperSTT`)**:
  - Model caching restricted to local directory (`%LOCALAPPDATA%\EAGLE\models\whisper`).
  - When `local_files_only: true` (or offline mode), checks local cache and raises `TranscriptionError` if the model has not been pre-downloaded, prohibiting unauthorized network downloads.
- **Local Speech Synthesis (`Pyttsx3TTSEngine`)**:
  - Offline Windows SAPI5 voice enumeration via `get_available_voices()`.
  - Dynamic runtime voice selection, speaking rate, and volume adjustment with thread-safe non-blocking audio output and immediate speech interruption on barge-in.
- **Offline Wake-Word Detection (`OpenWakeWordEngine` & `SlidingSTTWakeWordEngine`)**:
  - Local model directory resolution at `%LOCALAPPDATA%\EAGLE\models\wakeword`.
  - Energy-gated RMS detection combined with sliding STT fallback for offline continuous wake activation.

---

## 4. Concurrency & Threading Model

- **Main Thread**: Runs the PySide6 Qt event loop or interactive CLI input loop, handling user gestures and keyboard commands.
- **Microphone Stream Thread**: Background audio callback managed by `sounddevice.RawInputStream`, streaming raw 16-bit PCM chunks into `AudioCaptureManager` without memory copying or numpy requirements.
- **Command Worker Thread (`EAGLE-CommandWorker`)**: Background worker thread managed by `ContinuousListener`, consuming audio command bytes from a thread-safe queue to perform STT transcription, command routing, and AI reasoning without blocking audio capture.
- **TTS Playback Worker Thread**: Dedicated speech synthesis thread allowing immediate `stop()` interruption when a barge-in event occurs.
- **Event Bus Decoupling**: All inter-thread state and data communication flows asynchronously through the thread-safe `EventBus`.
