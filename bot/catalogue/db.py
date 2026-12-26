import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.catalogue.facets import extract_metadata_facets, extract_post_facets, merge_facets


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CatalogueDB:
    """Persistent, crash-safe SQLite store for historical and go-forward media cataloguing."""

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
                    request_text TEXT,
                    request_intent TEXT,
                    link_match_method TEXT DEFAULT 'unlinked',
                    split_group_id TEXT,
                    metadata_status TEXT NOT NULL DEFAULT 'pending',
                    metadata_json TEXT,
                    raw_metadata_json TEXT,
                    vision_description TEXT,
                    tags_json TEXT,
                    age_limit INTEGER,
                    extractor TEXT,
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

                CREATE TABLE IF NOT EXISTS media_tags (
                    media_item_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'post',
                    PRIMARY KEY (media_item_id, tag),
                    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_media_tags_tag
                    ON media_tags(tag);

                CREATE TABLE IF NOT EXISTS media_vision_analyses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_item_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    frame_count INTEGER NOT NULL,
                    description TEXT,
                    tags_json TEXT,
                    raw_response TEXT,
                    analyzed_at TEXT NOT NULL,
                    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_media_vision_item
                    ON media_vision_analyses(media_item_id);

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
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(media_items)").fetchall()
            }
            for col_def in (
                ("tags_json", "TEXT"),
                ("age_limit", "INTEGER"),
                ("extractor", "TEXT"),
                ("request_text", "TEXT"),
                ("request_intent", "TEXT"),
                ("raw_metadata_json", "TEXT"),
                ("vision_description", "TEXT"),
            ):
                if col_def[0] not in existing_cols:
                    conn.execute(f"ALTER TABLE media_items ADD COLUMN {col_def[0]} {col_def[1]}")

    def _sync_media_tags(
        self,
        conn: sqlite3.Connection,
        item_id: int,
        tags: list[str],
        source: str,
    ) -> None:
        if not tags:
            return
        conn.executemany(
            """
            INSERT OR IGNORE INTO media_tags (media_item_id, tag, source)
            VALUES (?, ?, ?)
            """,
            [(item_id, t, source) for t in tags],
        )

    def upsert_media_item(self, item: dict[str, Any]) -> None:
        now = _utc_now()
        post_tags = extract_post_facets(item.get("post_text"))
        req_tags = extract_post_facets(item.get("request_text"))
        meta_dict = item.get("metadata") if isinstance(item.get("metadata"), dict) else None
        meta_tags, meta_age, meta_extractor = extract_metadata_facets(meta_dict)

        explicit_tags = item.get("tags") or []
        merged_tags = merge_facets(post_tags, req_tags, meta_tags, explicit_tags)
        tags_json = json.dumps(merged_tags) if merged_tags else None

        raw_meta = item.get("raw_metadata")
        raw_meta_json = (
            json.dumps(raw_meta, default=str)
            if isinstance(raw_meta, dict)
            else item.get("raw_metadata_json")
        )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_items (
                    chat_id, media_message_id, file_unique_id, file_name,
                    media_type, post_text, posted_at, source_message_id,
                    source_url, request_text, request_intent,
                    link_match_method, split_group_id,
                    metadata_status, metadata_json, raw_metadata_json,
                    tags_json, age_limit, extractor, local_path,
                    sync_status, updated_at
                ) VALUES (
                    :chat_id, :media_message_id, :file_unique_id, :file_name,
                    :media_type, :post_text, :posted_at, :source_message_id,
                    :source_url, :request_text, :request_intent,
                    :link_match_method, :split_group_id,
                    :metadata_status, :metadata_json, :raw_metadata_json,
                    :tags_json, :age_limit, :extractor, :local_path,
                    :sync_status, :updated_at
                )
                ON CONFLICT(chat_id, media_message_id) DO UPDATE SET
                    file_unique_id = COALESCE(excluded.file_unique_id, media_items.file_unique_id),
                    file_name = COALESCE(excluded.file_name, media_items.file_name),
                    post_text = COALESCE(excluded.post_text, media_items.post_text),
                    source_message_id = COALESCE(excluded.source_message_id, media_items.source_message_id),
                    source_url = COALESCE(excluded.source_url, media_items.source_url),
                    request_text = COALESCE(excluded.request_text, media_items.request_text),
                    request_intent = COALESCE(excluded.request_intent, media_items.request_intent),
                    link_match_method = CASE
                        WHEN excluded.source_url IS NOT NULL THEN excluded.link_match_method
                        ELSE media_items.link_match_method
                    END,
                    split_group_id = COALESCE(excluded.split_group_id, media_items.split_group_id),
                    metadata_status = COALESCE(excluded.metadata_status, media_items.metadata_status),
                    metadata_json = COALESCE(excluded.metadata_json, media_items.metadata_json),
                    raw_metadata_json = COALESCE(excluded.raw_metadata_json, media_items.raw_metadata_json),
                    tags_json = COALESCE(excluded.tags_json, media_items.tags_json),
                    age_limit = COALESCE(excluded.age_limit, media_items.age_limit),
                    extractor = COALESCE(excluded.extractor, media_items.extractor),
                    local_path = COALESCE(excluded.local_path, media_items.local_path),
                    updated_at = excluded.updated_at
                """,
                {
                    "chat_id": item["chat_id"],
                    "media_message_id": item["media_message_id"],
                    "file_unique_id": item.get("file_unique_id"),
                    "file_name": item.get("file_name"),
                    "media_type": item.get("media_type", "video"),
                    "post_text": item.get("post_text"),
                    "posted_at": item.get("posted_at") or now,
                    "source_message_id": item.get("source_message_id"),
                    "source_url": item.get("source_url"),
                    "request_text": item.get("request_text"),
                    "request_intent": item.get("request_intent"),
                    "link_match_method": item.get("link_match_method", "unlinked"),
                    "split_group_id": item.get("split_group_id"),
                    "metadata_status": item.get("metadata_status", "pending" if item.get("source_url") else "unavailable"),
                    "metadata_json": json.dumps(meta_dict, default=str) if meta_dict is not None else item.get("metadata_json"),
                    "raw_metadata_json": raw_meta_json,
                    "tags_json": tags_json,
                    "age_limit": item.get("age_limit") if item.get("age_limit") is not None else meta_age,
                    "extractor": item.get("extractor") or meta_extractor,
                    "local_path": item.get("local_path"),
                    "sync_status": item.get("sync_status", "discovered"),
                    "updated_at": now,
                },
            )
            if merged_tags:
                row = conn.execute(
                    "SELECT id FROM media_items WHERE chat_id = ? AND media_message_id = ?",
                    (item["chat_id"], item["media_message_id"]),
                ).fetchone()
                if row:
                    self._sync_media_tags(conn, row["id"], merge_facets(post_tags, req_tags, explicit_tags), "post")
                    self._sync_media_tags(conn, row["id"], meta_tags, "metadata")

    def get_item_by_message(self, chat_id: int, media_message_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_items WHERE chat_id = ? AND media_message_id = ?",
                (chat_id, media_message_id),
            ).fetchone()
            return dict(row) if row else None

    def save_vision_analysis(
        self,
        media_item_id: int,
        model: str,
        frame_count: int,
        description: str,
        tags: list[str],
        raw_response: str | None = None,
    ) -> None:
        now = _utc_now()
        clean_tags = merge_facets(tags)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_vision_analyses (
                    media_item_id, model, frame_count, description,
                    tags_json, raw_response, analyzed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_item_id,
                    model,
                    int(frame_count),
                    description,
                    json.dumps(clean_tags) if clean_tags else None,
                    raw_response,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT tags_json FROM media_items WHERE id = ?",
                (media_item_id,),
            ).fetchone()
            existing = []
            if row and row["tags_json"]:
                try:
                    existing = json.loads(row["tags_json"])
                except json.JSONDecodeError:
                    existing = []
            combined = merge_facets(existing, clean_tags)
            conn.execute(
                """
                UPDATE media_items
                SET vision_description = ?,
                    tags_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (description or None, json.dumps(combined) if combined else None, now, media_item_id),
            )
            self._sync_media_tags(conn, media_item_id, clean_tags, "vision")

    def get_unprocessed_vision_items(self, chat_id: int, limit: int = 1) -> list[dict[str, Any]]:
        """Return the most recent `limit` archived videos not yet processed with vision."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.* FROM media_items m
                WHERE m.chat_id = ?
                  AND m.media_type = 'video'
                  AND m.local_path IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM media_vision_analyses v WHERE v.media_item_id = m.id
                  )
                ORDER BY m.media_message_id DESC
                LIMIT ?
                """,
                (chat_id, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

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

    def get_failed_metadata_items(self, chat_id: int, limit: int = 2000) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM media_items
                WHERE chat_id = ? AND source_url IS NOT NULL AND metadata_status = 'failed'
                ORDER BY media_message_id ASC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_failed_error_summary(self, chat_id: int, limit: int = 5) -> list[tuple[str, int]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT substr(COALESCE(error_message, 'Unknown error'), 1, 90) AS err, COUNT(*) AS cnt
                FROM media_items
                WHERE chat_id = ? AND metadata_status = 'failed'
                GROUP BY err
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            return [(r["err"], int(r["cnt"])) for r in rows]

    def update_metadata_by_url(
        self,
        chat_id: int,
        source_url: str,
        status: str,
        metadata: dict[str, Any] | None = None,
        error: str | None = None,
        raw_metadata: dict[str, Any] | None = None,
    ) -> int:
        now = _utc_now()
        meta_str = json.dumps(metadata, default=str) if metadata is not None else None
        raw_str = json.dumps(raw_metadata, default=str) if raw_metadata is not None else None
        sync_status = "catalogued" if status in ("fetched", "unavailable") else "discovered"
        meta_tags, age_limit, extractor = extract_metadata_facets(metadata)

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, tags_json FROM media_items WHERE chat_id = ? AND source_url = ?",
                (chat_id, source_url),
            ).fetchall()

            cur = conn.execute(
                """
                UPDATE media_items
                SET metadata_status = ?,
                    metadata_json = COALESCE(?, metadata_json),
                    raw_metadata_json = COALESCE(?, raw_metadata_json),
                    age_limit = COALESCE(?, age_limit),
                    extractor = COALESCE(?, extractor),
                    sync_status = CASE WHEN sync_status = 'discovered' THEN ? ELSE sync_status END,
                    error_message = ?,
                    updated_at = ?
                WHERE chat_id = ? AND source_url = ?
                """,
                (status, meta_str, raw_str, age_limit, extractor, sync_status, error, now, chat_id, source_url),
            )

            if meta_tags:
                for r in rows:
                    existing = []
                    if r["tags_json"]:
                        try:
                            existing = json.loads(r["tags_json"])
                        except json.JSONDecodeError:
                            existing = []
                    combined = merge_facets(existing, meta_tags)
                    conn.execute(
                        "UPDATE media_items SET tags_json = ? WHERE id = ?",
                        (json.dumps(combined), r["id"]),
                    )
                    self._sync_media_tags(conn, r["id"], meta_tags, "metadata")

            return cur.rowcount

    def search_media(
        self,
        chat_id: int,
        keywords: list[str] | None = None,
        tags: list[str] | None = None,
        media_type: str | None = None,
        extractor: str | None = None,
        age_limit_min: int | None = None,
        sort: str = "newest",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Parameterized free-text + facet search over media_items, vision_description, and media_tags."""
        clauses = ["m.chat_id = ?"]
        params: list[Any] = [chat_id]

        if media_type in ("video", "audio"):
            clauses.append("m.media_type = ?")
            params.append(media_type)

        if extractor:
            clauses.append("LOWER(COALESCE(m.extractor, '')) LIKE ?")
            params.append(f"%{extractor.strip().lower()}%")

        if age_limit_min is not None:
            clauses.append("COALESCE(m.age_limit, 0) >= ?")
            params.append(int(age_limit_min))

        for tag in tags or []:
            norm = tag.strip().lower()
            if not norm:
                continue
            clauses.append(
                "EXISTS (SELECT 1 FROM media_tags t WHERE t.media_item_id = m.id AND t.tag LIKE ?)"
            )
            params.append(f"%{norm}%")

        for kw in keywords or []:
            norm = kw.strip().lower()
            if not norm:
                continue
            like = f"%{norm}%"
            clauses.append(
                "("
                "LOWER(COALESCE(m.file_name, '')) LIKE ? OR "
                "LOWER(COALESCE(m.post_text, '')) LIKE ? OR "
                "LOWER(COALESCE(m.request_text, '')) LIKE ? OR "
                "LOWER(COALESCE(m.source_url, '')) LIKE ? OR "
                "LOWER(COALESCE(m.metadata_json, '')) LIKE ? OR "
                "LOWER(COALESCE(m.vision_description, '')) LIKE ? OR "
                "LOWER(COALESCE(m.tags_json, '')) LIKE ?"
                ")"
            )
            params.extend([like, like, like, like, like, like, like])

        order_by = "m.media_message_id DESC"
        if sort == "oldest":
            order_by = "m.media_message_id ASC"
        elif sort == "longest":
            order_by = "CAST(COALESCE(json_extract(m.metadata_json, '$.duration'), 0) AS REAL) DESC, m.media_message_id DESC"

        sql = f"""
            SELECT m.* FROM media_items m
            WHERE {' AND '.join(clauses)}
            ORDER BY {order_by}
            LIMIT ?
        """
        params.append(max(1, min(50, int(limit))))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def get_items_by_tag(self, chat_id: int, tag: str, limit: int = 100) -> list[dict[str, Any]]:
        norm = tag.strip().lower()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.* FROM media_items m
                JOIN media_tags t ON t.media_item_id = m.id
                WHERE m.chat_id = ? AND t.tag = ?
                ORDER BY m.media_message_id ASC
                LIMIT ?
                """,
                (chat_id, norm, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_top_tags(self, chat_id: int, limit: int = 25) -> list[tuple[str, int]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.tag, COUNT(*) AS cnt
                FROM media_tags t
                JOIN media_items m ON m.id = t.media_item_id
                WHERE m.chat_id = ?
                GROUP BY t.tag
                ORDER BY cnt DESC, t.tag ASC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
            return [(r["tag"], int(r["cnt"])) for r in rows]

    def get_detailed_stats(self, chat_id: int) -> dict[str, Any]:
        summary = self.get_summary_stats(chat_id)
        with self._connect() as conn:
            by_meta = [
                (r["metadata_status"], int(r["cnt"]))
                for r in conn.execute(
                    "SELECT metadata_status, COUNT(*) AS cnt FROM media_items WHERE chat_id = ? GROUP BY metadata_status ORDER BY cnt DESC",
                    (chat_id,),
                ).fetchall()
            ]
            by_link = [
                (r["link_match_method"] or "unlinked", int(r["cnt"]))
                for r in conn.execute(
                    "SELECT link_match_method, COUNT(*) AS cnt FROM media_items WHERE chat_id = ? GROUP BY link_match_method ORDER BY cnt DESC",
                    (chat_id,),
                ).fetchall()
            ]
            by_extractor = [
                (r["extractor"], int(r["cnt"]))
                for r in conn.execute(
                    "SELECT COALESCE(extractor, 'unknown') AS extractor, COUNT(*) AS cnt FROM media_items WHERE chat_id = ? GROUP BY extractor ORDER BY cnt DESC LIMIT 10",
                    (chat_id,),
                ).fetchall()
            ]
            by_category = [
                (r["category"], int(r["cnt"]))
                for r in conn.execute(
                    "SELECT COALESCE(category, 'Uncategorized') AS category, COUNT(*) AS cnt FROM media_items WHERE chat_id = ? GROUP BY category ORDER BY cnt DESC LIMIT 10",
                    (chat_id,),
                ).fetchall()
            ]
        return {
            "summary": summary,
            "by_meta": by_meta,
            "by_link": by_link,
            "by_extractor": by_extractor,
            "by_category": by_category,
            "top_tags": self.get_top_tags(chat_id, limit=15),
        }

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
                    SUM(CASE WHEN metadata_status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN metadata_status = 'unavailable' THEN 1 ELSE 0 END) AS unavailable,
                    SUM(CASE WHEN vision_description IS NOT NULL THEN 1 ELSE 0 END) AS vision_analyzed,
                    SUM(CASE WHEN tags_json IS NOT NULL THEN 1 ELSE 0 END) AS tagged,
                    SUM(CASE WHEN category IS NOT NULL THEN 1 ELSE 0 END) AS categorized,
                    SUM(CASE WHEN sync_status = 'sorted' THEN 1 ELSE 0 END) AS sorted
                FROM media_items
                WHERE chat_id = ?
                """,
                (chat_id,),
            ).fetchone()
            return {k: int(row[k] or 0) for k in row.keys()}
