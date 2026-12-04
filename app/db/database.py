"""SQLite WAL connection factory and PRAGMA user_version migration runner."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")


async def open_db(db_path: Path) -> aiosqlite.Connection:
    """Open an aiosqlite connection configured for single-process WAL durability."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA synchronous=NORMAL;")
    await db.execute("PRAGMA busy_timeout=5000;")
    await db.execute("PRAGMA foreign_keys=ON;")
    return db


def _discover_migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    """Return sorted (version, path) pairs for NNN_*.sql migration files."""
    migrations: list[tuple[int, Path]] = []
    for file_path in sorted(migrations_dir.iterdir()):
        if not file_path.is_file():
            continue
        match = _MIGRATION_FILE_RE.match(file_path.name)
        if match:
            migrations.append((int(match.group(1)), file_path))
    migrations.sort(key=lambda item: item[0])
    return migrations


async def _backup_database(db: aiosqlite.Connection, db_path: Path, backup_dir: Path) -> Path:
    """Create an online SQLite backup before applying forward migrations."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backup_dir / f"{db_path.stem}_pre_migration_{stamp}.db"
    async with aiosqlite.connect(backup_path) as backup_conn:
        await db.backup(backup_conn)
    return backup_path


async def run_migrations(
    db: aiosqlite.Connection,
    db_path: Path,
    migrations_dir: Path = DEFAULT_MIGRATIONS_DIR,
    backup_dir: Path | None = None,
) -> int:
    """Apply pending forward-only SQL migrations tracked by PRAGMA user_version."""
    cursor = await db.execute("PRAGMA user_version;")
    row = await cursor.fetchone()
    current_version = int(row[0]) if row else 0

    pending = [
        (version, path)
        for version, path in _discover_migrations(migrations_dir)
        if version > current_version
    ]
    if not pending:
        return current_version

    if backup_dir is not None and current_version > 0 and db_path.exists():
        await _backup_database(db, db_path, backup_dir)

    for version, sql_path in pending:
        sql_script = sql_path.read_text(encoding="utf-8")
        await db.executescript(sql_script)
        await db.execute(f"PRAGMA user_version = {version};")
        await db.commit()
        current_version = version

    return current_version
