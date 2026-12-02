"""Migrate data from SQLite to PostgreSQL."""

import asyncio
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

sys.path.append(str(Path(__file__).resolve().parent.parent))
from app.config import get_settings


async def migrate() -> None:
    settings = get_settings()
    sqlite_path = Path(settings.database_url.replace("postgresql://", "").split("@")[1].split("/")[1]) if "postgresql" not in settings.database_url else Path("shortener.db")

    # Try to find SQLite file
    if not sqlite_path.exists():
        sqlite_path = Path(__file__).resolve().parent.parent / "backend" / "shortener.db"
    if not sqlite_path.exists():
        sqlite_path = Path("/data/shortener.db")

    if not sqlite_path.exists():
        print(f"SQLite database not found at {sqlite_path}")
        return

    print(f"Reading from SQLite: {sqlite_path}")

    # Read from SQLite
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT code, url, clicks, created_at FROM links").fetchall()
    conn.close()

    print(f"Found {len(rows)} links to migrate")

    if not rows:
        print("No data to migrate")
        return

    # Connect to PostgreSQL
    pg_pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=5)

    async with pg_pool.acquire() as pg_conn:
        async with pg_conn.transaction():
            for row in rows:
                # asyncpg needs a datetime for TIMESTAMPTZ, not SQLite's string.
                ts = row["created_at"]
                if isinstance(ts, str):
                    ts = datetime.fromisoformat(ts)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                await pg_conn.execute(
                    "INSERT INTO links (code, url, clicks, created_at) VALUES ($1, $2, $3, $4) ON CONFLICT (code) DO NOTHING",
                    row["code"],
                    row["url"],
                    row["clicks"],
                    ts,
                )

    await pg_pool.close()
    print("Migration complete")


if __name__ == "__main__":
    asyncio.run(migrate())