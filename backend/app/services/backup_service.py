import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from app.config import BACKEND_ROOT, resolve_sqlite_path, settings

logger = logging.getLogger("aegis.backup")


def get_sqlite_path(database_url: str) -> Optional[Path]:
    """
    Extracts and resolves the local file path from a SQLAlchemy SQLite connection URL.
    Relative paths are resolved deterministically against `BACKEND_ROOT`, never `os.getcwd()`.
    """
    return resolve_sqlite_path(database_url)


def _resolve_explicit_db_path(db_path: Path | str) -> Path:
    candidate = Path(db_path)
    if candidate.is_absolute():
        return candidate.resolve()
    return (BACKEND_ROOT / candidate).resolve()


def create_sqlite_backup(
    source_db_path: Optional[Path | str] = None,
    backup_dir: Optional[Path | str] = None,
) -> Path:
    """
    Creates an atomic online backup of the SQLite database.
    Does NOT log any patient health measurements or personal data.
    """
    if source_db_path is None:
        extracted = get_sqlite_path(settings.database_url)
        if not extracted:
            raise ValueError(f"Cannot perform SQLite backup on non-file database URL: {settings.database_url}")
        src_path = extracted
    else:
        src_path = _resolve_explicit_db_path(source_db_path)

    if not src_path.exists():
        raise FileNotFoundError(f"Source database file not found: {src_path}")

    # Default backup directory: explicit backup_dir > settings.backup_dir > test isolation > default backups/ dir
    if backup_dir:
        target_dir = Path(backup_dir)
    elif settings.backup_dir:
        target_dir = Path(settings.backup_dir)
    elif settings.env == "testing":
        import tempfile
        target_dir = Path(tempfile.gettempdir()) / "aegis_test_backups"
    else:
        target_dir = src_path.parent / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)

    timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_file = target_dir / f"aegis_vault_backup_{timestamp_str}.db"

    # SQLite native online backup API
    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(backup_file))
    try:
        with dst_conn:
            src_conn.backup(dst_conn, pages=100)
        logger.info(f"SQLite backup successfully created at: {backup_file.name}")
    finally:
        src_conn.close()
        dst_conn.close()

    return backup_file


def checkpoint_sqlite_wal(
    db_path: Path | str,
    *,
    mode: str = "PASSIVE",
) -> tuple[int, int, int]:
    """
    Executes an explicit SQLite WAL checkpoint (`PASSIVE`, `FULL`, `RESTART`, or `TRUNCATE`)
    without logging any sensitive data.
    Returns `(busy, log_frames, checkpointed_frames)` as reported by `PRAGMA wal_checkpoint(...)`.
    """
    clean_mode = (mode or "PASSIVE").strip().upper()
    if clean_mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        raise ValueError(f"Unsupported SQLite WAL checkpoint mode: {mode!r}")

    target_path = _resolve_explicit_db_path(db_path)
    if not target_path.exists():
        raise FileNotFoundError(f"SQLite database file not found: {target_path}")

    conn = sqlite3.connect(str(target_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        row = conn.execute(f"PRAGMA wal_checkpoint({clean_mode})").fetchone()
        if not row or len(row) < 3:
            return (0, 0, 0)
        return (int(row[0]), int(row[1]), int(row[2]))
    finally:
        conn.close()


def restore_sqlite_backup(
    backup_file: Path | str,
    target_db_path: Optional[Path | str] = None,
) -> None:
    """
    Restores target SQLite database from a valid backup file.
    Does NOT log any sensitive health records.
    """
    bk_path = Path(backup_file).resolve()
    if not bk_path.exists():
        raise FileNotFoundError(f"Backup file not found: {bk_path}")

    if target_db_path is None:
        extracted = get_sqlite_path(settings.database_url)
        if not extracted:
            raise ValueError("Target database path must be specified for non-file database URL.")
        dst_path = extracted
    else:
        dst_path = _resolve_explicit_db_path(target_db_path)

    dst_path.parent.mkdir(parents=True, exist_ok=True)

    src_conn = sqlite3.connect(str(bk_path))
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        with dst_conn:
            src_conn.backup(dst_conn, pages=100)
        logger.info(f"Database successfully restored from: {bk_path.name}")
    finally:
        src_conn.close()
        dst_conn.close()
