#!/usr/bin/env python3
"""
MSSQL Full Backup Script
─────────────────────────
Steps:
  1. Check available disk space
  2. Full database backup (BACKUP DATABASE → .bak)
  3. Compress .bak → .zip, then remove .bak
  4. Upload .zip to S3
  5. Send email (success/failure) with a presigned download URL
"""

import os
import sys
import zipfile
import logging
import smtplib
import shutil
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

import pyodbc
import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from crypto_env import load_encrypted_env

# Loads .env.enc (encrypted) if present, otherwise falls back to a plaintext .env
load_encrypted_env()

# ─── Logging ─────────────────────────────────────────────────────────────────
LOG_FILE = Path(os.getenv("LOG_FILE", "backup.log"))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE),
    ],
)
log = logging.getLogger(__name__)


# ─── Configuration ───────────────────────────────────────────────────────────
def _require(key: str) -> str:
    """Return env var value or raise a clear error if missing."""
    val = os.getenv(key, "").strip()
    if not val:
        raise EnvironmentError(f"Required environment variable not set: {key}")
    return val


# SQL Server
DB_HOST     = _require("DB_HOST")
DB_PORT     = os.getenv("DB_PORT", "").strip()  # leave empty for named instances
DB_NAME     = _require("DB_NAME")


def _build_server(host: str, port: str) -> str:
    """
    Build the ODBC SERVER token.

    A named instance (host\\instance) and an explicit TCP port cannot be mixed:
      - port given      → connect to host,port  (instance name is dropped)
      - no port given   → use host as-is; a named instance is resolved by the
                          SQL Server Browser service (UDP 1434 must be reachable)
    """
    if port:
        base = host.split("\\", 1)[0]
        return f"{base},{port}"
    return host
DB_USER     = _require("DB_USER")
DB_PASSWORD = _require("DB_PASSWORD")

# Backup
BACKUP_DIR    = Path(_require("BACKUP_DIR"))
MIN_FREE_GB   = float(os.getenv("MIN_FREE_GB", "10"))
_extra_bak    = os.getenv("EXTRA_BAK_DIR", "").strip()
EXTRA_BAK_DIR: Optional[Path] = Path(_extra_bak) if _extra_bak else None

# S3 — credentials NOT stored here; loaded by boto3 from env / profile / IAM role
S3_BUCKET         = _require("S3_BUCKET")
S3_PREFIX         = os.getenv("S3_PREFIX", "mssql-backups/").rstrip("/")
S3_REGION         = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
PRESIGNED_EXPIRY  = int(os.getenv("PRESIGNED_EXPIRY_HOURS", "24")) * 3600  # seconds

# Email (SMTP)
EMAIL_FROM    = _require("EMAIL_FROM")
EMAIL_TO      = [e.strip() for e in _require("EMAIL_TO").split(",")]
SMTP_HOST     = _require("SMTP_HOST")
SMTP_PORT     = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER     = _require("SMTP_USER")
SMTP_PASSWORD = _require("SMTP_PASSWORD")


# ─── Email helpers ───────────────────────────────────────────────────────────
def _send_email(subject: str, body_html: str) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = EMAIL_FROM
    msg["To"]      = ", ".join(EMAIL_TO)
    msg.attach(MIMEText(body_html, "html"))

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.login(SMTP_USER, SMTP_PASSWORD)
        smtp.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())

    log.info("Email sent -> %s", EMAIL_TO)


def notify(success: bool, step: str, detail: str = "", download_url: str = "") -> None:
    icon    = "✅" if success else "❌"
    status  = "SUCCESS" if success else "FAILURE"
    subject = (f"[MSSQL Backup] {icon} {status} — {DB_NAME}"
               if success else
               f"[MSSQL Backup] {icon} {status} — {step} — {DB_NAME}")

    url_block = ""
    if download_url:
        hours = PRESIGNED_EXPIRY // 3600
        url_block = f"""
        <p>
          <b>Download link</b> (expires in {hours}h):<br>
          <a href="{download_url}">{download_url}</a>
        </p>"""

    body = f"""
    <html>
    <body style="font-family:Arial,sans-serif;line-height:1.6">
      <h2 style="color:{'#2e7d32' if success else '#c62828'}">
        {icon} MSSQL Backup — {status}
      </h2>
      <table cellspacing="6">
        <tr><td><b>Database</b></td><td>{DB_NAME} @ {DB_HOST}{f':{DB_PORT}' if DB_PORT else ''}</td></tr>
        <tr><td><b>Step</b></td><td>{step}</td></tr>
        <tr><td><b>Detail</b></td><td>{detail or "—"}</td></tr>
        <tr><td><b>Timestamp</b></td><td>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</td></tr>
      </table>
      {url_block}
    </body>
    </html>
    """

    try:
        _send_email(subject, body)
    except Exception as exc:
        log.error("Failed to send email: %s", exc)


# ─── Step 1: Disk space ───────────────────────────────────────────────────────
def check_disk_space() -> None:
    log.info("Checking disk space on '%s' ...", BACKUP_DIR)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    usage   = shutil.disk_usage(BACKUP_DIR)
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)

    log.info(
        "Disk — total: %.2f GB | free: %.2f GB | required: %.2f GB",
        total_gb, free_gb, MIN_FREE_GB,
    )

    if free_gb < MIN_FREE_GB:
        raise RuntimeError(
            f"Insufficient disk space: {free_gb:.2f} GB free, "
            f"{MIN_FREE_GB:.2f} GB required."
        )


# ─── Step 2: Full database backup ────────────────────────────────────────────
def run_backup(bak_path: Path) -> None:
    conn_str = (
        f"DRIVER={{ODBC Driver 17 for SQL Server}};"
        f"SERVER={_build_server(DB_HOST, DB_PORT)};"
        f"DATABASE=master;"
        f"UID={DB_USER};"
        f"PWD={DB_PASSWORD};"
        f"TrustServerCertificate=yes;"
    )

    sql = f"""
        BACKUP DATABASE [{DB_NAME}]
        TO DISK = N'{bak_path.as_posix()}'
        WITH
            NOFORMAT,
            INIT,
            NAME    = N'{DB_NAME} - Full Backup - {datetime.now():%Y-%m-%d %H:%M}',
            SKIP,
            NOREWIND,
            NOUNLOAD,
            COMPRESSION,
            STATS   = 10;
    """

    log.info("Connecting to SQL Server and starting BACKUP DATABASE ...")
    with pyodbc.connect(conn_str, autocommit=True, timeout=60) as conn:
        cursor = conn.cursor()
        cursor.execute(sql)
        # Drain informational messages / progress result sets
        while cursor.nextset():
            pass

    log.info("Backup completed -> %s (%.2f MB)", bak_path.name, bak_path.stat().st_size / (1024**2))


# ─── Step 3: Compress → ZIP, remove .bak ─────────────────────────────────────
def compress_backup(bak_path: Path) -> Path:
    zip_path = bak_path.with_suffix(".zip")
    log.info("Compressing '%s' -> '%s' ...", bak_path.name, zip_path.name)

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(bak_path, arcname=bak_path.name)

    log.info(
        "Compression done — ZIP: %.2f MB (was %.2f MB)",
        zip_path.stat().st_size / (1024**2),
        bak_path.stat().st_size / (1024**2),
    )

    bak_path.unlink()
    log.info(".bak file removed.")

    if EXTRA_BAK_DIR and EXTRA_BAK_DIR.is_dir():
        removed = 0
        for bak in EXTRA_BAK_DIR.glob("*.bak"):
            bak.unlink()
            log.info("Extra BAK removed: %s", bak)
            removed += 1
        if removed:
            log.info("Extra BAK dir cleanup: %d file(s) removed from '%s'.", removed, EXTRA_BAK_DIR)

    return zip_path


# ─── ZIP retention: remove ZIPs older than N days ────────────────────────────
def purge_old_zips(backup_dir: Path, days: int = 7) -> None:
    from datetime import timezone
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    removed = 0
    for z in backup_dir.glob("*.zip"):
        if z.stat().st_mtime < cutoff:
            z.unlink()
            log.info("Old ZIP purged (>%dd): %s", days, z.name)
            removed += 1
    log.info("ZIP retention cleanup: %d old file(s) removed.", removed)


# ─── Step 4: Upload to S3 ────────────────────────────────────────────────────
def upload_to_s3(zip_path: Path) -> str:
    """Upload zip to S3 and return a presigned download URL."""
    s3_key = f"{S3_PREFIX}/{zip_path.name}"
    log.info("Uploading to s3://%s/%s ...", S3_BUCKET, s3_key)

    # boto3 resolves credentials automatically (see .env.example for options)
    s3 = boto3.client("s3", region_name=S3_REGION)

    s3.upload_file(
        str(zip_path),
        S3_BUCKET,
        s3_key,
        ExtraArgs={"ServerSideEncryption": "AES256"},
    )
    log.info("Upload completed.")

    url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": s3_key},
        ExpiresIn=PRESIGNED_EXPIRY,
    )
    log.info("Presigned URL generated (expires in %dh).", PRESIGNED_EXPIRY // 3600)
    return url


# ─── Main ─────────────────────────────────────────────────────────────────────
def main() -> None:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_path  = BACKUP_DIR / f"{DB_NAME}_{timestamp}.bak"
    zip_path: Optional[Path] = None

    # 1 — Disk space
    try:
        check_disk_space()
    except Exception as exc:
        log.error("STEP 1 FAILED — Disk space: %s", exc)
        notify(False, "Disk Space Check", str(exc))
        sys.exit(1)

    # 2 — Backup
    try:
        run_backup(bak_path)
    except Exception as exc:
        log.error("STEP 2 FAILED — Backup: %s", exc)
        notify(False, "Database Backup", str(exc))
        sys.exit(1)

    # 3 — Compress
    try:
        zip_path = compress_backup(bak_path)
    except Exception as exc:
        log.error("STEP 3 FAILED — Compression: %s", exc)
        notify(False, "Compression", str(exc))
        sys.exit(1)

    zip_size_mb = zip_path.stat().st_size / (1024 ** 2)

    # 4 — Upload to S3
    download_url = ""
    try:
        download_url = upload_to_s3(zip_path)
        purge_old_zips(BACKUP_DIR)
    except (ClientError, NoCredentialsError) as exc:
        log.error("STEP 4 FAILED — S3 upload: %s", exc)
        notify(False, "S3 Upload", str(exc))
        sys.exit(1)
    except Exception as exc:
        log.error("STEP 4 FAILED — S3 upload (unexpected): %s", exc)
        notify(False, "S3 Upload", str(exc))
        sys.exit(1)

    # 5 — Success notification
    notify(
        True,
        "All steps completed",
        f"File: {zip_path.name} ({zip_size_mb:.2f} MB)",
        download_url,
    )
    log.info("=== Backup finished successfully ===")


if __name__ == "__main__":
    main()
