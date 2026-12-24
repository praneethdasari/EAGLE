# EAGLE 🦅

> **EAGLE**: **E**nhanced **A**utonomous **G**eneral-purpose **L**ocal **E**xecutive  
> *A modular, secure, AI-powered desktop voice assistant built for Windows.*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.13](https://img.shields.io/badge/Python-3.13-brightgreen.svg)](https://www.python.org/)
[![Code Style: Ruff](https://img.shields.io/badge/Code%20Style-Ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![Tests: Pytest](https://img.shields.io/badge/Tests-Pytest-yellow.svg)](https://docs.pytest.org/)

---

## 📖 Overview

**EAGLE** is an online-first, provider-independent AI desktop assistant with local voice processing and Windows automation, designed for future optional offline AI operation. It pairs responsive local voice processing with configurable cloud AI reasoning (OpenAI, Groq) and safe desktop automation.

### Key Highlights
- **Original Identity**: Bespoke dark eagle-themed desktop interface built with PySide6.
- **Online-First Intelligence**: Provider-independent AI architecture with OpenAI (`gpt-4o-mini`) as primary reference cloud provider, alongside Groq and future Gemini integrations.
- **Local-First Voice**: Designed for low-latency local speech recognition (Faster-Whisper with Silero VAD) and responsive Windows SAPI5 text-to-speech.
- **Safety by Design**: Sandboxed tool system with strict allowlists, path traversal protection, secret redaction, and mandatory confirmation for destructive operations.
- **Pluggable Architecture**: Common AI provider interface supporting cloud providers (OpenAI, Groq) and future optional offline operation via local Ollama models.
- **Text & Voice Dual Mode**: Seamless text-input fallback when audio hardware is unavailable or silent operation is preferred.

---

## 🛠️ System Requirements

- **Operating System**: Microsoft Windows 10/11 (64-bit AMD64)
- **Python**: Version 3.13 (recommended) or 3.11+
- **Audio**: Working microphone and audio output device

---

## 🚀 Quickstart & Installation

### 1. Clone the Repository
```powershell
git clone https://github.com/praneethdasari/EAGLE.git
cd EAGLE
```

### 2. Set Up Virtual Environment
```powershell
# Create isolated environment using Python 3.13
py -3.13 -m venv .venv

# Activate environment in PowerShell
.\.venv\Scripts\Activate.ps1
```

### 3. Install Dependencies
```powershell
pip install --upgrade pip
pip install -r requirements-dev.txt
```

### 4. Configuration
Create your configuration file from the template:
```powershell
Copy-Item .env.example .env
```
*(Optional)* Add your preferred AI provider API key inside `.env`.

---

## 🧪 Running the Tests

EAGLE includes an automated test suite designed to run fast and completely offline:
```powershell
pytest
```
To run with detailed test execution output:
```powershell
pytest -v
```

---

## 🔒 Security Architecture

1. **Strict Tool Allowlist**: The AI model has no raw shell access. It can only trigger pre-registered and validated tools.
2. **Path Sandboxing**: File operations are restricted to explicitly configured directories. Path traversal outside safe boundaries is detected and blocked.
3. **Secret Redaction**: Structured logging automatically redacts API keys and bearer tokens from logs.
4. **Local Audio**: Microphone capture is processed locally and discarded immediately after transcription.

Read the full threat model in [docs/SECURITY.md](docs/SECURITY.md).

---

## 📚 Project Documentation

- [System Architecture](docs/ARCHITECTURE.md)
- [Setup & Installation Guide](docs/SETUP.md)
- [Developer Guide](docs/DEVELOPMENT.md)
- [Security & Permission Model](docs/SECURITY.md)
- [Feature Status Matrix](docs/FEATURE_STATUS.md)
- [Architectural Decisions (ADRs)](docs/DECISIONS.md)
- [Task Log](docs/TASK_LOG.md)
- [Milestone Implementation Plan](docs/IMPLEMENTATION_PLAN.md)
- [Windows Build & Packaging Guide](docs/BUILD_GUIDE.md)
- [Windows 11 Installation Guide](docs/INSTALLATION_GUIDE.md)
- [Offline & Local AI Setup Guide](docs/OFFLINE_SETUP.md)
- [Release Hardening Checklist](docs/RELEASE_CHECKLIST.md)
- [Project Recovery Guide](docs/PROJECT_RECOVERY.md)
- [Persistent Agent Instructions (AGENTS.md)](AGENTS.md)

---

## ⚡ Desktop Automation & Tools

EAGLE executes verified desktop automation actions through a sandboxed tool registry:
- **Application Launcher (`launch_app`)**: Safely launches approved applications (e.g. Notepad, Calculator, Edge) from `SecurityConfig.allowed_applications` without shell injection.
- **Web Navigation (`open_website`)**: Validates and opens verified HTTP/HTTPS addresses in the user's default browser, strictly blocking non-web schemes and embedded credentials.
- **Web Search (`web_search`)**: Queries Google, DuckDuckGo, or Bing while blocking transmission of local file paths or secret API tokens.
- **Sandboxed Directory Listing (`list_files`)**: Inspects permitted directory contents with formatted sizes and timestamps, stopping `..` traversal and symlink escapes.
- **File Metadata Inspection (`inspect_file`)**: Non-destructively reads file timestamps, sizes, and file types within allowed directories.
- **System Telemetry (`system_info`)**: Gathers live platform, CPU utilization, memory, and battery status metrics via `psutil`.
- **Master Audio Volume Control (`volume_control`)**: Native Windows audio volume adjustment via `pycaw` (get, set, increase, decrease, mute, unmute).
- **Display Brightness Control (`brightness_control`)**: Native monitor brightness management via `screen_brightness_control` (get, set, increase, decrease, max, min).

---

## 🗺️ Roadmap & Milestones

- **Milestone 0**: Environment Inspection & Blueprint (Completed)
- **Milestone 1**: Foundation & Testing Infrastructure (Completed)
- **Milestone 2**: Voice Interaction Subsystem & Command Routing (Completed)
- **Milestone 3**: Safe Desktop Actions & Automation (Completed)
- **Milestone 4**: AI Reasoning & Tool Calling Orchestrator (Completed)
- **Milestone 5**: Wake Word Detection & Continuous Listening (Completed)
- **Milestone 6**: PySide6 Desktop GUI (Completed)
- **Milestone 7**: Release Hardening & Windows Executable Packaging (Completed)
- **Milestone 8**: Real-World Deployment & Offline AI Integration (Completed)
- **Milestone 8.1**: Real-World Repair, Interaction Lifecycle & Reliability (Completed)
- **Milestone 9**: Multi-modal Vision Perception & Desktop Intelligence (Planned)
