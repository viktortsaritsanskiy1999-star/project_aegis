from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.database import assert_safe_migration_target, init_db
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.audit_review import ClinicalAIAuditReview
from app.models.beta_whitelist import BetaAccessWhitelist
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.patient_google_identity import PatientGoogleIdentity
from app.models.telemetry_hr_chunk import TelemetryHrChunk, TelemetryHrChunkKey
from app.security.encryption import (
    BINARY_AEAD_MAGIC_V1,
    ENVELOPE_MARKER_KEY,
    EncryptionConfigurationError,
    EncryptionContext,
    EncryptionFormatError,
    EncryptionService,
    is_encrypted_envelope,
)
from app.security.orm_encryption import (
    get_active_encryption_service,
    is_non_medical_operational_report_type,
)
from app.services.backup_service import create_sqlite_backup, restore_sqlite_backup

logger = logging.getLogger("aegis.encryption_migration")

TARGET_ALEMBIC_REVISION = "0010_telemetry_hr_chunks_and_indexes"
ENCRYPTED_BACKUP_MAGIC = b"AEGIS_ENC_SQLITE_BK_V1\n"


class EncryptionMigrationError(RuntimeError):
    """Base error for Stage 3.2C encryption migration and recovery."""


class EncryptionMigrationVerificationError(EncryptionMigrationError):
    """Raised when post-migration or recovery verification fails closed."""


@dataclass(frozen=True)
class TableInventoryCounts:
    table: str
    total: int
    encrypted: int
    plaintext: int
    operational_skipped: int
    needs_rekey: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MigrationInventoryReport:
    db_path: str
    alembic_revision: Optional[str]
    active_encryption_kid: Optional[str]
    active_blind_index_kid: Optional[str]
    sqlite_integrity_ok: bool
    is_fully_encrypted: bool
    all_on_active_kid: bool
    tables: Dict[str, TableInventoryCounts]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "alembic_revision": self.alembic_revision,
            "active_encryption_kid": self.active_encryption_kid,
            "active_blind_index_kid": self.active_blind_index_kid,
            "sqlite_integrity_ok": self.sqlite_integrity_ok,
            "is_fully_encrypted": self.is_fully_encrypted,
            "all_on_active_kid": self.all_on_active_kid,
            "tables": {k: v.to_dict() for k, v in self.tables.items()},
        }


@dataclass(frozen=True)
class TableMigrationStats:
    table: str
    total: int
    newly_encrypted: int
    rekeyed: int
    already_encrypted: int
    skipped_operational: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MigrationExecutionResult:
    db_path: str
    backup_path: Optional[str]
    encrypted_backup_path: Optional[str]
    pre_inventory: MigrationInventoryReport
    post_inventory: MigrationInventoryReport
    table_stats: Dict[str, TableMigrationStats]
    vacuum_completed: bool
    plaintext_backup_wiped: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "backup_path": self.backup_path,
            "encrypted_backup_path": self.encrypted_backup_path,
            "pre_inventory": self.pre_inventory.to_dict(),
            "post_inventory": self.post_inventory.to_dict(),
            "table_stats": {k: v.to_dict() for k, v in self.table_stats.items()},
            "vacuum_completed": self.vacuum_completed,
            "plaintext_backup_wiped": self.plaintext_backup_wiped,
        }


def secure_wipe_file(file_path: Path | str) -> None:
    """Overwrites a file with zeroes, syncs to disk, and unlinks it cleanly."""
    target = Path(file_path).resolve()
    if not target.exists():
        return
    size = target.stat().st_size
    if size > 0:
        chunk_size = 65536
        zero_chunk = b"\x00" * chunk_size
        with target.open("r+b") as fh:
            remaining = size
            while remaining > 0:
                to_write = min(remaining, chunk_size)
                fh.write(zero_chunk[:to_write] if to_write < chunk_size else zero_chunk)
                remaining -= to_write
            fh.flush()
            os.fsync(fh.fileno())
    target.unlink()


def create_encrypted_sqlite_backup(
    source_db_path: Path | str,
    backup_dir: Path | str,
    *,
    svc: Optional[EncryptionService] = None,
) -> Path:
    """
    Creates an atomic SQLite snapshot and protects it in an AEAD AES-256-GCM
    `.db.enc` file with SHA-256 integrity binding, wiping the temporary raw `.db`.
    """
    active_svc = svc or get_active_encryption_service()
    if active_svc is None:
        raise EncryptionConfigurationError(
            "Cannot create encrypted backup: AEGIS encryption keys are not configured."
        )

    src_path = Path(source_db_path).resolve()
    target_dir = Path(backup_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    # Checkpoint WAL on source first so the backup captures 100% of committed pages
    _checkpoint_sqlite_wal(src_path)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    tmp_plain = target_dir / f".tmp_backup_{ts}_{uuid.uuid4().hex[:8]}.db"
    enc_path = target_dir / f"aegis_vault_backup_{ts}.db.enc"

    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(tmp_plain))
    try:
        with dst_conn:
            src_conn.backup(dst_conn, pages=100)
    finally:
        src_conn.close()
        dst_conn.close()

    try:
        raw_bytes = tmp_plain.read_bytes()
    finally:
        secure_wipe_file(tmp_plain)

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    ctx = EncryptionContext(
        table="model_reports",
        record_id=f"sqlite_backup_{ts}",
        cycle_id="sqlite_backup_vault",
        report_type="sqlite_encrypted_backup",
        privacy_level="server_only",
        version=1,
    )
    envelope = active_svc.encrypt_json(
        {
            "format": "aegis_sqlite_backup_v1",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "byte_length": len(raw_bytes),
            "sha256": sha256_hex,
            "db_b64": base64.b64encode(raw_bytes).decode("ascii"),
        },
        context=ctx,
    )
    header_meta = {
        "aad_record_id": ctx.record_id,
        "envelope": envelope,
    }
    enc_path.write_bytes(
        ENCRYPTED_BACKUP_MAGIC + json.dumps(header_meta, separators=(",", ":")).encode("utf-8")
    )
    logger.info("Encrypted SQLite backup created: %s", enc_path.name)
    return enc_path


def restore_encrypted_sqlite_backup(
    backup_file: Path | str,
    target_db_path: Path | str,
    *,
    svc: Optional[EncryptionService] = None,
) -> None:
    """
    Restores a SQLite database from either an encrypted `.db.enc` backup (verifying AEAD tag
    and SHA-256 checksum) or a legacy raw `.db` backup, then validates `PRAGMA integrity_check`.
    """
    bk_path = Path(backup_file).resolve()
    if not bk_path.exists():
        raise FileNotFoundError(f"Backup file not found: {bk_path}")

    dst_path = Path(target_db_path).resolve()
    assert_safe_migration_target(dst_path)

    raw_file_bytes = bk_path.read_bytes()
    if raw_file_bytes.startswith(ENCRYPTED_BACKUP_MAGIC):
        active_svc = svc or get_active_encryption_service()
        if active_svc is None:
            raise EncryptionConfigurationError(
                "Cannot restore encrypted backup: AEGIS encryption keys are not configured."
            )
        payload_bytes = raw_file_bytes[len(ENCRYPTED_BACKUP_MAGIC) :]
        try:
            meta = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EncryptionFormatError("Malformed encrypted backup container header.") from exc
        if not isinstance(meta, dict) or "aad_record_id" not in meta or "envelope" not in meta:
            raise EncryptionFormatError("Missing required encrypted backup metadata fields.")

        ctx = EncryptionContext(
            table="model_reports",
            record_id=str(meta["aad_record_id"]),
            cycle_id="sqlite_backup_vault",
            report_type="sqlite_encrypted_backup",
            privacy_level="server_only",
            version=1,
        )
        decoded = active_svc.decrypt_json(meta["envelope"], context=ctx)
        if not isinstance(decoded, dict) or "db_b64" not in decoded or "sha256" not in decoded:
            raise EncryptionFormatError("Decrypted backup payload has invalid structure.")

        db_bytes = base64.b64decode(decoded["db_b64"].encode("ascii"), validate=True)
        if hashlib.sha256(db_bytes).hexdigest() != decoded["sha256"]:
            raise EncryptionMigrationVerificationError(
                "Encrypted backup SHA-256 verification failed after decryption."
            )

        tmp_restore = dst_path.parent / f".tmp_restore_{uuid.uuid4().hex[:8]}.db"
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_restore.write_bytes(db_bytes)
        try:
            if not _check_sqlite_integrity(tmp_restore):
                raise EncryptionMigrationVerificationError(
                    "Decrypted SQLite backup failed PRAGMA integrity_check before restore."
                )
            _remove_sqlite_sidecars(dst_path)
            if dst_path.exists():
                secure_wipe_file(dst_path)
            restore_sqlite_backup(tmp_restore, dst_path)
        finally:
            secure_wipe_file(tmp_restore)
    else:
        if not _check_sqlite_integrity(bk_path):
            raise EncryptionMigrationVerificationError(
                f"Backup SQLite file failed PRAGMA integrity_check: {bk_path.name}"
            )
        _remove_sqlite_sidecars(dst_path)
        if dst_path.exists():
            secure_wipe_file(dst_path)
        restore_sqlite_backup(bk_path, dst_path)

    if not _check_sqlite_integrity(dst_path):
        raise EncryptionMigrationVerificationError(
            f"Restored SQLite database failed PRAGMA integrity_check: {dst_path.name}"
        )


def _remove_sqlite_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            secure_wipe_file(sidecar)


def _checkpoint_sqlite_wal(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def _check_sqlite_integrity(db_path: Path) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return bool(row and str(row[0]).strip().lower() == "ok")
    finally:
        conn.close()


def scrub_sqlite_storage(db_path: Path | str) -> bool:
    """
    Truncates SQLite WAL, switches journal to DELETE so no leftover `-wal`/`-shm` hold
    stale plaintext pages, runs `VACUUM` with `PRAGMA secure_delete=ON`, and verifies integrity.
    """
    resolved = Path(db_path).resolve()
    conn = sqlite3.connect(str(resolved))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).strip().lower() != "ok":
            raise EncryptionMigrationVerificationError(
                f"SQLite integrity check failed after VACUUM: {row!r}"
            )
    finally:
        conn.close()
    _remove_sqlite_sidecars(resolved)
    return True


def _parse_json_envelope_dict(raw_val: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw_val, dict):
        return raw_val if is_encrypted_envelope(raw_val) else None
    if isinstance(raw_val, str):
        stripped = raw_val.lstrip()
        if not stripped.startswith("{"):
            return None
        try:
            parsed = json.loads(raw_val)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict) and is_encrypted_envelope(parsed):
            return parsed
    return None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def inspect_database_encryption_state(
    db_path: Path | str,
    *,
    active_kid: Optional[str] = None,
    active_blind_index_kid: Optional[str] = None,
) -> MigrationInventoryReport:
    """
    Performs read-only raw SQLite inspection of schema version and encryption coverage
    across all sensitive AEGIS tables without leaking medical values or secret keys.
    """
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Database file not found: {resolved}")

    svc = None
    try:
        svc = get_active_encryption_service()
    except EncryptionConfigurationError:
        svc = None

    resolved_kid = active_kid
    if resolved_kid is None and svc is not None:
        resolved_kid = svc._key_provider.get_active_kid()
    resolved_bidx_kid = active_blind_index_kid
    if resolved_bidx_kid is None and svc is not None:
        resolved_bidx_kid = svc._get_active_blind_index_kid()

    conn = sqlite3.connect(f"file:{resolved.as_posix()}?mode=ro", uri=True)
    try:
        existing_tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        alembic_rev: Optional[str] = None
        if "alembic_version" in existing_tables:
            row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            alembic_rev = str(row[0]) if row else None

        integ_row = conn.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(integ_row and str(integ_row[0]).strip().lower() == "ok")

        counts: Dict[str, TableInventoryCounts] = {}

        # 1. anamnesis_drafts
        if "anamnesis_drafts" in existing_tables:
            total = enc = plain = rekey = 0
            for (raw_data,) in conn.execute("SELECT draft_data FROM anamnesis_drafts").fetchall():
                total += 1
                env = _parse_json_envelope_dict(raw_data)
                if env is not None:
                    enc += 1
                    if resolved_kid and env.get("kid") != resolved_kid:
                        rekey += 1
                else:
                    plain += 1
            counts["anamnesis_drafts"] = TableInventoryCounts(
                "anamnesis_drafts", total, enc, plain, 0, rekey
            )

        # 2. model_reports
        if "model_reports" in existing_tables:
            total = enc = plain = skipped = rekey = 0
            for rtype, raw_c in conn.execute(
                "SELECT report_type, content FROM model_reports"
            ).fetchall():
                total += 1
                if is_non_medical_operational_report_type(rtype):
                    skipped += 1
                    continue
                env = _parse_json_envelope_dict(raw_c)
                if env is not None:
                    enc += 1
                    if resolved_kid and env.get("kid") != resolved_kid:
                        rekey += 1
                else:
                    plain += 1
            counts["model_reports"] = TableInventoryCounts(
                "model_reports", total, enc, plain, skipped, rekey
            )

        # 3. health_measurements
        if "health_measurements" in existing_tables:
            hm_cols = _table_columns(conn, "health_measurements")
            has_0008 = {"record_uuid", "encrypted_payload"}.issubset(hm_cols)
            total = enc = plain = rekey = 0
            if has_0008:
                rows = conn.execute(
                    "SELECT pulse, systolic, diastolic, spo2, note, raw_metadata, record_uuid, encrypted_payload "
                    "FROM health_measurements"
                ).fetchall()
                for pulse, sys_bp, dia_bp, spo2, note, raw_meta, rec_uuid, enc_raw in rows:
                    total += 1
                    env = _parse_json_envelope_dict(enc_raw)
                    plaintext_cleared = (
                        pulse is None
                        and sys_bp is None
                        and dia_bp is None
                        and spo2 is None
                        and (note == "" or note is None)
                        and raw_meta in (None, "null")
                        and bool(rec_uuid)
                    )
                    if env is not None and plaintext_cleared:
                        enc += 1
                        if resolved_kid and env.get("kid") != resolved_kid:
                            rekey += 1
                    else:
                        plain += 1
            else:
                (cnt,) = conn.execute("SELECT COUNT(*) FROM health_measurements").fetchone()
                total = int(cnt or 0)
                plain = total
            counts["health_measurements"] = TableInventoryCounts(
                "health_measurements", total, enc, plain, 0, rekey
            )

        # 3b. telemetry_hr_chunks (HR-05 Phase 2 binary AEAD chunks)
        if "telemetry_hr_chunks" in existing_tables:
            total = enc = plain = rekey = 0
            for is_enc, kid_val, blob_val in conn.execute(
                "SELECT is_encrypted, encryption_kid, payload_blob FROM telemetry_hr_chunks"
            ).fetchall():
                total += 1
                blob_bytes = bytes(blob_val) if isinstance(blob_val, (bytes, bytearray, memoryview)) else b""
                if bool(is_enc) and blob_bytes.startswith(BINARY_AEAD_MAGIC_V1):
                    enc += 1
                    if resolved_kid and kid_val != resolved_kid:
                        rekey += 1
                else:
                    plain += 1
            counts["telemetry_hr_chunks"] = TableInventoryCounts(
                "telemetry_hr_chunks", total, enc, plain, 0, rekey
            )

        # 4. clinical_ai_audit_reviews
        if "clinical_ai_audit_reviews" in existing_tables:
            total = enc = plain = rekey = 0
            for (notes_val,) in conn.execute(
                "SELECT notes FROM clinical_ai_audit_reviews"
            ).fetchall():
                total += 1
                if notes_val is None:
                    enc += 1
                    continue
                env = _parse_json_envelope_dict(notes_val)
                if env is not None:
                    enc += 1
                    if resolved_kid and env.get("kid") != resolved_kid:
                        rekey += 1
                else:
                    plain += 1
            counts["clinical_ai_audit_reviews"] = TableInventoryCounts(
                "clinical_ai_audit_reviews", total, enc, plain, 0, rekey
            )

        # 5. patient_google_identities
        if "patient_google_identities" in existing_tables:
            total = enc = plain = rekey = 0
            for (email_val,) in conn.execute(
                "SELECT email FROM patient_google_identities"
            ).fetchall():
                total += 1
                if email_val is None:
                    enc += 1
                    continue
                env = _parse_json_envelope_dict(email_val)
                if env is not None:
                    enc += 1
                    if resolved_kid and env.get("kid") != resolved_kid:
                        rekey += 1
                else:
                    plain += 1
            counts["patient_google_identities"] = TableInventoryCounts(
                "patient_google_identities", total, enc, plain, 0, rekey
            )

        # 6. beta_access_whitelist
        if "beta_access_whitelist" in existing_tables:
            bw_cols = _table_columns(conn, "beta_access_whitelist")
            has_bidx = "identifier_blind_index" in bw_cols
            total = enc = plain = rekey = 0
            if has_bidx:
                rows = conn.execute(
                    "SELECT identifier_type, identifier_value, identifier_blind_index FROM beta_access_whitelist"
                ).fetchall()
            else:
                rows = [
                    (it, iv, None)
                    for it, iv in conn.execute(
                        "SELECT identifier_type, identifier_value FROM beta_access_whitelist"
                    ).fetchall()
                ]
            for id_type, id_val, bidx in rows:
                total += 1
                bidx_present = bool(bidx and ":" in str(bidx))
                if (id_type or "").lower() == "email":
                    env = _parse_json_envelope_dict(id_val)
                    if env is not None and bidx_present:
                        enc += 1
                        need_aes_rekey = bool(resolved_kid and env.get("kid") != resolved_kid)
                        need_bidx_rekey = bool(
                            resolved_bidx_kid and not str(bidx).startswith(f"{resolved_bidx_kid}:")
                        )
                        if need_aes_rekey or need_bidx_rekey:
                            rekey += 1
                    else:
                        plain += 1
                else:
                    if bidx_present:
                        enc += 1
                        if resolved_bidx_kid and not str(bidx).startswith(f"{resolved_bidx_kid}:"):
                            rekey += 1
                    else:
                        plain += 1
            counts["beta_access_whitelist"] = TableInventoryCounts(
                "beta_access_whitelist", total, enc, plain, 0, rekey
            )

        is_fully_encrypted = (
            alembic_rev == TARGET_ALEMBIC_REVISION
            and integrity_ok
            and all(c.plaintext == 0 for c in counts.values())
        )
        all_on_active = all(c.needs_rekey == 0 for c in counts.values())

        return MigrationInventoryReport(
            db_path=str(resolved),
            alembic_revision=alembic_rev,
            active_encryption_kid=resolved_kid,
            active_blind_index_kid=resolved_bidx_kid,
            sqlite_integrity_ok=integrity_ok,
            is_fully_encrypted=is_fully_encrypted,
            all_on_active_kid=all_on_active,
            tables=counts,
        )
    finally:
        conn.close()


def verify_database_fully_encrypted(
    db_path: Path | str,
    *,
    check_orm_decryption: bool = True,
    require_active_kid: bool = False,
) -> MigrationInventoryReport:
    """
    Fail-closed verification asserting schema revision 0008, SQLite integrity, zero remaining
    plaintext rows across all 6 protected tables, and optional full ORM decryption with
    `allow_plaintext_legacy_read=False`.
    """
    report = inspect_database_encryption_state(db_path)
    if report.alembic_revision != TARGET_ALEMBIC_REVISION:
        raise EncryptionMigrationVerificationError(
            f"Expected Alembic revision '{TARGET_ALEMBIC_REVISION}', got '{report.alembic_revision}'."
        )
    if not report.sqlite_integrity_ok:
        raise EncryptionMigrationVerificationError("SQLite integrity check failed.")

    plaintext_tables = [
        f"{name}({counts.plaintext})"
        for name, counts in report.tables.items()
        if counts.plaintext > 0
    ]
    if plaintext_tables:
        raise EncryptionMigrationVerificationError(
            f"Database still contains unencrypted plaintext records: {', '.join(plaintext_tables)}."
        )

    if require_active_kid and not report.all_on_active_kid:
        rekey_pending = [
            f"{name}({counts.needs_rekey})"
            for name, counts in report.tables.items()
            if counts.needs_rekey > 0
        ]
        raise EncryptionMigrationVerificationError(
            f"Not all records were rotated to active kid: {', '.join(rekey_pending)}."
        )

    if check_orm_decryption:
        resolved = Path(db_path).resolve()
        svc = get_active_encryption_service()
        if svc is None:
            raise EncryptionConfigurationError(
                "Encryption keys must be active to run ORM decryption verification."
            )
        prev_legacy_flag = settings.allow_plaintext_legacy_read
        settings.allow_plaintext_legacy_read = False
        ver_engine = create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(
                f"file:{resolved.as_posix()}?mode=ro",
                uri=True,
                check_same_thread=False,
            ),
        )
        VerSession = sessionmaker(autocommit=False, autoflush=False, bind=ver_engine)
        try:
            with VerSession() as s:
                s.scalars(select(AnamnesisDraft)).all()
                s.scalars(select(ModelReport)).all()
                s.scalars(select(HealthMeasurement)).all()
                from app.services.telemetry_hr_codec import decode_telemetry_hr_chunk

                for ch in s.scalars(select(TelemetryHrChunk)).all():
                    decode_telemetry_hr_chunk(ch)
                s.scalars(select(ClinicalAIAuditReview)).all()
                s.scalars(select(PatientGoogleIdentity)).all()
                s.scalars(select(BetaAccessWhitelist)).all()
        finally:
            settings.allow_plaintext_legacy_read = prev_legacy_flag
            ver_engine.dispose()

    return report


def _snapshot_ownership_and_counts(db_path: Path) -> Dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        patients = {
            r[0] for r in conn.execute("SELECT patient_id FROM patients").fetchall()
        }
        cycles = dict(
            conn.execute("SELECT cycle_id, patient_id FROM medical_cycles").fetchall()
        )
        google_subs = dict(
            conn.execute(
                "SELECT google_sub, patient_id FROM patient_google_identities"
            ).fetchall()
        )
        counts = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in (
                "patients",
                "medical_cycles",
                "anamnesis_drafts",
                "model_reports",
                "health_measurements",
                "clinical_ai_audit_reviews",
                "patient_google_identities",
                "beta_access_whitelist",
            )
        }
        has_chunks_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_hr_chunks'"
            ).fetchone()
            is not None
        )
        counts["telemetry_hr_chunks"] = (
            int(conn.execute("SELECT COUNT(*) FROM telemetry_hr_chunks").fetchone()[0])
            if has_chunks_tbl
            else 0
        )
        return {
            "patients": patients,
            "cycles": cycles,
            "google_subs": google_subs,
            "counts": counts,
        }
    finally:
        conn.close()


def _raw_table_status_maps(
    conn: sqlite3.Connection,
    *,
    active_kid: str,
    active_bidx_kid: str,
) -> Dict[str, Dict[Any, str]]:
    """
    Classifies every primary key before migration/rekey inside SQLite as:
    'plaintext', 'rekey', 'encrypted', 'null_skip', or 'operational'.
    """
    maps: Dict[str, Dict[Any, str]] = {}

    draft_map: Dict[str, str] = {}
    for did, raw in conn.execute("SELECT draft_id, draft_data FROM anamnesis_drafts").fetchall():
        env = _parse_json_envelope_dict(raw)
        if env is None:
            draft_map[did] = "plaintext"
        elif env.get("kid") != active_kid:
            draft_map[did] = "rekey"
        else:
            draft_map[did] = "encrypted"
    maps["anamnesis_drafts"] = draft_map

    rep_map: Dict[str, str] = {}
    for rid, rtype, raw in conn.execute(
        "SELECT report_id, report_type, content FROM model_reports"
    ).fetchall():
        if is_non_medical_operational_report_type(rtype):
            rep_map[rid] = "operational"
            continue
        env = _parse_json_envelope_dict(raw)
        if env is None:
            rep_map[rid] = "plaintext"
        elif env.get("kid") != active_kid:
            rep_map[rid] = "rekey"
        else:
            rep_map[rid] = "encrypted"
    maps["model_reports"] = rep_map

    hm_map: Dict[int, str] = {}
    for mid, pulse, sys_bp, dia_bp, spo2, note, raw_meta, rec_uuid, enc_raw in conn.execute(
        "SELECT id, pulse, systolic, diastolic, spo2, note, raw_metadata, record_uuid, encrypted_payload "
        "FROM health_measurements"
    ).fetchall():
        env = _parse_json_envelope_dict(enc_raw)
        cleared = (
            pulse is None
            and sys_bp is None
            and dia_bp is None
            and spo2 is None
            and (note == "" or note is None)
            and raw_meta in (None, "null")
            and bool(rec_uuid)
        )
        if env is None or not cleared:
            hm_map[mid] = "plaintext"
        elif env.get("kid") != active_kid:
            hm_map[mid] = "rekey"
        else:
            hm_map[mid] = "encrypted"
    maps["health_measurements"] = hm_map

    thc_map: Dict[int, str] = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_hr_chunks'"
    ).fetchone() is not None:
        for cid, is_enc, kid_val, blob_val in conn.execute(
            "SELECT id, is_encrypted, encryption_kid, payload_blob FROM telemetry_hr_chunks"
        ).fetchall():
            blob_bytes = bytes(blob_val) if isinstance(blob_val, (bytes, bytearray, memoryview)) else b""
            if not bool(is_enc) or not blob_bytes.startswith(BINARY_AEAD_MAGIC_V1):
                thc_map[cid] = "plaintext"
            elif kid_val != active_kid:
                thc_map[cid] = "rekey"
            else:
                thc_map[cid] = "encrypted"
    maps["telemetry_hr_chunks"] = thc_map

    rev_map: Dict[str, str] = {}
    for rid, notes in conn.execute(
        "SELECT review_id, notes FROM clinical_ai_audit_reviews"
    ).fetchall():
        if notes is None:
            rev_map[rid] = "null_skip"
            continue
        env = _parse_json_envelope_dict(notes)
        if env is None:
            rev_map[rid] = "plaintext"
        elif env.get("kid") != active_kid:
            rev_map[rid] = "rekey"
        else:
            rev_map[rid] = "encrypted"
    maps["clinical_ai_audit_reviews"] = rev_map

    gid_map: Dict[str, str] = {}
    for gid_pk, email in conn.execute(
        "SELECT id, email FROM patient_google_identities"
    ).fetchall():
        if email is None:
            gid_map[gid_pk] = "null_skip"
            continue
        env = _parse_json_envelope_dict(email)
        if env is None:
            gid_map[gid_pk] = "plaintext"
        elif env.get("kid") != active_kid:
            gid_map[gid_pk] = "rekey"
        else:
            gid_map[gid_pk] = "encrypted"
    maps["patient_google_identities"] = gid_map

    bw_map: Dict[str, str] = {}
    for bid, id_type, id_val, bidx in conn.execute(
        "SELECT id, identifier_type, identifier_value, identifier_blind_index FROM beta_access_whitelist"
    ).fetchall():
        bidx_ok = bool(bidx and ":" in str(bidx))
        bidx_active = bool(bidx and str(bidx).startswith(f"{active_bidx_kid}:"))
        if (id_type or "").lower() == "email":
            env = _parse_json_envelope_dict(id_val)
            if env is None or not bidx_ok:
                bw_map[bid] = "plaintext"
            elif env.get("kid") != active_kid or not bidx_active:
                bw_map[bid] = "rekey"
            else:
                bw_map[bid] = "encrypted"
        else:
            if not bidx_ok:
                bw_map[bid] = "plaintext"
            elif not bidx_active:
                bw_map[bid] = "rekey"
            else:
                bw_map[bid] = "encrypted"
    maps["beta_access_whitelist"] = bw_map

    return maps


def run_encryption_migration(
    db_path: Path | str,
    backup_dir: Path | str,
    *,
    rekey: bool = False,
    encrypt_backup: bool = True,
    wipe_plaintext_backup_after_success: bool = False,
    require_separate_hmac_key: bool = True,
    failure_injection_hook: Optional[Callable[[str], None]] = None,
) -> MigrationExecutionResult:
    """
    Executes controlled, idempotent, fail-closed migration of all legacy plaintext
    medical and Google identity records into AEAD AES-256-GCM + HMAC blind-index format.

    Safety guarantees:
    - Refuses protected primary database paths inside test runs via `assert_safe_migration_target`.
    - Creates pre-migration raw and encrypted `.db.enc` backups before altering schema or rows.
    - Performs schema upgrade to Alembic 0008 and atomic single-transaction data migration.
    - Never logs plaintext medical content or key material.
    - Scrubs freed SQLite pages/WAL via `PRAGMA secure_delete=ON`, `wal_checkpoint`, and `VACUUM`.
    - Fails closed if verification finds any partial plaintext, integrity mismatch, or count drift.
    """
    resolved_db = Path(db_path).resolve()
    if not resolved_db.exists():
        raise FileNotFoundError(f"Database file not found: {resolved_db}")

    assert_safe_migration_target(resolved_db)

    svc = get_active_encryption_service()
    if svc is None:
        raise EncryptionConfigurationError(
            "Cannot run encryption migration: active AES/HMAC encryption keys are not configured."
        )
    if require_separate_hmac_key and not bool(settings.blind_index_keys.strip()):
        raise EncryptionConfigurationError(
            "Cannot run encryption migration without dedicated AEGIS_BLIND_INDEX_KEYS "
            "separate from AES encryption keys."
        )

    active_kid = svc._key_provider.get_active_kid()
    active_bidx_kid = svc._get_active_blind_index_kid()

    pre_inventory = inspect_database_encryption_state(
        resolved_db,
        active_kid=active_kid,
        active_blind_index_kid=active_bidx_kid,
    )
    if not pre_inventory.sqlite_integrity_ok:
        raise EncryptionMigrationVerificationError(
            "Pre-migration SQLite PRAGMA integrity_check failed; aborting safely."
        )

    pre_snapshot = _snapshot_ownership_and_counts(resolved_db)

    resolved_backup_dir = Path(backup_dir).resolve()
    backup_path = create_sqlite_backup(
        source_db_path=resolved_db, backup_dir=resolved_backup_dir
    )
    encrypted_backup_path: Optional[Path] = None
    if encrypt_backup:
        encrypted_backup_path = create_encrypted_sqlite_backup(
            source_db_path=resolved_db, backup_dir=resolved_backup_dir, svc=svc
        )

    # Ensure Alembic schema is upgraded to revision 0008 before data migration
    alembic_bk_dir = resolved_backup_dir / ".alembic_stage_backup"
    alembic_internal_backup: Optional[Path] = None
    mig_engine = create_engine(
        f"sqlite:///{resolved_db.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    try:
        if pre_inventory.alembic_revision != TARGET_ALEMBIC_REVISION:
            alembic_internal_backup = init_db(mig_engine, backup_dir=alembic_bk_dir)

        raw_conn = sqlite3.connect(str(resolved_db))
        try:
            status_maps = _raw_table_status_maps(
                raw_conn, active_kid=active_kid, active_bidx_kid=active_bidx_kid
            )
        finally:
            raw_conn.close()

        MigSession = sessionmaker(autocommit=False, autoflush=False, bind=mig_engine)
        table_stats: Dict[str, TableMigrationStats] = {}
        prev_legacy_flag = settings.allow_plaintext_legacy_read
        settings.allow_plaintext_legacy_read = True

        try:
            with MigSession() as s:
                try:
                    # 1. anamnesis_drafts
                    newly = rekeyed = already = 0
                    drafts = s.scalars(select(AnamnesisDraft)).all()
                    for draft in drafts:
                        st = status_maps["anamnesis_drafts"].get(draft.draft_id, "plaintext")
                        if st == "plaintext":
                            flag_modified(draft, "draft_data")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(draft, "draft_data")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["anamnesis_drafts"] = TableMigrationStats(
                        "anamnesis_drafts", len(drafts), newly, rekeyed, already
                    )
                    if failure_injection_hook:
                        failure_injection_hook("after_anamnesis_drafts")

                    # 2. model_reports
                    newly = rekeyed = already = skipped = 0
                    reports = s.scalars(select(ModelReport)).all()
                    for rep in reports:
                        st = status_maps["model_reports"].get(rep.report_id, "plaintext")
                        if st == "operational":
                            skipped += 1
                        elif st == "plaintext":
                            flag_modified(rep, "content")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(rep, "content")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["model_reports"] = TableMigrationStats(
                        "model_reports", len(reports), newly, rekeyed, already, skipped
                    )
                    if failure_injection_hook:
                        failure_injection_hook("after_model_reports")

                    # 3. health_measurements
                    newly = rekeyed = already = 0
                    measurements = s.scalars(select(HealthMeasurement)).all()
                    for meas in measurements:
                        st = status_maps["health_measurements"].get(meas.id, "plaintext")
                        if st == "plaintext":
                            flag_modified(meas, "pulse")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(meas, "pulse")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["health_measurements"] = TableMigrationStats(
                        "health_measurements", len(measurements), newly, rekeyed, already
                    )
                    if failure_injection_hook:
                        failure_injection_hook("after_health_measurements")

                    # 3b. telemetry_hr_chunks + telemetry_hr_chunk_keys (AES + HMAC blind-index rotation)
                    newly = rekeyed = already = 0
                    chunks = s.scalars(select(TelemetryHrChunk)).all()
                    if chunks:
                        from app.services.telemetry_hr_codec import (
                            PLAINTEXT_BLOB_MAGIC_V1,
                            build_telemetry_chunk_aad_context,
                            compute_chunk_idem_digest,
                            decode_telemetry_hr_chunk,
                        )

                        for ch in chunks:
                            st = status_maps.get("telemetry_hr_chunks", {}).get(ch.id, "plaintext")
                            need_blob_update = st == "plaintext" or (st == "rekey" and rekey)
                            need_key_refresh = st == "plaintext" or rekey
                            if need_blob_update:
                                aad_ctx = build_telemetry_chunk_aad_context(
                                    chunk_uuid=ch.chunk_uuid,
                                    cycle_id=ch.cycle_id,
                                    patient_id=ch.patient_id,
                                )
                                raw_blob = bytes(ch.payload_blob)
                                if raw_blob.startswith(BINARY_AEAD_MAGIC_V1):
                                    gz_bytes, _old_kid = svc.decrypt_binary_blob(raw_blob, context=aad_ctx)
                                elif raw_blob.startswith(PLAINTEXT_BLOB_MAGIC_V1):
                                    gz_bytes = raw_blob[len(PLAINTEXT_BLOB_MAGIC_V1) :]
                                else:
                                    raise EncryptionFormatError("Unrecognized TelemetryHrChunk blob header during migration.")
                                new_blob, new_kid = svc.encrypt_binary_blob(gz_bytes, context=aad_ctx)
                                ch.payload_blob = new_blob
                                ch.is_encrypted = True
                                ch.encryption_kid = new_kid

                            if need_key_refresh:
                                # Recompute O(log N) blind-index keys under active_blind_index_kid
                                # so post-rotation replay & 409 conflict detection remain intact
                                # even after retiring old HMAC keys or during HMAC-only rotation.
                                decoded_samples = decode_telemetry_hr_chunk(ch, encryption_service=svc)
                                s.execute(
                                    delete(TelemetryHrChunkKey).where(
                                        TelemetryHrChunkKey.chunk_id == ch.id
                                    )
                                )
                                seen_digests: set[bytes] = set()
                                new_key_rows: List[TelemetryHrChunkKey] = []
                                for rec in decoded_samples:
                                    meta = rec.raw_metadata if isinstance(rec.raw_metadata, dict) else None
                                    if not meta:
                                        continue
                                    ik = meta.get("idempotency_key")
                                    if isinstance(ik, str) and ik.strip():
                                        digest = compute_chunk_idem_digest(
                                            cycle_id=ch.cycle_id,
                                            idempotency_key=ik.strip(),
                                            svc=svc,
                                        )
                                        if digest is not None and digest not in seen_digests:
                                            seen_digests.add(digest)
                                            new_key_rows.append(
                                                TelemetryHrChunkKey(
                                                    idem_digest=digest,
                                                    chunk_id=ch.id,
                                                )
                                            )
                                if new_key_rows:
                                    s.add_all(new_key_rows)

                            if st == "plaintext":
                                newly += 1
                            elif need_blob_update or need_key_refresh:
                                rekeyed += 1
                            else:
                                already += 1
                    table_stats["telemetry_hr_chunks"] = TableMigrationStats(
                        "telemetry_hr_chunks", len(chunks), newly, rekeyed, already
                    )

                    # 4. clinical_ai_audit_reviews
                    newly = rekeyed = already = 0
                    reviews = s.scalars(select(ClinicalAIAuditReview)).all()
                    for rev in reviews:
                        st = status_maps["clinical_ai_audit_reviews"].get(
                            rev.review_id, "plaintext"
                        )
                        if st == "null_skip":
                            already += 1
                        elif st == "plaintext":
                            flag_modified(rev, "notes")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(rev, "notes")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["clinical_ai_audit_reviews"] = TableMigrationStats(
                        "clinical_ai_audit_reviews", len(reviews), newly, rekeyed, already
                    )
                    if failure_injection_hook:
                        failure_injection_hook("after_clinical_ai_audit_reviews")

                    # 5. patient_google_identities
                    newly = rekeyed = already = 0
                    identities = s.scalars(select(PatientGoogleIdentity)).all()
                    for gid in identities:
                        st = status_maps["patient_google_identities"].get(
                            gid.id, "plaintext"
                        )
                        if st == "null_skip":
                            already += 1
                        elif st == "plaintext":
                            flag_modified(gid, "email")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(gid, "email")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["patient_google_identities"] = TableMigrationStats(
                        "patient_google_identities", len(identities), newly, rekeyed, already
                    )
                    if failure_injection_hook:
                        failure_injection_hook("after_patient_google_identities")

                    # 6. beta_access_whitelist
                    newly = rekeyed = already = 0
                    whitelist = s.scalars(select(BetaAccessWhitelist)).all()
                    for bw in whitelist:
                        st = status_maps["beta_access_whitelist"].get(bw.id, "plaintext")
                        if st == "plaintext":
                            flag_modified(bw, "identifier_value")
                            newly += 1
                        elif st == "rekey" and rekey:
                            flag_modified(bw, "identifier_value")
                            rekeyed += 1
                        else:
                            already += 1
                    table_stats["beta_access_whitelist"] = TableMigrationStats(
                        "beta_access_whitelist", len(whitelist), newly, rekeyed, already
                    )
                    if failure_injection_hook:
                        failure_injection_hook("before_commit")

                    s.commit()
                except Exception:
                    s.rollback()
                    raise
        finally:
            settings.allow_plaintext_legacy_read = prev_legacy_flag
    finally:
        mig_engine.dispose()

    # Scrub leftover plaintext pages, WAL, and freelist cells
    vacuum_completed = scrub_sqlite_storage(resolved_db)

    # Strict post-migration verification (with allow_plaintext_legacy_read=False)
    post_inventory = verify_database_fully_encrypted(
        resolved_db,
        check_orm_decryption=True,
        require_active_kid=rekey,
    )
    post_snapshot = _snapshot_ownership_and_counts(resolved_db)
    if post_snapshot["counts"] != pre_snapshot["counts"]:
        raise EncryptionMigrationVerificationError(
            "Post-migration row counts do not match pre-migration baseline."
        )
    if (
        post_snapshot["patients"] != pre_snapshot["patients"]
        or post_snapshot["cycles"] != pre_snapshot["cycles"]
        or post_snapshot["google_subs"] != pre_snapshot["google_subs"]
    ):
        raise EncryptionMigrationVerificationError(
            "Patient/Cycle/GoogleSub ownership linkage drift detected after migration."
        )

    plaintext_wiped = False
    if wipe_plaintext_backup_after_success and encrypted_backup_path is not None:
        secure_wipe_file(backup_path)
        if alembic_internal_backup is not None:
            secure_wipe_file(alembic_internal_backup)
        if alembic_bk_dir.exists() and not any(alembic_bk_dir.iterdir()):
            alembic_bk_dir.rmdir()
        plaintext_wiped = True

    return MigrationExecutionResult(
        db_path=str(resolved_db),
        backup_path=None if plaintext_wiped else str(backup_path),
        encrypted_backup_path=str(encrypted_backup_path) if encrypted_backup_path else None,
        pre_inventory=pre_inventory,
        post_inventory=post_inventory,
        table_stats=table_stats,
        vacuum_completed=vacuum_completed,
        plaintext_backup_wiped=plaintext_wiped,
    )
