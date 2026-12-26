import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CatalogueDB:
    """Persistent, crash-safe SQLite store for historical media cataloguing."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS media_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    media_message_id INTEGER NOT NULL,
                    file_unique_id TEXT,
                    file_name TEXT,
                    media_type TEXT NOT NULL,
                    post_text TEXT,
                    posted_at TEXT,
                    source_message_id INTEGER,
                    source_url TEXT,
                    link_match_method TEXT DEFAULT 'unlinked',
                    split_group_id TEXT,
                    metadata_status TEXT NOT NULL DEFAULT 'pending',
                    metadata_json TEXT,
                    category TEXT,
                    category_confidence REAL,
                    local_path TEXT,
                    sync_status TEXT NOT NULL DEFAULT 'discovered',
                    error_message TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(chat_id, media_message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_media_chat_meta
                    ON media_items(chat_id, metadata_status);
                CREATE INDEX IF NOT EXISTS idx_media_chat_sync
                    ON media_items(chat_id, sync_status);
                CREATE INDEX IF NOT EXISTS idx_media_source_url
                    ON media_items(source_url);

                CREATE TABLE IF NOT EXISTS catalogue_runs (
                    run_id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    last_message_id INTEGER,
                    status TEXT NOT NULL,
                    scanned_count INTEGER DEFAULT 0,
                    linked_count INTEGER DEFAULT 0,
                    enriched_count INTEGER DEFAULT 0,
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )

    def upsert_media_item(self, item: dict[str, Any]) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_items (
                    chat_id, media_message_id, file_unique_id, file_name,
                    media_type, post_text, posted_at, source_message_id,
                    source_url, link_match_method, split_group_id,
                    metadata_status, metadata_json, sync_status, updated_at
                ) VALUES (
                    :chat_id, :media_message_id, :file_unique_id, :file_name,
                    :media_type, :post_text, :posted_at, :source_message_id,
                    :source_url, :link_match_method, :split_group_id,
                    :metadata_status, :metadata_json, :sync_status, :updated_at
                )
                ON CONFLICT(chat_id, media_message_id) DO UPDATE SET
                    file_unique_id = COALESCE(excluded.file_unique_id, media_items.file_unique_id),
                    file_name = COALESCE(excluded.file_name, media_items.file_name),
                    post_text = COALESCE(excluded.post_text, media_items.post_text),
                    source_message_id = COALESCE(excluded.source_message_id, media_items.source_message_id),
                    source_url = COALESCE(excluded.source_url, media_items.source_url),
                    link_match_method = CASE
                        WHEN excluded.source_url IS NOT NULL THEN excluded.link_match_method
                        ELSE media_items.link_match_method
                    END,
                    split_group_id = COALESCE(excluded.split_group_id, media_items.split_group_id),
                    updated_at = excluded.updated_at
                """,
                {
                    "chat_id": item["chat_id"],
                    "media_message_id": item["media_message_id"],
                    "file_unique_id": item.get("file_unique_id"),
                    "file_name": item.get("file_name"),
                    "media_type": item.get("media_type", "video"),
                    "post_text": item.get("post_text"),
                    "posted_at": item.get("posted_at"),
                    "source_message_id": item.get("source_message_id"),
                    "source_url": item.get("source_url"),
                    "link_match_method": item.get("link_match_method", "unlinked"),
                    "split_group_id": item.get("split_group_id"),
                    "metadata_status": item.get("metadata_status", "pending" if item.get("source_url") else "unavailable"),
                    "metadata_json": json.dumps(item["metadata"]) if isinstance(item.get("metadata"), dict) else item.get("metadata_json"),
                    "sync_status": item.get("sync_status", "discovered"),
                    "updated_at": now,
                },
            )

    def get_pending_metadata_items(self, chat_id: int, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM media_items
                WHERE chat_id = ? AND source_url IS NOT NULL AND metadata_status IN ('pending', 'failed')
                ORDER BY media_message_id ASC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_metadata_by_url(
        self,
        chat_id: int,
        source_url: str,
        status: str,
        metadata: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> int:
        now = _utc_now()
        meta_str = json.dumps(metadata) if metadata is not None else None
        sync_status = "catalogued" if status in ("fetched", "unavailable") else "discovered"
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE media_items
                SET metadata_status = ?,
                    metadata_json = COALESCE(?, metadata_json),
                    sync_status = CASE WHEN sync_status = 'discovered' THEN ? ELSE sync_status END,
                    error_message = ?,
                    updated_at = ?
                WHERE chat_id = ? AND source_url = ?
                """,
                (status, meta_str, sync_status, error, now, chat_id, source_url),
            )
            return cur.rowcount

    def get_uncategorized_items(self, chat_id: int, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM media_items
                WHERE chat_id = ? AND category IS NULL
                ORDER BY media_message_id ASC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_category(self, item_id: int, category: str, confidence: float) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET category = ?, category_confidence = ?, updated_at = ?
                WHERE id = ?
                """,
                (category, confidence, _utc_now(), item_id),
            )

    def update_sync_status(
        self,
        item_id: int,
        status: str,
        local_path: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE media_items
                SET sync_status = ?,
                    local_path = COALESCE(?, local_path),
                    error_message = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (status, local_path, error, _utc_now(), item_id),
            )

    def save_run_checkpoint(
        self,
        run_id: str,
        chat_id: int,
        last_message_id: int | None,
        status: str,
        scanned_count: int = 0,
        linked_count: int = 0,
        enriched_count: int = 0,
        finished: bool = False,
    ) -> None:
        now = _utc_now()
        finished_at = now if finished else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO catalogue_runs (
                    run_id, chat_id, last_message_id, status,
                    scanned_count, linked_count, enriched_count, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    last_message_id = COALESCE(excluded.last_message_id, catalogue_runs.last_message_id),
                    status = excluded.status,
                    scanned_count = excluded.scanned_count,
                    linked_count = excluded.linked_count,
                    enriched_count = excluded.enriched_count,
                    finished_at = COALESCE(excluded.finished_at, catalogue_runs.finished_at)
                """,
                (
                    run_id,
                    chat_id,
                    last_message_id,
                    status,
                    scanned_count,
                    linked_count,
                    enriched_count,
                    now,
                    finished_at,
                ),
            )

    def get_latest_run(self, chat_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM catalogue_runs
                WHERE chat_id = ?
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (chat_id,),
            ).fetchone()
            return dict(row) if row else None

    def clear_checkpoint(self, chat_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM catalogue_runs WHERE chat_id = ?", (chat_id,))

    def get_summary_stats(self, chat_id: int) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN source_url IS NOT NULL THEN 1 ELSE 0 END) AS linked,
                    SUM(CASE WHEN source_url IS NULL THEN 1 ELSE 0 END) AS unlinked,
                    SUM(CASE WHEN metadata_status = 'fetched' THEN 1 ELSE 0 END) AS enriched,
                    SUM(CASE WHEN metadata_status = 'unavailable' THEN 1 ELSE 0 END) AS unavailable,
                    SUM(CASE WHEN category IS NOT NULL THEN 1 ELSE 0 END) AS categorized,
                    SUM(CASE WHEN sync_status = 'sorted' THEN 1 ELSE 0 END) AS sorted
                FROM media_items
                WHERE chat_id = ?
                """,
                (chat_id,),
            ).fetchone()
            return {k: int(row[k] or 0) for k in row.keys()}
