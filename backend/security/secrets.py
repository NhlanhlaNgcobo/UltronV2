"""Server-side secret handling.

* Broker client secrets and OAuth tokens never leave the backend process: they
  are not returned by any API endpoint, not logged, and not sent to the browser.
* At rest they are encrypted with Fernet (AES-128-CBC + HMAC-SHA256, from the
  pinned ``cryptography`` package). The key comes from, in order:
  1. ``ULTRON_SECRET_KEY`` env var (urlsafe base64 Fernet key), or
  2. the key file at ``ULTRON_SECRET_KEYFILE`` (default ``./data/secret.key``),
     created on first use with owner-only permissions where the OS supports it.
* ``Secret`` wraps plaintext values so accidental ``repr``/logging prints
  ``***``.

Rotating the master key requires re-encrypting stored tokens (not automated in
this build).
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from backend.core.ports import REDACTED

__all__ = ["Secret", "SecretBox", "load_secret_box", "SecretDecryptionError"]

DEFAULT_KEYFILE = Path("data") / "secret.key"


class SecretDecryptionError(Exception):
    """Ciphertext could not be decrypted (wrong key or tampered data)."""


class Secret:
    """Opaque holder for a sensitive string. ``str()``/``repr()`` are redacted;
    call :meth:`reveal` only at the point of use (e.g. building a request)."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("secret must be a non-empty string")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Secret({REDACTED})"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


class SecretBox:
    """Symmetric encryption for secrets at rest."""

    def __init__(self, key: bytes) -> None:
        self._fernet = Fernet(key)

    def encrypt(self, secret: Secret) -> bytes:
        return self._fernet.encrypt(secret.reveal().encode("utf-8"))

    def decrypt(self, token: bytes) -> Secret:
        try:
            return Secret(self._fernet.decrypt(token).decode("utf-8"))
        except InvalidToken as exc:
            raise SecretDecryptionError("cannot decrypt secret (wrong key or tampered)") from exc


def _write_keyfile(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


def load_secret_box(keyfile: Path | None = None, *, create: bool = True) -> SecretBox:
    """Build a :class:`SecretBox` from env or key file (see module docstring)."""
    env_key = os.environ.get("ULTRON_SECRET_KEY")
    if env_key:
        return SecretBox(env_key.encode("ascii"))
    path = keyfile or Path(os.environ.get("ULTRON_SECRET_KEYFILE", str(DEFAULT_KEYFILE)))
    if path.exists():
        return SecretBox(path.read_bytes().strip())
    if not create:
        raise FileNotFoundError(f"secret key file not found: {path}")
    return SecretBox(_write_keyfile(path))
