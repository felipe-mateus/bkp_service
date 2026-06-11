#!/usr/bin/env python3
"""
Encrypted .env support
──────────────────────
Loads environment variables from an encrypted `.env.enc` file (Fernet /
AES-128-CBC + HMAC) instead of a plaintext `.env`.

Key resolution order (first match wins):
  1. BACKUP_ENV_KEY  environment variable (base64 Fernet key)
  2. Embedded build-time key  (module `_buildkey`, compiled into the .exe)
  3. `secret.key` file located next to the script / executable

If no `.env.enc` is found, falls back to a plaintext `.env` (handy for local
development). Carrying `.exe` + `.env.enc` to the target host is enough: the
key travels compiled inside the executable.
"""

import os
import sys
from io import StringIO
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv


def base_dir() -> Path:
    """Directory of the running program (PyInstaller-aware)."""
    if getattr(sys, "frozen", False):
        # Running as a bundled .exe → files live next to the executable.
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_fernet_key() -> bytes:
    """Resolve the Fernet key, raising a clear error if none is available."""
    # 1 — explicit override via environment variable
    env_key = os.getenv("BACKUP_ENV_KEY", "").strip()
    if env_key:
        return env_key.encode("utf-8")

    # 2 — key compiled into the executable at build time
    try:
        from _buildkey import KEY  # type: ignore
        if KEY:
            return KEY if isinstance(KEY, bytes) else KEY.encode("utf-8")
    except Exception:
        pass

    # 3 — key file alongside the script / executable
    key_file = base_dir() / "secret.key"
    if key_file.exists():
        return key_file.read_bytes().strip()

    raise EnvironmentError(
        "No encryption key found. Provide one via the BACKUP_ENV_KEY "
        "environment variable, an embedded build key, or a 'secret.key' file."
    )


def encrypt_env(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt raw .env bytes with the given Fernet key."""
    return Fernet(key).encrypt(plaintext)


def decrypt_env(token: bytes, key: bytes) -> bytes:
    """Decrypt .env.enc bytes; raises ValueError on a bad key/corrupt file."""
    try:
        return Fernet(key).decrypt(token)
    except InvalidToken as exc:
        raise ValueError(
            "Failed to decrypt .env.enc — wrong key or corrupted file."
        ) from exc


def load_encrypted_env() -> None:
    """
    Load environment variables, preferring an encrypted `.env.enc`.

    Order:
      1. `<base_dir>/.env.enc`  (decrypted in memory, never written to disk)
      2. `<base_dir>/.env`      (plaintext fallback for local dev)
      3. default dotenv search in the current working directory
    """
    base = base_dir()
    enc_path = base / ".env.enc"
    plain_path = base / ".env"

    if enc_path.exists():
        key = get_fernet_key()
        plaintext = decrypt_env(enc_path.read_bytes(), key)
        load_dotenv(stream=StringIO(plaintext.decode("utf-8")))
        return

    if plain_path.exists():
        load_dotenv(plain_path)
        return

    # Last resort: let python-dotenv search from the current directory.
    load_dotenv()
