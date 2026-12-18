import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.storage.secrets import (
    FernetSecretStore,
    KmsSecretStore,
    SecretStoreError,
    get_secret_store,
)


def _store() -> FernetSecretStore:
    return FernetSecretStore(Fernet.generate_key().decode())


def test_round_trip() -> None:
    store = _store()
    token = "ghp_exampleToken123"
    ciphertext = store.encrypt(token)
    assert isinstance(ciphertext, bytes)
    assert token.encode() not in ciphertext
    assert store.decrypt(ciphertext) == token


def test_round_trip_unicode_and_empty() -> None:
    store = _store()
    for value in ["", "pässwörd-🔑", "x" * 10_000]:
        assert store.decrypt(store.encrypt(value)) == value


def test_encryption_is_not_deterministic() -> None:
    store = _store()
    assert store.encrypt("same") != store.encrypt("same")


def test_wrong_key_cannot_decrypt() -> None:
    ciphertext = _store().encrypt("secret")
    with pytest.raises(SecretStoreError) as exc:
        _store().decrypt(ciphertext)
    assert "secret" not in str(exc.value)


def test_tampered_ciphertext_rejected() -> None:
    store = _store()
    ciphertext = bytearray(store.encrypt("secret"))
    ciphertext[-3] ^= 0x01
    with pytest.raises(SecretStoreError):
        store.decrypt(bytes(ciphertext))


@pytest.mark.parametrize("bad_key", ["", "not-a-fernet-key", "short"])
def test_invalid_or_missing_key_fails_clearly(bad_key: str) -> None:
    with pytest.raises(SecretStoreError) as exc:
        FernetSecretStore(bad_key)
    assert bad_key not in str(exc.value) or bad_key == ""


def test_factory_uses_settings_key() -> None:
    key = Fernet.generate_key().decode()
    store = get_secret_store(Settings.model_validate({"secret_encryption_key": key}))
    assert store.decrypt(store.encrypt("hi")) == "hi"


def test_kms_stub_is_explicitly_unimplemented() -> None:
    with pytest.raises(NotImplementedError):
        KmsSecretStore().encrypt("x")
    with pytest.raises(NotImplementedError):
        KmsSecretStore().decrypt(b"x")
