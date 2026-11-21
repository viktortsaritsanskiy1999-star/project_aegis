import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import pytest
from sqlalchemy import create_engine

from app.config import (
    BACKEND_ROOT,
    CANONICAL_PRIMARY_VAULT_PATH,
    resolve_alembic_database_url,
    resolve_database_url,
    resolve_sqlite_path,
    settings,
)
from app.database import (
    _PROTECTED_PRIMARY_VAULT_PATHS,
    assert_safe_migration_target,
    get_engine_sqlite_path,
    init_db,
    is_protected_primary_vault_engine,
)
from app.services.backup_service import (
    create_sqlite_backup,
    get_sqlite_path,
    restore_sqlite_backup,
)


def _file_fingerprint(p: Path) -> tuple[int, int, str]:
    st = p.stat()
    return (
        st.st_size,
        st.st_mtime_ns,
        hashlib.sha256(p.read_bytes()).hexdigest(),
    )


def test_c3e_f_a_and_b_canonical_sqlite_path_from_backend_root_and_arbitrary_cwd(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenarios A, B, G:
    Relative SQLite URLs (e.g. 'sqlite:///./aegis_private_vault.db' or 'sqlite:///aegis_private_vault.db')
    ALWAYS resolve to `<repo>/backend/aegis_private_vault.db` (`CANONICAL_PRIMARY_VAULT_PATH`)
    regardless of whether `os.getcwd()` is:
    - `<repo>/backend` (Scenario A),
    - `<repo>` repository root (Scenario B), or
    - an arbitrary external directory.
    Never resolves to the stale root `<repo>/aegis_private_vault.db` (Scenario G).
    """
    repo_root = BACKEND_ROOT.parent.resolve()
    stale_root_db = (repo_root / "aegis_private_vault.db").resolve()
    expected_canonical = (BACKEND_ROOT / "aegis_private_vault.db").resolve()
    assert expected_canonical == CANONICAL_PRIMARY_VAULT_PATH
    assert expected_canonical != stale_root_db

    with tempfile.TemporaryDirectory() as external_dir:
        try:
            for cwd_target in (BACKEND_ROOT, repo_root, Path(external_dir)):
                monkeypatch.chdir(cwd_target)
                assert Path.cwd().resolve() == cwd_target.resolve()

                for rel_url in (
                    "sqlite:///./aegis_private_vault.db",
                    "sqlite:///aegis_private_vault.db",
                ):
                    resolved_path = resolve_sqlite_path(rel_url)
                    assert resolved_path == expected_canonical
                    assert resolved_path != stale_root_db
                    assert get_sqlite_path(rel_url) == expected_canonical

                    resolved_url = resolve_database_url(rel_url)
                    assert resolved_url == f"sqlite:///{expected_canonical.as_posix()}"

                    # Engine created from relative URL resolves to canonical path via get_engine_sqlite_path
                    rel_engine = create_engine(rel_url)
                    try:
                        eng_path = get_engine_sqlite_path(rel_engine)
                        assert eng_path == expected_canonical
                        assert is_protected_primary_vault_engine(rel_engine) is True
                    finally:
                        rel_engine.dispose()

                    # Engine created from resolve_database_url has canonical absolute path in engine.url
                    can_engine = create_engine(resolved_url)
                    try:
                        assert Path(can_engine.url.database).resolve() == expected_canonical
                        assert get_engine_sqlite_path(can_engine) == expected_canonical
                        assert is_protected_primary_vault_engine(can_engine) is True
                    finally:
                        can_engine.dispose()
        finally:
            monkeypatch.chdir(BACKEND_ROOT)


def test_c3e_f_c_alembic_url_resolution_and_migration_guard_across_cwds(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenario C & G:
    Verifies that Alembic configuration resolution (`resolve_alembic_database_url` and `alembic.ini`)
    always resolves `sqlite:///./aegis_private_vault.db` to the canonical backend DB regardless of cwd,
    and `assert_safe_migration_target` / `init_db` refuses to run migrations on the canonical or root DB
    in test mode even when invoked from repository root.
    """
    from configparser import ConfigParser

    repo_root = BACKEND_ROOT.parent.resolve()
    alembic_ini_path = BACKEND_ROOT / "alembic.ini"
    parser = ConfigParser()
    parser.read(alembic_ini_path, encoding="utf-8")
    ini_default_url = parser.get("alembic", "sqlalchemy.url")
    assert ini_default_url == "sqlite:///./aegis_private_vault.db"

    for cwd_target in (BACKEND_ROOT, repo_root):
        monkeypatch.chdir(cwd_target)
        resolved = resolve_alembic_database_url(
            configured_ini_url=ini_default_url,
            runtime_database_url="sqlite:///./aegis_private_vault.db",
        )
        assert resolved == f"sqlite:///{CANONICAL_PRIMARY_VAULT_PATH.as_posix()}"

        # Attempting init_db with a relative engine from repo_root MUST still detect
        # the canonical protected primary vault and refuse to migrate it in test context.
        rel_engine = create_engine("sqlite:///./aegis_private_vault.db")
        try:
            with pytest.raises(RuntimeError, match="protected primary database"):
                init_db(rel_engine)
        finally:
            rel_engine.dispose()

        # Explicit check: both canonical backend DB and legacy root DB are protected from test migrations
        for protected_path in (
            CANONICAL_PRIMARY_VAULT_PATH,
            (repo_root / "aegis_private_vault.db").resolve(),
        ):
            assert protected_path in _PROTECTED_PRIMARY_VAULT_PATHS
            with pytest.raises(RuntimeError, match="protected primary database"):
                assert_safe_migration_target(protected_path)


def test_c3e_f_d_backup_service_without_source_db_path_resolves_canonical_source_across_cwds(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenario D & G:
    Verifies that `BackupService` (`get_sqlite_path` / `create_sqlite_backup` / `restore_sqlite_backup`)
    when called WITHOUT `source_db_path` resolves relative `settings.database_url` against `BACKEND_ROOT`
    (never `os.getcwd()`), and copies from an isolated temporary base without touching real DBs.
    """
    repo_root = BACKEND_ROOT.parent.resolve()
    stale_root_db = (repo_root / "aegis_private_vault.db").resolve()

    # 1. Verify resolution of default relative URL from both repo_root and BACKEND_ROOT
    for cwd_target in (repo_root, BACKEND_ROOT):
        monkeypatch.chdir(cwd_target)
        monkeypatch.setattr(
            settings, "database_url", "sqlite:///./aegis_private_vault.db"
        )
        resolved_src = get_sqlite_path(settings.database_url)
        assert resolved_src == CANONICAL_PRIMARY_VAULT_PATH
        assert resolved_src != stale_root_db

    # 2. Verify end-to-end backup & restore without source_db_path/target_db_path on an isolated temp DB
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir).resolve()
        isolated_db = tmp_path / "isolated_vault.db"
        isolated_bk_dir = tmp_path / "backups"

        conn = sqlite3.connect(str(isolated_db))
        conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY, tag TEXT)")
        conn.execute("INSERT INTO sentinel (tag) VALUES ('canonical_backup_ok')")
        conn.commit()
        conn.close()

        monkeypatch.chdir(repo_root)
        monkeypatch.setattr(
            settings, "database_url", f"sqlite:///{isolated_db.as_posix()}"
        )

        # Call create_sqlite_backup WITHOUT source_db_path while cwd is repo_root
        bk_file = create_sqlite_backup(source_db_path=None, backup_dir=isolated_bk_dir)
        assert bk_file.exists()

        # Mutate isolated_db, then call restore_sqlite_backup WITHOUT target_db_path
        conn = sqlite3.connect(str(isolated_db))
        conn.execute("DELETE FROM sentinel")
        conn.commit()
        conn.close()

        restore_sqlite_backup(backup_file=bk_file, target_db_path=None)

        conn = sqlite3.connect(str(isolated_db))
        restored_tag = conn.execute("SELECT tag FROM sentinel WHERE id = 1").fetchone()[0]
        conn.close()
        assert restored_tag == "canonical_backup_ok"


def test_c3e_f_e_and_f_explicit_absolute_temp_sqlite_and_in_memory_sqlite_preserved(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenarios E & F:
    - Explicitly configured absolute temporary SQLite URL is used as-is without redirection
      to the canonical primary vault, and can run full Alembic `init_db` migrations even
      when `os.getcwd()` is repository root.
    - In-memory SQLite (`sqlite:///:memory:`) returns None for `get_sqlite_path`, stays
      unchanged in `resolve_database_url`, and initializes cleanly via `init_db`.
    """
    repo_root = BACKEND_ROOT.parent.resolve()
    monkeypatch.chdir(repo_root)

    # Scenario F: In-memory SQLite
    assert resolve_sqlite_path("sqlite:///:memory:") is None
    assert get_sqlite_path("sqlite:///:memory:") is None
    assert resolve_database_url("sqlite:///:memory:") == "sqlite:///:memory:"
    mem_engine = create_engine("sqlite:///:memory:")
    try:
        assert get_engine_sqlite_path(mem_engine) is None
        assert is_protected_primary_vault_engine(mem_engine) is False
        assert init_db(mem_engine) is None
    finally:
        mem_engine.dispose()

    # Scenario E: Explicit absolute temporary SQLite file
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_db = (Path(tmpdir) / "explicit_abs_temp.db").resolve()
        tmp_bk = (Path(tmpdir) / "backups").resolve()
        abs_url = f"sqlite:///{tmp_db.as_posix()}"

        assert resolve_sqlite_path(abs_url) == tmp_db
        assert resolve_database_url(abs_url) == abs_url
        assert resolve_alembic_database_url(abs_url, abs_url) == abs_url

        abs_engine = create_engine(
            abs_url, connect_args={"check_same_thread": False}
        )
        try:
            assert get_engine_sqlite_path(abs_engine) == tmp_db
            assert is_protected_primary_vault_engine(abs_engine) is False
            init_db(abs_engine, backup_dir=tmp_bk)
            assert tmp_db.exists()

            conn = sqlite3.connect(f"file:{tmp_db.as_posix()}?mode=ro", uri=True)
            try:
                rev = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
                assert rev == "0008_encrypted_measurements_and_blind_index"
            finally:
                conn.close()
        finally:
            abs_engine.dispose()


def test_c3e_f_h_existing_databases_remain_untouched_and_encryption_isolation_intact(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenario H:
    Confirms that both existing project SQLite files remain 100% untouched (exact size and SHA-256)
    and that AEAD encryption / AAD isolation works identically on an isolated temporary DB.
    """
    from app.security.encryption import (
        EncryptionContext,
        EncryptionDecryptionError,
        EncryptionService,
    )

    backend_db = CANONICAL_PRIMARY_VAULT_PATH
    root_db = (BACKEND_ROOT.parent / "aegis_private_vault.db").resolve()

    if backend_db.exists():
        size_b, _, sha_b = _file_fingerprint(backend_db)
        assert size_b == 352256
        assert sha_b == "4e8bae9be263340f06a842d1148a9b83bfbea30c772f5d96a8c0705fc57e3b66"

    if root_db.exists():
        size_r, _, sha_r = _file_fingerprint(root_db)
        assert size_r == 331776
        assert sha_r == "85f5a322e50b1bf5c67c24217dd2439ae2a3de494ea18f355b4b6b9c164aa733"

    test_key_hex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(settings, "data_encryption_keys", f"k1:{test_key_hex}")
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    enc_svc = EncryptionService.from_settings()
    assert enc_svc is not None
    ctx_a = EncryptionContext(
        table="model_reports",
        record_id="rep_c3ef_1",
        cycle_id="cycle_alpha",
        report_type="athena_weekly_plan",
        privacy_level="server_only",
        version=1,
    )
    ctx_b = EncryptionContext(
        table="model_reports",
        record_id="rep_c3ef_1",
        cycle_id="cycle_beta",
        report_type="athena_weekly_plan",
        privacy_level="server_only",
        version=1,
    )
    env = enc_svc.encrypt_json({"week_number": 1, "status": "active"}, context=ctx_a)
    assert enc_svc.decrypt_json(env, context=ctx_a) == {
        "week_number": 1,
        "status": "active",
    }
    with pytest.raises(EncryptionDecryptionError):
        enc_svc.decrypt_json(env, context=ctx_b)
