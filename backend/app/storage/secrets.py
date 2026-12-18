"""Encryption for secrets stored in the database (GitHub tokens, host tokens).

`SecretStore` is the interface; production swaps the implementation for a KMS-backed one without
touching callers. Ciphertext is opaque bytes: never log it, never send it to the browser.
"""

from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings


class SecretStoreError(Exception):
    """Raised for any failure to encrypt or decrypt. Messages never contain secret material."""


class SecretStore(Protocol):
    def encrypt(self, plaintext: str) -> bytes: ...

    def decrypt(self, ciphertext: bytes) -> str: ...


class FernetSecretStore:
    """Local implementation: symmetric Fernet encryption with `SECRET_ENCRYPTION_KEY`.

    Generate a key with:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    """

    def __init__(self, key: str) -> None:
        if not key:
            raise SecretStoreError("SECRET_ENCRYPTION_KEY is not set")
        try:
            self._fernet = Fernet(key.encode())
        except ValueError as exc:  # wrong length / not url-safe base64
            raise SecretStoreError("SECRET_ENCRYPTION_KEY is not a valid Fernet key") from exc

    def encrypt(self, plaintext: str) -> bytes:
        return self._fernet.encrypt(plaintext.encode())

    def decrypt(self, ciphertext: bytes) -> str:
        try:
            return self._fernet.decrypt(ciphertext).decode()
        except InvalidToken as exc:
            raise SecretStoreError("could not decrypt: wrong key or corrupted data") from exc


class KmsSecretStore:
    """Placeholder for production (a cloud KMS key or secrets manager). Not implemented yet."""

    def encrypt(self, plaintext: str) -> bytes:
        raise NotImplementedError("KMS-backed secret store is not implemented yet")

    def decrypt(self, ciphertext: bytes) -> str:
        raise NotImplementedError("KMS-backed secret store is not implemented yet")


def get_secret_store(settings: Settings) -> SecretStore:
    return FernetSecretStore(settings.secret_encryption_key)
