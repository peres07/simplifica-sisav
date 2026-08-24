import logging

from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)


class CryptoService:
    """Fernet-based symmetric encryption for storing portal passwords.

    Uses AES-128-CBC with a key derived from the base64-encoded Fernet key.
    This is *reversible* encryption (not hashing) because we need the original
    plaintext password to log into the portal on each monitoring cycle.
    """

    def __init__(self, key: str | None = None) -> None:
        if key:
            self.fernet: Fernet | None = Fernet(key.encode("utf-8"))
        else:
            self.fernet = None
            logger.warning(
                "ENCRYPTION_KEY is not set. Passwords will be stored in "
                "plain text! Set ENCRYPTION_KEY in .env for security."
            )

    def encrypt(self, value: str) -> str:
        """Encrypt a plaintext string.

        Returns base64-encoded ciphertext as a string.
        If no encryption key is configured, returns the value as-is (fallback).
        """
        if self.fernet is None:
            return value
        return self.fernet.encrypt(value.encode("utf-8")).decode("utf-8")

    def decrypt(self, encrypted: str) -> str:
        """Decrypt a ciphertext string back to plaintext.

        If no encryption key is configured, returns the value as-is (fallback).
        """
        if self.fernet is None:
            return encrypted
        return self.fernet.decrypt(encrypted.encode("utf-8")).decode("utf-8")
