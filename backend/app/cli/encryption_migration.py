from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Callable, List, Optional, Sequence
from urllib.parse import unquote

from app.cli.pairing import (
    CliConfirmationAbortedError,
    CliConfigurationError,
    _require_mutation_confirmation,
)
from app.services.encryption_migration_service import (
    inspect_database_encryption_state,
    restore_encrypted_sqlite_backup,
    run_encryption_migration,
    verify_database_fully_encrypted,
)


def _resolve_sqlite_file_from_url(db_url: Optional[str]) -> Path:
    effective = (db_url or "").strip()
    if not effective:
        raise CliConfigurationError(
            "Explicit SQLite database URL (--db-url) is required. "
            "Implicit fallback to default vault DB is forbidden."
        )
    if not effective.startswith("sqlite:///") or ":memory:" in effective:
        raise CliConfigurationError(
            "Only file-based sqlite:/// database URLs are supported by encryption migration CLI."
        )
    raw_path = unquote(effective[len("sqlite:///") :])
    db_file = Path(raw_path).resolve()
    if not db_file.exists() or not db_file.is_file():
        raise CliConfigurationError(f"SQLite database file not found: '{db_file}'.")
    return db_file


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.encryption_migration",
        description="Stage 3.2C Safe Encryption Migration & Recovery CLI",
    )
    parser.add_argument(
        "--db-url",
        required=True,
        help="Explicit file sqlite:/// database URL (required; no implicit default).",
    )
    parser.add_argument(
        "--env",
        default="development",
        help="Execution environment name (development/production/testing).",
    )
    parser.add_argument(
        "--confirm-production",
        action="store_true",
        help="Required alongside interactive 'CONFIRM' before modifying production/non-test DBs.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Inspect read-only encryption coverage per table.")

    p_mig = sub.add_parser(
        "migrate",
        help="Backup, upgrade schema to 0008, encrypt/rekey rows, VACUUM, and verify.",
    )
    p_mig.add_argument(
        "--backup-dir",
        required=True,
        help="Directory for pre-migration backups.",
    )
    p_mig.add_argument(
        "--rekey",
        action="store_true",
        help="Re-encrypt existing encrypted rows & blind indexes onto active kids.",
    )
    p_mig.add_argument(
        "--encrypt-backup",
        action="store_true",
        default=True,
        help="Create AEAD-encrypted .db.enc backup (enabled by default).",
    )
    p_mig.add_argument(
        "--wipe-plaintext-backup",
        action="store_true",
        help="Securely wipe raw unencrypted .db backup after encrypted backup & verification succeed.",
    )

    p_ver = sub.add_parser(
        "verify",
        help="Fail-closed verification of 100% encryption, AAD integrity, and 0008 schema.",
    )
    p_ver.add_argument(
        "--require-active-kid",
        action="store_true",
        help="Require all encrypted envelopes and blind indexes to use active kids.",
    )

    p_res = sub.add_parser(
        "restore",
        help="Verify and restore database from a .db.enc or .db backup file.",
    )
    p_res.add_argument(
        "--backup-file",
        required=True,
        help="Path to the .db.enc or .db backup artifact.",
    )

    return parser


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout=None,
    stderr=None,
    input_fn: Callable[[str], str] = input,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = _build_parser()

    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        db_file = _resolve_sqlite_file_from_url(args.db_url)

        if args.command == "status":
            report = inspect_database_encryption_state(db_file)
            print(json.dumps(report.to_dict(), ensure_ascii=False), file=out)
            return 0

        if args.command == "verify":
            report = verify_database_fully_encrypted(
                db_file,
                check_orm_decryption=True,
                require_active_kid=bool(args.require_active_kid),
            )
            print(json.dumps(report.to_dict(), ensure_ascii=False), file=out)
            return 0

        if args.command in ("migrate", "restore"):
            _require_mutation_confirmation(
                db_url=args.db_url,
                env_name=args.env,
                confirm_production=bool(args.confirm_production),
                input_fn=input_fn,
            )

        if args.command == "migrate":
            result = run_encryption_migration(
                db_file,
                Path(args.backup_dir).resolve(),
                rekey=bool(args.rekey),
                encrypt_backup=bool(args.encrypt_backup),
                wipe_plaintext_backup_after_success=bool(args.wipe_plaintext_backup),
            )
            print(json.dumps(result.to_dict(), ensure_ascii=False), file=out)
            return 0

        if args.command == "restore":
            restore_encrypted_sqlite_backup(
                Path(args.backup_file).resolve(),
                db_file,
            )
            print(
                json.dumps(
                    {
                        "action": "restore",
                        "status": "ok",
                        "target_db": str(db_file),
                    },
                    ensure_ascii=False,
                ),
                file=out,
            )
            return 0

        raise ValueError(f"Unknown command: {args.command}")
    except (CliConfigurationError, CliConfirmationAbortedError) as exc:
        print(f"CLI Security/Config Error: {exc}", file=err)
        return 2
    except Exception as exc:
        print(f"CLI Execution Error: {exc}", file=err)
        return 1


if __name__ == "__main__":
    sys.exit(run_cli())
