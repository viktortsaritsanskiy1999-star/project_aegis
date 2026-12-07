import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import Optional
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.config import (
    BACKEND_ROOT,
    CANONICAL_PRIMARY_VAULT_PATH,
    Settings,
    resolve_alembic_database_url,
    resolve_database_url,
    resolve_sqlite_path,
    settings,
)
from app.database import (
    _PROTECTED_PRIMARY_VAULT_PATHS,
    assert_safe_migration_target,
    assert_safe_sqlite_connection_target,
    get_engine_sqlite_path,
    init_db,
    is_protected_primary_vault_engine,
    is_test_execution_context,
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
                assert rev == "0010_telemetry_hr_chunks_and_indexes"
            finally:
                conn.close()
        finally:
            abs_engine.dispose()


def test_c3e_f_h_existing_databases_remain_untouched_and_encryption_isolation_intact(
    monkeypatch: pytest.MonkeyPatch,
    session_start_protected_db_snapshots: dict[Path, Optional[tuple[int, int, str]]],
):
    """
    Scenario H:
    Confirms that all protected primary SQLite databases remain 100% untouched relative to
    the read-only snapshot captured before the start of the pytest session (exact size,
    mtime_ns, and SHA-256), pass strictly read-only PRAGMA integrity_check &
    PRAGMA foreign_key_check without altering file fingerprints, and that AEAD encryption /
    AAD isolation remains intact.
    """
    from app.security.encryption import (
        EncryptionContext,
        EncryptionDecryptionError,
        EncryptionService,
    )

    assert set(session_start_protected_db_snapshots.keys()) == set(
        _PROTECTED_PRIMARY_VAULT_PATHS
    )

    for db_path, initial_fp in session_start_protected_db_snapshots.items():
        if initial_fp is None:
            assert not db_path.exists(), (
                f"Protected DB '{db_path}' was unexpectedly created during pytest session"
            )
            continue

        assert db_path.exists(), (
            f"Protected DB '{db_path}' was unexpectedly removed during pytest session"
        )
        assert _file_fingerprint(db_path) == initial_fp, (
            f"Protected DB '{db_path}' changed since pytest session start"
        )

        # Strictly read-only SQLite health inspection (never creates WAL/SHM or mutates mtime)
        ro_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            assert ro_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert ro_conn.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            ro_conn.close()

        assert _file_fingerprint(db_path) == initial_fp, (
            f"Read-only PRAGMA check altered fingerprint of '{db_path}'"
        )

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


def test_c3e_f_i_settings_fail_closed_on_misconfigured_empty_and_conflicting_db_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """
    Negative configuration tests for fail-closed SQLite isolation in `Settings`:
    1. Misnamed `DATABASE_URL` without `AEGIS_DATABASE_URL` MUST raise ValidationError.
    2. Empty / whitespace `AEGIS_DATABASE_URL` MUST raise ValidationError.
    3. Conflicting `DATABASE_URL` and `AEGIS_DATABASE_URL` MUST raise ValidationError.
    4. Isolated env labels (`mock`, `e2e`, `testing`) or `AEGIS_FORBID_PRIMARY_VAULT=1`
       without an explicit isolated DB path MUST refuse canonical/protected primary vaults.
    5. Normal `development` and `production` startup without `DATABASE_URL` or
       `AEGIS_FORBID_PRIMARY_VAULT` continues to resolve cleanly to the canonical primary vault.
    """
    isolated_a = (tmp_path / "isolated_a.db").resolve()
    isolated_b = (tmp_path / "isolated_b.db").resolve()
    url_a = f"sqlite:///{isolated_a.as_posix()}"
    url_b = f"sqlite:///{isolated_b.as_posix()}"

    # 1. Misnamed DATABASE_URL without AEGIS_DATABASE_URL -> fail closed
    monkeypatch.setenv("AEGIS_ENV", "development")
    monkeypatch.delenv("AEGIS_FORBID_PRIMARY_VAULT", raising=False)
    monkeypatch.delenv("AEGIS_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", url_a)
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=None)

    # 2. Empty / whitespace AEGIS_DATABASE_URL -> fail closed
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AEGIS_DATABASE_URL", "   ")
    with pytest.raises(ValidationError, match="AEGIS_DATABASE_URL"):
        Settings(_env_file=None)

    # 3. Conflicting DATABASE_URL and AEGIS_DATABASE_URL -> fail closed
    monkeypatch.setenv("DATABASE_URL", url_a)
    monkeypatch.setenv("AEGIS_DATABASE_URL", url_b)
    with pytest.raises(ValidationError, match="Conflicting"):
        Settings(_env_file=None)

    # 4a. AEGIS_ENV=mock without explicit isolated DB -> default resolves to canonical vault -> fail closed
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AEGIS_DATABASE_URL", raising=False)
    monkeypatch.delenv("AEGIS_FORBID_PRIMARY_VAULT", raising=False)
    for isolated_label in ("mock", "e2e", "testing"):
        monkeypatch.setenv("AEGIS_ENV", isolated_label)
        with pytest.raises(ValidationError, match="protected primary vault"):
            Settings(_env_file=None)

    # 4b. AEGIS_FORBID_PRIMARY_VAULT=1 with default or explicit protected primary vault -> fail closed
    monkeypatch.setenv("AEGIS_ENV", "development")
    monkeypatch.setenv("AEGIS_FORBID_PRIMARY_VAULT", "1")
    monkeypatch.delenv("AEGIS_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="protected primary vault"):
        Settings(_env_file=None)

    for protected_path in _PROTECTED_PRIMARY_VAULT_PATHS:
        monkeypatch.setenv("AEGIS_DATABASE_URL", f"sqlite:///{protected_path.as_posix()}")
        with pytest.raises(ValidationError, match="protected primary vault"):
            Settings(_env_file=None)

    # 4c. Valid isolated mock configuration with AEGIS_FORBID_PRIMARY_VAULT=1 -> succeeds
    monkeypatch.setenv("AEGIS_ENV", "mock")
    monkeypatch.setenv("AEGIS_FORBID_PRIMARY_VAULT", "1")
    monkeypatch.setenv("AEGIS_DATABASE_URL", url_a)
    mock_cfg = Settings(_env_file=None)
    assert resolve_sqlite_path(mock_cfg.database_url) == isolated_a
    assert mock_cfg.forbid_primary_vault is True

    # 5. Normal dev & production startup without misconfigured env vars -> no regression
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AEGIS_DATABASE_URL", raising=False)
    monkeypatch.delenv("AEGIS_FORBID_PRIMARY_VAULT", raising=False)
    for normal_env in ("development", "production"):
        monkeypatch.setenv("AEGIS_ENV", normal_env)
        normal_cfg = Settings(_env_file=None)
        assert normal_cfg.resolved_database_url == f"sqlite:///{CANONICAL_PRIMARY_VAULT_PATH.as_posix()}"
        assert normal_cfg.forbid_primary_vault is False


def test_c3e_f_j_direct_sqlite_connect_and_session_blocked_on_protected_primary_dbs(
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Negative connect-level tests:
    1. Direct SQLAlchemy `engine.connect()` and `Session()` against ANY protected primary
       database (absolute URL, relative URL, and custom sqlite3 creator) MUST fail closed
       with RuntimeError without mutating or touching protected DB files.
    2. Standalone non-pytest subprocess with `AEGIS_FORBID_PRIMARY_VAULT=1` or `AEGIS_ENV=mock`
       also fails closed at import/connect time, while normal `development`/`production`
       startup without isolation flags has `is_test_execution_context() == False`.
    """
    pre_fingerprints = {
        p: _file_fingerprint(p) if p.exists() else None
        for p in _PROTECTED_PRIMARY_VAULT_PATHS
    }

    assert is_test_execution_context() is True

    # 1. Direct engine.connect() and Session() blocked for every protected primary DB
    for protected_path in _PROTECTED_PRIMARY_VAULT_PATHS:
        with pytest.raises(RuntimeError, match="protected primary database"):
            assert_safe_sqlite_connection_target(protected_path)

        direct_engine = create_engine(
            f"sqlite:///{protected_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        try:
            with pytest.raises(RuntimeError, match="protected primary database"):
                with direct_engine.connect() as conn:
                    conn.execute(text("SELECT 1"))

            direct_session = sessionmaker(bind=direct_engine)()
            try:
                with pytest.raises(RuntimeError, match="protected primary database"):
                    direct_session.execute(text("SELECT 1"))
            finally:
                direct_session.close()
        finally:
            direct_engine.dispose()

    # 2. Relative URL direct connect blocked from both BACKEND_ROOT and repo root
    repo_root = BACKEND_ROOT.parent.resolve()
    try:
        for cwd_target in (BACKEND_ROOT, repo_root):
            monkeypatch.chdir(cwd_target)
            rel_engine = create_engine("sqlite:///./aegis_private_vault.db")
            try:
                with pytest.raises(RuntimeError, match="protected primary database"):
                    with rel_engine.connect() as conn:
                        conn.execute(text("SELECT 1"))
            finally:
                rel_engine.dispose()
    finally:
        monkeypatch.chdir(BACKEND_ROOT)

    # 3. Defense-in-depth connect listener blocks even custom creator bypassing do_connect cargs
    if CANONICAL_PRIMARY_VAULT_PATH.exists():
        creator_engine = create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(
                f"file:{CANONICAL_PRIMARY_VAULT_PATH.as_posix()}?mode=ro",
                uri=True,
                check_same_thread=False,
            ),
        )
        try:
            with pytest.raises(RuntimeError, match="protected primary database"):
                with creator_engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
        finally:
            creator_engine.dispose()

    # 4. Non-pytest subprocess checks (clean Python interpreter without pytest in sys.modules)
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PYTEST_CURRENT_TEST",
            "DATABASE_URL",
            "AEGIS_DATABASE_URL",
            "AEGIS_ENV",
            "AEGIS_FORBID_PRIMARY_VAULT",
        }
    }

    # 4a. Non-pytest standalone script with DATABASE_URL (missing AEGIS_DATABASE_URL) fails closed on import
    misnamed_env = dict(clean_env)
    misnamed_env["AEGIS_ENV"] = "development"
    misnamed_env["DATABASE_URL"] = "sqlite:///C:/temp/should_not_silently_fallback.db"
    res_misnamed = subprocess.run(
        [sys.executable, "-c", "import app.config"],
        cwd=str(BACKEND_ROOT),
        env=misnamed_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_misnamed.returncode != 0
    assert "DATABASE_URL" in res_misnamed.stderr

    # 4b. Non-pytest standalone script with AEGIS_FORBID_PRIMARY_VAULT=1 and direct connect to canonical DB fails closed
    forbid_env = dict(clean_env)
    forbid_env["AEGIS_ENV"] = "development"
    forbid_env["AEGIS_FORBID_PRIMARY_VAULT"] = "1"
    forbid_env["AEGIS_DATABASE_URL"] = "sqlite:///:memory:"
    probe_code = (
        "from sqlalchemy import create_engine, text; "
        "from app.config import CANONICAL_PRIMARY_VAULT_PATH; "
        "import app.database; "
        "e = create_engine(f'sqlite:///{CANONICAL_PRIMARY_VAULT_PATH.as_posix()}'); "
        "conn = e.connect(); conn.execute(text('SELECT 1'))"
    )
    res_forbid = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(BACKEND_ROOT),
        env=forbid_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_forbid.returncode != 0
    assert "protected primary database" in res_forbid.stderr

    # 4c. Non-pytest normal development & production startup -> succeeds with is_test_execution_context() == False
    for normal_env_name in ("development", "production"):
        normal_env = dict(clean_env)
        normal_env["AEGIS_ENV"] = normal_env_name
        check_code = (
            "from app.config import CANONICAL_PRIMARY_VAULT_PATH, settings; "
            "from app.database import is_test_execution_context; "
            "assert not is_test_execution_context(), 'must be False in normal dev/prod'; "
            "assert settings.resolved_database_url == f'sqlite:///{CANONICAL_PRIMARY_VAULT_PATH.as_posix()}'"
        )
        res_normal = subprocess.run(
            [sys.executable, "-c", check_code],
            cwd=str(BACKEND_ROOT),
            env=normal_env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert res_normal.returncode == 0, res_normal.stderr

    # Confirm zero mutation of any protected primary DB after all negative attempts
    for p, before_fp in pre_fingerprints.items():
        if before_fp is None:
            assert not p.exists()
        else:
            assert _file_fingerprint(p) == before_fp


def test_c3e_f_k_mock_and_e2e_harnesses_enforce_isolated_db_and_forbid_primary_vault():
    """
    Verifies that tracked standalone mock/E2E server harnesses configure both an explicit
    isolated `AEGIS_DATABASE_URL` and `AEGIS_FORBID_PRIMARY_VAULT = "1"` BEFORE importing
    any `app.*` module.
    """
    harness_files = (
        BACKEND_ROOT / "tests" / "live_smoke_servers" / "neo_backend_e2e_server.py",
        BACKEND_ROOT / "tests" / "live_smoke_servers" / "stage1_live_local_server.py",
    )
    for harness_path in harness_files:
        src = harness_path.read_text(encoding="utf-8")
        idx_forbid = src.find('os.environ["AEGIS_FORBID_PRIMARY_VAULT"] = "1"')
        idx_db_url = src.find('os.environ["AEGIS_DATABASE_URL"]')
        idx_app_import = src.find("from app.")
        assert idx_forbid != -1, f"{harness_path.name} must set AEGIS_FORBID_PRIMARY_VAULT=1"
        assert idx_db_url != -1, f"{harness_path.name} must set explicit AEGIS_DATABASE_URL"
        assert idx_app_import != -1
        assert idx_forbid < idx_app_import, (
            f"{harness_path.name} must set AEGIS_FORBID_PRIMARY_VAULT before importing app.*"
        )
        assert idx_db_url < idx_app_import, (
            f"{harness_path.name} must set AEGIS_DATABASE_URL before importing app.*"
        )
