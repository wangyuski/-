"""Simple idempotent SQL migration runner backed by schema_migrations."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from app.config import REPO_ROOT, get_settings

MIGRATIONS_DIR = REPO_ROOT / "db" / "migrations"
MIGRATION_LOCK_KEY = 77202602


def normalize_libpq_url(database_url: str) -> str:
    """Convert SQLAlchemy psycopg URL back to standard libpq postgresql:// URL."""
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url[len("postgresql+psycopg://") :]
    return database_url


def list_migration_files(migrations_dir: Path = MIGRATIONS_DIR) -> list[Path]:
    """Return sorted migration SQL files from migrations_dir."""
    if not migrations_dir.is_dir():
        raise FileNotFoundError(f"迁移目录不存在: {migrations_dir}")
    return sorted(migrations_dir.glob("*.sql"), key=lambda path: path.name)


def run_migrations(
    database_url: str | None = None,
    migrations_dir: Path = MIGRATIONS_DIR,
) -> list[str]:
    """Apply all pending SQL migration files in lexicographical order.

    Returns the list of migration filenames applied during this run.
    """
    target_url = normalize_libpq_url(database_url or get_settings().database_url)
    migration_files = list_migration_files(migrations_dir)
    applied_now: list[str] = []

    with psycopg.connect(target_url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                  filename   text PRIMARY KEY,
                  applied_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            rows = conn.execute("SELECT filename FROM schema_migrations").fetchall()
            already_applied = {row[0] for row in rows}

            for path in migration_files:
                if path.name in already_applied:
                    continue
                sql_text = path.read_text(encoding="utf-8")
                try:
                    if sql_text.strip():
                        conn.execute(sql_text)
                    conn.execute(
                        "INSERT INTO schema_migrations (filename) VALUES (%s)",
                        (path.name,),
                    )
                except Exception:
                    if conn.info.transaction_status != TransactionStatus.IDLE:
                        conn.execute("ROLLBACK")
                    raise
                applied_now.append(path.name)
        finally:
            if conn.info.transaction_status != TransactionStatus.IDLE:
                conn.execute("ROLLBACK")
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))

    return applied_now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行数据库 SQL 迁移脚本")
    parser.add_argument(
        "--database-url",
        default=None,
        help="覆盖环境变量中的 DATABASE_URL",
    )
    args = parser.parse_args(argv)

    try:
        applied = run_migrations(database_url=args.database_url)
    except Exception as exc:
        print(f"迁移失败: {exc}", file=sys.stderr)
        return 1

    if applied:
        for name in applied:
            print(f"已执行迁移: {name}")
    else:
        print("数据库迁移已是最新，无需变更。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
