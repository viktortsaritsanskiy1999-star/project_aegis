import os
import sys
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# Append app directory to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import (
    resolve_alembic_database_url,
    resolve_sqlite_path,
    settings,
)
from app.database import assert_safe_migration_target
from app.models import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Canonicalize sqlalchemy.url so relative SQLite paths resolve relative to BACKEND_ROOT
_resolved_alembic_url = resolve_alembic_database_url(
    config.get_main_option("sqlalchemy.url"),
    settings.database_url,
)
config.set_main_option("sqlalchemy.url", _resolved_alembic_url.replace("%", "%%"))

# Interpret the config file for Python logging only when invoked via Alembic CLI
# (skip clobbering host root handlers when run programmatically inside FastAPI/pytest,
# and never disable pre-existing application/audit/security loggers).
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = resolve_alembic_database_url(
        config.get_main_option("sqlalchemy.url"),
        settings.database_url,
    )
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    target_url = resolve_alembic_database_url(
        config.get_main_option("sqlalchemy.url"),
        settings.database_url,
    )
    assert_safe_migration_target(resolve_sqlite_path(target_url))
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = target_url

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,  # Crucial for SQLite schema alterations
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
