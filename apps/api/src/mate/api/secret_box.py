"""Encryption at rest for secrets the platform has to use again (AI provider keys).

``SECRETS_ENCRYPTION_KEY`` holds one or more keys, comma-separated. The first encrypts;
all of them decrypt, so a key is replaced by putting the new one in front and restarting:
``ai_config.protect_stored_keys`` re-encrypts at startup and the old key can go.

A sealed value is ``enc:v1:<token>`` (Fernet: AES-128-CBC with HMAC-SHA256). Anything
without that prefix is a value from before encryption and is returned as it is.
"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

import structlog
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from mate.api.config import get_settings

log = structlog.get_logger(__name__)

_PREFIX = "enc:v1:"


class NoEncryptionKeyError(RuntimeError):
    """A secret cannot be stored because ``SECRETS_ENCRYPTION_KEY`` is not set."""


@lru_cache(maxsize=4)
def _boxes(configured: str) -> tuple[Fernet, ...]:
    keys = [k.strip() for k in configured.split(",") if k.strip()]
    return tuple(
        Fernet(base64.urlsafe_b64encode(hashlib.sha256(k.encode()).digest())) for k in keys
    )


def _configured() -> tuple[Fernet, ...]:
    return _boxes(get_settings().secrets_encryption_key.get_secret_value())


def can_seal() -> bool:
    return bool(_configured())


def is_sealed(value: str) -> bool:
    return value.startswith(_PREFIX)


def seal(value: str) -> str:
    boxes = _configured()
    if not boxes:
        raise NoEncryptionKeyError("SECRETS_ENCRYPTION_KEY is not set")
    return _PREFIX + boxes[0].encrypt(value.encode()).decode()


def unseal(value: str) -> str | None:
    """The secret, or None if none of the configured keys opens it."""
    if not is_sealed(value):
        return value
    boxes = _configured()
    if boxes:
        try:
            return MultiFernet(boxes).decrypt(value[len(_PREFIX) :].encode()).decode()
        except InvalidToken:
            pass
    log.warning(
        "secrets.cannot_decrypt", hint="Is SECRETS_ENCRYPTION_KEY the key it was saved with?"
    )
    return None


def needs_sealing(value: str) -> bool:
    """True for a plain value, and for one sealed with a key that is being replaced."""
    boxes = _configured()
    if not boxes:
        return False
    if not is_sealed(value):
        return True
    try:
        boxes[0].decrypt(value[len(_PREFIX) :].encode())
    except InvalidToken:
        return unseal(value) is not None
    return False


__all__ = ["NoEncryptionKeyError", "can_seal", "is_sealed", "needs_sealing", "seal", "unseal"]
