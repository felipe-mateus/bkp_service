#!/usr/bin/env python3
"""
encrypt_env.py — turn a plaintext `.env` into an encrypted `.env.enc`.

Examples
--------
  # Generate a fresh key and encrypt .env → .env.enc
  python encrypt_env.py --gen-key

  # Encrypt using an existing key (base64 Fernet key)
  python encrypt_env.py -k 'XJ8...=' -i .env -o .env.enc

  # Just print a new key (to store in BACKUP_ENV_KEY or secret.key)
  python encrypt_env.py --print-key
"""

import argparse
import sys
from pathlib import Path

from cryptography.fernet import Fernet

from crypto_env import encrypt_env, get_fernet_key


def main() -> int:
    ap = argparse.ArgumentParser(description="Encrypt a .env file with Fernet.")
    ap.add_argument("-i", "--input", default=".env", help="Plaintext .env (default: .env)")
    ap.add_argument("-o", "--output", default=".env.enc", help="Encrypted output (default: .env.enc)")
    ap.add_argument("-k", "--key", help="Fernet key (base64). Overrides key resolution.")
    ap.add_argument("--gen-key", action="store_true", help="Generate a new key, encrypt, and save it to secret.key")
    ap.add_argument("--print-key", action="store_true", help="Generate and print a new key, then exit.")
    args = ap.parse_args()

    if args.print_key:
        print(Fernet.generate_key().decode("utf-8"))
        return 0

    # Resolve the key to use.
    if args.gen_key:
        key = Fernet.generate_key()
        Path("secret.key").write_bytes(key)
        try:
            Path("secret.key").chmod(0o600)
        except OSError:
            pass
        print("New key written to secret.key (keep it safe — do NOT ship it).")
    elif args.key:
        key = args.key.encode("utf-8")
    else:
        key = get_fernet_key()  # from BACKUP_ENV_KEY / _buildkey / secret.key

    in_path = Path(args.input)
    if not in_path.exists():
        print(f"ERROR: input file not found: {in_path}", file=sys.stderr)
        return 1

    token = encrypt_env(in_path.read_bytes(), key)
    Path(args.output).write_bytes(token)
    print(f"Encrypted {in_path} → {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
