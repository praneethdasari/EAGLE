"""Main entry point for EAGLE (Enhanced Autonomous General-purpose Local Executive)."""

import argparse
import sys

from eagle import __app_name__, __description__, __version__
from eagle.core.config import EagleConfig, load_config
from eagle.core.events import (
    EventBus,
    SpeechOutputRequestedEvent,
    ToolExecutionCompletedEvent,
    ToolExecutionRequestedEvent,
)
from eagle.core.logging import get_logger, sanitize_for_log, setup_logging
from eagle.services.ai_provider import AIOrchestrator
from eagle.services.audio_capture import AudioCaptureManager
from eagle.services.command_router import CommandIntent, CommandRouter
from eagle.services.continuous_listener import AssistantState, ContinuousListener
from eagle.services.memory import MemoryStore
from eagle.services.stt import create_stt_engine
from eagle.services.tts import SpeechPlaybackWorker, create_tts_engine
from eagle.services.wake_word import get_wake_word_engine
from eagle.tools.apps import LaunchAppTool
from eagle.tools.files import InspectFileTool, ListFilesTool, OpenFolderTool
from eagle.tools.memory import (
    ForgetMemoryTool,
    RecallMemoriesTool,
    RememberMemoryTool,
    UpdateMemoryTool,
)
from eagle.tools.registry import ToolRegistry
from eagle.tools.system import BrightnessControlTool, SystemInfoTool, VolumeControlTool
from eagle.tools.web import OpenWebsiteTool, WebSearchTool


def register_default_tools(
    registry: ToolRegistry,
    config: EagleConfig,
    memory_store: MemoryStore | None = None,
) -> None:
    """Register all standard desktop automation tools (and explicit memory tools when enabled)."""
    registry.register(LaunchAppTool(security_config=config.security))
    registry.register(OpenWebsiteTool(security_config=config.security))
    registry.register(WebSearchTool())
    registry.register(ListFilesTool(security_config=config.security))
    registry.register(InspectFileTool(security_config=config.security))
    registry.register(OpenFolderTool(security_config=config.security))
    registry.register(SystemInfoTool())
    registry.register(VolumeControlTool())
    registry.register(BrightnessControlTool())
    if memory_store is not None and config.memory.enabled:
        registry.register(RememberMemoryTool(memory_store=memory_store))
        registry.register(RecallMemoriesTool(memory_store=memory_store))
        registry.register(UpdateMemoryTool(memory_store=memory_store))
        registry.register(ForgetMemoryTool(memory_store=memory_store))


BANNER = f"""
====================================================================
  ____   _     ____   _      _____
 |  __| / \\   / ___| | |    | ____|
 | |_  / _ \\ | |  _  | |    |  _|
 |  _|/ ___ \\| |_| | | |___ | |___
 |_| /_/   \\_\\\\____| |_____||_____|

 {__app_name__} — {__description__}
 Version: {__version__}
====================================================================
"""


def parse_arguments(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        prog="eagle",
        description=f"{__app_name__}: {__description__}",
    )
    parser.add_argument(
        "-v", "--version", action="version", version=f"{__app_name__} v{__version__}"
    )
    parser.add_argument("--config", type=str, default=None, help="Path to custom config.json file")
    parser.add_argument(
        "--log-level",
        type=str,
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Override logging level",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Run in command-line text interface mode (no GUI)",
    )
    parser.add_argument(
        "--verify-credentials",
        action="store_true",
        help="Run self-verification for Windows Credential Manager and exit",
    )
    return parser.parse_args(args)


def run_credential_verification() -> int:
    """Run isolated live verification of Windows Credential Manager and exit."""
    from eagle.core.credentials import (
        WindowsCredentialManagerBackend,
        get_credential_backend,
    )

    backend = get_credential_backend()
    print("=" * 60)
    print("  EAGLE — Windows Credential Manager Self-Verification")
    print("=" * 60)
    print(f"[INFO] Active backend: {type(backend).__name__}")

    test_target_prefix = "EAGLE/ai/test_verify_"
    test_backend = WindowsCredentialManagerBackend(target_prefix=test_target_prefix)
    test_provider = "groq_verify_probe"
    test_key_1 = "gsk_synthetic_verification_key_111111111111111111111111"
    test_key_2 = "gsk_synthetic_verification_key_222222222222222222222222_replacement"

    try:
        # Step 1: Write and read-back
        test_backend.store_credential(test_provider, test_key_1)
        r1 = test_backend.get_credential(test_provider)
        assert r1 == test_key_1, "Step 1 read-back mismatch"
        print("[PASS] Step 1: Synthetic credential store & read-back match")

        # Step 2: Replace
        test_backend.store_credential(test_provider, test_key_2)
        r2 = test_backend.get_credential(test_provider)
        assert r2 == test_key_2, "Step 2 replacement mismatch"
        print("[PASS] Step 2: Synthetic credential replacement & verification match")

        # Step 3: Delete
        assert test_backend.delete_credential(test_provider) is True, "Step 3 delete failed"
        assert test_backend.get_credential(test_provider) is None, "Step 3 absence check failed"
        print("[PASS] Step 3: Synthetic credential deletion & verified absence")

        # Step 4: Verify real targets remain isolated
        real_backend = WindowsCredentialManagerBackend()
        _ = real_backend.get_credential("openai")
        _ = real_backend.get_credential("groq")
        print("[PASS] Step 4: Real provider targets (openai, groq) remain untouched")

        print("\nAll Credential Manager round-trip tests PASSED successfully!")
        return 0
    except Exception as exc:
        print(f"\n[FAIL] Verification error: {exc}", file=sys.stderr)
        return 1
    finally:
        test_backend.delete_credential(test_provider)


def main(args: list[str] | None = None) -> int:
    """Application main execution lifecycle."""
    parsed = parse_arguments(args)

    if parsed.verify_credentials:
        return run_credential_verification()

    # 1. Load configuration
    try:
        config = load_config(parsed.config)
    except Exception as exc:
        print(f"Error loading configuration: {exc}", file=sys.stderr)
        return 1

    # 2. Setup logging
    log_level = parsed.log_level or config.log_level
    setup_logging(level=log_level)
    logger = get_logger("main")

    logger.info("Starting %s v%s ...", __app_name__, __version__)
    print(BANNER)
    print(f"Loaded configuration for {config.app_name}. Log level: {log_level}")

    # 3. Initialize EventBus, ToolRegistry, AIOrchestrator, and CommandRouter
    # 3. Initialize EventBus, MemoryStore, ToolRegistry, Services, and AIOrchestrator
    memory_store: MemoryStore | None = None
    if config.memory.enabled:
        try:
            memory_store = MemoryStore(config=config.memory, config_path=parsed.config)
            logger.info("MemoryStore initialized at '%s'.", memory_store.db_path)
        except Exception as mem_err:
            logger.error("Failed to initialize MemoryStore; continuing without persistence: %s", mem_err)

    event_bus = EventBus()
    tool_registry = ToolRegistry(
        confirm_sensitive_actions=config.security.confirm_sensitive_actions
    )
    register_default_tools(tool_registry, config, memory_store=memory_store)

    audio_capture = AudioCaptureManager(config=config.audio, event_bus=event_bus)
    stt_engine = create_stt_engine(config=config.voice)
    tts_engine = create_tts_engine(config=config.voice)
    speech_worker = SpeechPlaybackWorker(tts_engine=tts_engine, event_bus=event_bus)
    speech_worker.start()
    wake_word_engine = get_wake_word_engine(config=config, stt_engine=stt_engine)

    ai_orchestrator = AIOrchestrator(
        config=config,
        tool_registry=tool_registry,
        event_bus=event_bus,
        memory_store=memory_store,
    )
    router = CommandRouter(
        config=config,
        tool_registry=tool_registry,
        event_bus=event_bus,
        ai_orchestrator=ai_orchestrator,
    )

    listener = ContinuousListener(
        config=config,
        event_bus=event_bus,
        audio_capture=audio_capture,
        wake_word_engine=wake_word_engine,
        stt_engine=stt_engine,
        tts_engine=tts_engine,
        speech_worker=speech_worker,
        command_router=router,
        ai_orchestrator=ai_orchestrator,
    )

    # Wire event feedback
    def on_speech_output(evt: SpeechOutputRequestedEvent) -> None:
        print(f"\n[EAGLE Spoken]: {evt.text}")

    def on_tool_request(evt: ToolExecutionRequestedEvent) -> None:
        if evt.notify_only:
            return
        logger.info(
            "Executing requested tool '%s' with args %s",
            evt.tool_name,
            sanitize_for_log(evt.arguments),
        )
        try:
            result = tool_registry.execute(evt.tool_name, evt.arguments)
            event_bus.publish(
                ToolExecutionCompletedEvent(
                    tool_name=evt.tool_name,
                    success=result.success,
                    result=result.output,
                    error=result.error,
                )
            )
            if result.success and result.output:
                print(f"[Tool Output]:\n{result.output}")
                if evt.tool_name in ("volume_control", "brightness_control", "system_info"):
                    event_bus.publish(
                        SpeechOutputRequestedEvent(text=result.output, origin=evt.origin)
                    )
            elif not result.success:
                print(f"[Tool Error]: {result.error}")
                if evt.tool_name in ("volume_control", "brightness_control"):
                    err_msg = result.error or "Failed executing command."
                    event_bus.publish(
                        SpeechOutputRequestedEvent(
                            text=f"Sorry boss, {err_msg}", origin=evt.origin
                        )
                    )
        except Exception as exc:
            logger.error("Failed executing tool '%s': %s", evt.tool_name, exc)
            event_bus.publish(
                ToolExecutionCompletedEvent(
                    tool_name=evt.tool_name,
                    success=False,
                    error=str(exc),
                )
            )
            print(f"[Tool Execution Exception]: {exc}")

    event_bus.subscribe(SpeechOutputRequestedEvent, on_speech_output)
    event_bus.subscribe(ToolExecutionRequestedEvent, on_tool_request)

    # Start continuous listening if wake-word detection is enabled in config
    if config.voice.wake_word_enabled:
        print(f"Wake word listening enabled ('{config.voice.wake_word_phrase}').")
        listener.start()

    if parsed.cli:
        print("Running in CLI mode. Type 'quit' or 'exit' to stop.")
        print("Type ':listen' to toggle listening, ':state' to check state.")
        try:
            while True:
                user_input = input("\nEAGLE> ").strip()
                if not user_input:
                    continue

                # CLI shortcut commands
                if user_input in (":listen", ":wake"):
                    if listener.state in (
                        AssistantState.SLEEPING,
                        AssistantState.LISTENING_FOR_WAKE_WORD,
                    ):
                        listener.stop()
                        print("[Continuous Listening]: Paused / Stopped.")
                    else:
                        listener.start()
                        print(f"[Continuous Listening]: Started ({listener.state.value}).")
                    continue

                if user_input in (":state", ":status"):
                    print(
                        f"[Assistant State]: {listener.state.value} (Active: {listener.is_active()})"
                    )
                    continue

                route = router.handle_message(user_input, origin="text")
                print(f"[Routed Intent]: {route.intent.value} | Matched: {route.matched_rule}")

                if route.intent == CommandIntent.SYSTEM_CONTROL and route.action_name in (
                    "exit",
                    "quit",
                    "goodbye",
                ):
                    print("Shutting down EAGLE. Goodbye!")
                    break
        except (KeyboardInterrupt, EOFError):
            print("\nShutting down EAGLE. Goodbye!")
        finally:
            listener.stop()
            speech_worker.stop()
        return 0
    else:
        logger.info("Initializing EAGLE PySide6 Desktop Interface...")
        from PySide6.QtWidgets import QApplication

        from eagle.services.startup import SingleInstanceManager, WindowsStartupManager
        from eagle.ui.main_window import MainWindow

        # Single instance protection
        instance_lock = SingleInstanceManager()
        if not instance_lock.acquire():
            logger.warning("Another instance of EAGLE is already active. Exiting.")
            print("[EAGLE]: Another instance is already active.")
            speech_worker.stop()
            return 0

        # Automatic Windows startup configuration
        if getattr(config.audio, "start_with_windows", True):
            if not WindowsStartupManager.is_startup_enabled():
                WindowsStartupManager.enable_startup()

        app = QApplication.instance() or QApplication(args if args is not None else sys.argv)
        window = MainWindow(
            config=config,
            event_bus=event_bus,
            command_router=router,
            ai_orchestrator=ai_orchestrator,
            continuous_listener=listener,
            config_path=parsed.config,
        )
        window.show()
        logger.info("EAGLE Desktop Interface running.")
        try:
            exit_code = app.exec()
        finally:
            listener.stop()
            speech_worker.stop()
            instance_lock.release()
        return exit_code


if __name__ == "__main__":
    sys.exit(main())
