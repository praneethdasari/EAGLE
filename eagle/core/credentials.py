"""Secure credential management subsystem for EAGLE using Windows Credential Manager and DPAPI.

Provides isolated, per-provider API key storage, retrieval, and deletion without
writing secrets to plaintext configuration files or logging raw credentials.
"""

import hmac
import sys
from abc import ABC, abstractmethod
from typing import Any

from eagle.core.logging import get_logger

logger = get_logger("core.credentials")

TARGET_PREFIX = "EAGLE/ai/"


class CredentialError(Exception):
    """Base exception for all credential management operations."""

    pass


class CredentialStorageError(CredentialError):
    """Raised when storing a credential in the backend fails."""

    pass


class CredentialVerificationError(CredentialError):
    """Raised when read-back verification fails after store or delete."""

    pass


class BaseCredentialBackend(ABC):
    """Abstract interface for credential storage backends."""

    @abstractmethod
    def store_credential(self, provider: str, secret: str) -> None:
        """Securely store a secret for the given provider."""
        pass

    @abstractmethod
    def get_credential(self, provider: str) -> str | None:
        """Retrieve a secret for the given provider."""
        pass

    @abstractmethod
    def delete_credential(self, provider: str) -> bool:
        """Delete a secret for the given provider. Return True if deleted or False if not found."""
        pass

    @abstractmethod
    def has_credential(self, provider: str) -> bool:
        """Return True if a secret exists for the given provider."""
        pass


class WindowsCredentialManagerBackend(BaseCredentialBackend):
    """Windows Credential Manager implementation using pywin32 win32cred."""

    def __init__(self, target_prefix: str = TARGET_PREFIX) -> None:
        self.target_prefix = target_prefix

    def _get_target(self, provider: str) -> str:
        return f"{self.target_prefix}{provider.lower().strip()}"

    @staticmethod
    def _normalize_blob(blob: Any) -> str:
        """Normalize CredentialBlob from Windows Credential Manager to a clean string.

        Handles UTF-16LE, UTF-8, trailing null terminators, and string representations safely.
        """
        if isinstance(blob, str):
            return blob.rstrip("\x00")

        if isinstance(blob, (bytes, bytearray)):
            # If length is at least 2 and second byte is null (UTF-16LE indicator for ASCII characters)
            if len(blob) >= 2 and blob[1] == 0:
                try:
                    return blob.decode("utf-16-le").rstrip("\x00")
                except UnicodeDecodeError:
                    pass

            # Try UTF-8 decoding
            try:
                return blob.decode("utf-8").rstrip("\x00")
            except UnicodeDecodeError:
                pass

            # Fallback to UTF-16LE with replace, then UTF-8 with replace
            try:
                return blob.decode("utf-16-le", errors="replace").rstrip("\x00")
            except Exception:
                return blob.decode("utf-8", errors="replace").rstrip("\x00")

        return str(blob).rstrip("\x00")

    def _write_raw(self, target: str, username: str, secret: str) -> None:
        """Write a credential directly to Windows Credential Manager via CredWrite."""
        import win32cred  # type: ignore[import-untyped]

        cred: dict[str, Any] = {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": username,
            "CredentialBlob": secret,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }
        win32cred.CredWrite(cred, 0)

    def store_credential(self, provider: str, secret: str) -> None:
        if not secret or not secret.strip():
            raise ValueError(
                f"Cannot store empty secret for provider '{provider}'. "
                "To delete a credential, call delete_credential() explicitly."
            )

        import win32cred  # type: ignore[import-untyped]

        target = self._get_target(provider)
        uname = provider.lower().strip()

        # Capture previous working credential to restore if writing or verification fails
        previous_secret = self.get_credential(provider)

        try:
            self._write_raw(target, uname, secret)
            logger.info(
                "Securely stored credential in Windows Credential Manager for target '%s'",
                target,
            )
        except Exception as exc:
            logger.error(
                "Failed storing credential in Windows Credential Manager for target '%s': %s",
                target,
                exc,
            )
            raise CredentialStorageError(
                f"Failed writing credential for target '{target}': {exc}"
            ) from exc

        # Read-back verification
        verified = self.get_credential(provider)

        # Constant-time comparison
        matched = False
        if verified is not None:
            matched = hmac.compare_digest(verified, secret)
            if not matched:
                # Also check normalized forms (null-stripped or whitespace-stripped)
                if hmac.compare_digest(verified.rstrip("\x00"), secret.rstrip("\x00")):
                    matched = True
                elif hmac.compare_digest(verified.strip(), secret.strip()):
                    matched = True

        if not matched:
            # RESTORE previous working credential where possible
            try:
                if previous_secret is not None:
                    self._write_raw(target, uname, previous_secret)
                    logger.info("Restored previous working credential for target '%s'", target)
                else:
                    win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
                    logger.info("Cleaned up unverified credential for target '%s'", target)
            except Exception as restore_exc:
                logger.error("Failed restoring previous credential for target '%s': %s", target, restore_exc)

            written_type = type(secret).__name__
            written_chars = len(secret)
            written_bytes = len(secret.encode("utf-8"))
            read_type = type(verified).__name__ if verified is not None else "None"
            read_chars = len(verified) if verified is not None else 0
            read_bytes = len(verified.encode("utf-8")) if verified is not None else 0

            raise CredentialVerificationError(
                f"Read-back verification failed for provider '{provider}': "
                f"target='{target}', written={written_type}(chars={written_chars}, bytes={written_bytes}), "
                f"read={read_type}(chars={read_chars}, bytes={read_bytes}), matched=False. "
                "Previous working credentials were preserved."
            )

    def get_credential(self, provider: str) -> str | None:
        import win32cred  # type: ignore[import-untyped]

        target = self._get_target(provider)
        try:
            cred = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            err_code = getattr(exc, "winerror", None) or (
                exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
            )
            if err_code != 1168:  # ERROR_NOT_FOUND is expected when no credential exists
                logger.warning("CredRead for target '%s' returned error %s: %s", target, err_code, exc)
            return None

        blob = cred.get("CredentialBlob")
        if blob is None:
            return None

        return self._normalize_blob(blob)

    def delete_credential(self, provider: str) -> bool:
        import win32cred  # type: ignore[import-untyped]

        target = self._get_target(provider)
        try:
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
            logger.info(
                "Deleted credential from Windows Credential Manager for target '%s'",
                target,
            )
            return True
        except Exception as exc:
            err_code = getattr(exc, "winerror", None) or (
                exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
            )
            if err_code != 1168:
                logger.warning("CredDelete for target '%s' returned error %s: %s", target, err_code, exc)
            return False

    def has_credential(self, provider: str) -> bool:
        return self.get_credential(provider) is not None


class InMemoryCredentialBackend(BaseCredentialBackend):
    """Isolated, in-memory credential storage for unit testing and fallback environments."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def store_credential(self, provider: str, secret: str) -> None:
        key = provider.lower().strip()
        if not secret or not secret.strip():
            raise ValueError(
                f"Cannot store empty secret for provider '{provider}'. "
                "To delete a credential, call delete_credential() explicitly."
            )
        previous_secret = self._store.get(key)
        self._store[key] = secret

        # Read-back verification
        verified = self.get_credential(provider)
        matched = False
        if verified is not None:
            matched = hmac.compare_digest(verified, secret)
            if not matched:
                if hmac.compare_digest(verified.rstrip("\x00"), secret.rstrip("\x00")):
                    matched = True
                elif hmac.compare_digest(verified.strip(), secret.strip()):
                    matched = True

        if not matched:
            if previous_secret is not None:
                self._store[key] = previous_secret
            else:
                self._store.pop(key, None)
            raise CredentialVerificationError(
                f"Read-back verification failed for provider '{provider}': "
                f"target='{key}', written={type(secret).__name__}(chars={len(secret)}), "
                f"read={type(verified).__name__ if verified is not None else 'None'}(chars={len(verified) if verified is not None else 0}), "
                "matched=False. Previous working credentials were preserved."
            )

    def get_credential(self, provider: str) -> str | None:
        return self._store.get(provider.lower().strip())

    def delete_credential(self, provider: str) -> bool:
        key = provider.lower().strip()
        if key in self._store:
            del self._store[key]
            return True
        return False

    def has_credential(self, provider: str) -> bool:
        return provider.lower().strip() in self._store

    def clear(self) -> None:
        self._store.clear()


_active_backend: BaseCredentialBackend | None = None


def get_credential_backend() -> BaseCredentialBackend:
    """Return the active credential storage backend."""
    global _active_backend
    if _active_backend is not None:
        return _active_backend

    if sys.platform == "win32":
        try:
            import win32cred  # type: ignore[import-untyped]  # noqa: F401

            _active_backend = WindowsCredentialManagerBackend()
            return _active_backend
        except ImportError:
            pass

    _active_backend = InMemoryCredentialBackend()
    return _active_backend


def set_credential_backend(backend: BaseCredentialBackend | None) -> None:
    """Explicitly override the active credential storage backend (primarily for testing)."""
    global _active_backend
    _active_backend = backend


def reset_credential_backend() -> None:
    """Reset the active backend to default platform discovery."""
    global _active_backend
    _active_backend = None


def store_credential(provider: str, secret: str) -> None:
    """Securely store an API key credential for the given provider."""
    get_credential_backend().store_credential(provider, secret)


def get_credential(provider: str) -> str | None:
    """Retrieve the stored API key credential for the given provider."""
    return get_credential_backend().get_credential(provider)


def delete_credential(provider: str) -> bool:
    """Delete the stored API key credential for the given provider."""
    return get_credential_backend().delete_credential(provider)


def has_credential(provider: str) -> bool:
    """Check if an API key credential exists for the given provider."""
    return get_credential_backend().has_credential(provider)
