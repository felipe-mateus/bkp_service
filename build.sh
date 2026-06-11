#!/usr/bin/env bash
#
# build.sh — compile backup_mssql.py into a single executable with PyInstaller,
#            embedding a Fernet key and producing the encrypted .env.enc.
#
# IMPORTANT: PyInstaller does NOT cross-compile. To get a Windows .exe you must
#            run this ON Windows (e.g. Git Bash). Running it on Linux produces a
#            Linux ELF binary. The SQL Server ODBC Driver 17 must be installed
#            on the target host (it is not bundled into the executable).
#
# Usage:
#   ./build.sh                 # uses ./.env as the plaintext source
#   ENV_FILE=prod.env ./build.sh
#
# What you ship to the target host afterwards:
#   - dist/backup_mssql(.exe)
#   - .env.enc
# Do NOT ship secret.key — keep it safe to re-encrypt .env later.

set -euo pipefail

cd "$(dirname "$0")"

ENV_FILE="${ENV_FILE:-.env}"
APP="backup_mssql.py"
NAME="backup_mssql"

# ── Resolve a Python interpreter ─────────────────────────────────────────────
if command -v python >/dev/null 2>&1; then
    PY=python
elif command -v python3 >/dev/null 2>&1; then
    PY=python3
else
    echo "ERROR: Python not found in PATH." >&2
    exit 1
fi
echo ">> Using interpreter: $($PY --version 2>&1)"

# ── Dependencies ─────────────────────────────────────────────────────────────
echo ">> Installing/ensuring dependencies ..."
$PY -m pip install --quiet --upgrade pip
$PY -m pip install --quiet -r requirements.txt
$PY -m pip install --quiet pyinstaller

# ── Plaintext .env must exist ────────────────────────────────────────────────
if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: '$ENV_FILE' not found. Copy .env.example to .env and fill it in." >&2
    exit 1
fi

# ── Key: reuse secret.key if present, otherwise generate a fresh one ─────────
if [[ -f secret.key ]]; then
    echo ">> Reusing existing secret.key"
    KEY="$(tr -d '\r\n' < secret.key)"
else
    echo ">> Generating a new Fernet key → secret.key"
    KEY="$($PY -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
    printf '%s' "$KEY" > secret.key
    chmod 600 secret.key 2>/dev/null || true
fi

# ── Embed the key in a build-time module (compiled into the exe) ─────────────
echo ">> Writing build-time key module (_buildkey.py)"
printf 'KEY = b"%s"\n' "$KEY" > _buildkey.py
# Always remove the key module from source, even on failure.
trap 'rm -f _buildkey.py' EXIT

# ── Encrypt the .env using that same key ─────────────────────────────────────
echo ">> Encrypting '$ENV_FILE' → .env.enc"
$PY encrypt_env.py -k "$KEY" -i "$ENV_FILE" -o .env.enc

# ── Build the single-file executable ─────────────────────────────────────────
echo ">> Building executable with PyInstaller ..."
$PY -m PyInstaller \
    --onefile \
    --clean \
    --noconfirm \
    --name "$NAME" \
    --hidden-import _buildkey \
    --hidden-import pyodbc \
    "$APP"

echo ""
echo "============================================================"
echo " Build complete."
echo "   Executable : dist/${NAME}$( [[ "${OS:-}" == Windows_NT ]] && echo .exe )"
echo "   Encrypted  : .env.enc"
echo ""
echo " Ship to the target host:  the executable  +  .env.enc"
echo " Keep private (do NOT ship): secret.key"
echo " Reminder: install the SQL Server ODBC Driver 17 on the host."
echo "============================================================"
