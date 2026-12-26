import asyncio
import logging
import re
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from bot.catalogue.db import CatalogueDB
from bot.config import Config

log = logging.getLogger("bot.catalogue.scanner")

URL_RE = re.compile(r"""https?://[^\s<>"'{}|\^`\[\]]+""")
PART_FILENAME_RE = re.compile(r"^(?P<base>.+?)_part\d+(?:\.[^.]+)?$", re.IGNORECASE)
PART_CAPTION_RE = re.compile(r"\(part\s+\d+/\d+\)", re.IGNORECASE)


def _extract_url(text: str | None) -> str | None:
    if not text:
        return None
    matches = URL_RE.findall(text)
    return matches[0] if matches else None


def _detect_split_group(file_name: str | None, post_text: str | None, source_url: str | None) -> str | None:
    if file_name:
        m = PART_FILENAME_RE.match(file_name)
        if m:
            return f"split:{source_url or m.group('base')}"
    if post_text and PART_CAPTION_RE.search(post_text):
        cleaned = PART_CAPTION_RE.sub("", post_text).strip().splitlines()[0]
        return f"split:{source_url or cleaned}"
    return None


def _get_media_info(msg: Any) -> tuple[str | None, str | None, str | None]:
    """Return (media_type, file_name, file_unique_id) if msg contains video/audio, else (None, None, None)."""
    video = getattr(msg, "video", None)
    audio = getattr(msg, "audio", None)
    document = getattr(msg, "document", None)

    if video is not None:
        media_type = "video"
        doc = video
    elif audio is not None:
        media_type = "audio"
        doc = audio
    elif document is not None:
        mime = getattr(document, "mime_type", "") or ""
        if mime.startswith("video/"):
            media_type = "video"
            doc = document
        elif mime.startswith("audio/"):
            media_type = "audio"
            doc = document
        else:
            return None, None, None
    else:
        return None, None, None

    file_name = None
    for attr in getattr(doc, "attributes", None) or []:
        fn = getattr(attr, "file_name", None)
        if fn:
            file_name = fn
            break

    file_unique_id = str(getattr(doc, "id", "")) or None
    return media_type, file_name, file_unique_id


class HistoryScanner:
    """Scans Telegram chat history via Telethon (MTProto) and correlates media to source URLs."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def _build_client(self) -> Any:
        if not self._cfg.telegram_api_id or not self._cfg.telegram_api_hash:
            raise ValueError(
                "TELEGRAM_API_ID and TELEGRAM_API_HASH must be set to scan Telegram history."
            )
        from telethon import TelegramClient

        return TelegramClient(
            self._cfg.telegram_session_path,
            self._cfg.telegram_api_id,
            self._cfg.telegram_api_hash,
        )

    async def scan_messages(
        self,
        chat_id: int,
        db: CatalogueDB,
        messages_iter: Any,
        run_id: str,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int], Any] | None = None,
        proximity_window_sec: int = 600,
    ) -> dict[str, int]:
        """
        Core correlation loop decoupled from Telethon client creation for easy unit testing.
        Expects messages in chronological order (oldest -> newest).
        """
        recent_url_msgs: deque[dict[str, Any]] = deque(maxlen=15)
        url_by_msg_id: dict[int, str] = {}

        scanned = 0
        linked = 0
        last_msg_id: int | None = None

        async for msg in messages_iter:
            if cancel_check and cancel_check():
                db.save_run_checkpoint(
                    run_id, chat_id, last_msg_id, "cancelled", scanned, linked, 0, finished=True
                )
                return {"scanned": scanned, "linked": linked, "cancelled": 1}

            msg_id = getattr(msg, "id", None)
            if msg_id is None:
                continue
            last_msg_id = msg_id
            text = getattr(msg, "message", None) or getattr(msg, "text", None) or ""
            msg_date = getattr(msg, "date", None)
            if isinstance(msg_date, datetime):
                msg_ts = msg_date.timestamp()
                posted_at = msg_date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                msg_ts = 0.0
                posted_at = None

            found_url = _extract_url(text)
            if found_url:
                url_by_msg_id[msg_id] = found_url
                recent_url_msgs.append({"id": msg_id, "url": found_url, "ts": msg_ts})

            media_type, file_name, file_unique_id = _get_media_info(msg)
            if media_type is None:
                continue

            scanned += 1
            source_url = None
            source_msg_id = None
            match_method = "unlinked"

            # 1. Direct reply match
            reply_id = getattr(msg, "reply_to_msg_id", None)
            if reply_id and reply_id in url_by_msg_id:
                source_url = url_by_msg_id[reply_id]
                source_msg_id = reply_id
                match_method = "reply"
            # 2. URL in the media post's own caption/text
            elif found_url:
                source_url = found_url
                source_msg_id = msg_id
                match_method = "caption"
            # 3. Nearest preceding URL message within proximity window
            else:
                for cand in reversed(recent_url_msgs):
                    if cand["id"] == msg_id:
                        continue
                    if msg_ts == 0.0 or cand["ts"] == 0.0 or (msg_ts - cand["ts"]) <= proximity_window_sec:
                        source_url = cand["url"]
                        source_msg_id = cand["id"]
                        match_method = "proximity"
                        break

            if source_url:
                linked += 1

            split_group_id = _detect_split_group(file_name, text, source_url)

            db.upsert_media_item(
                {
                    "chat_id": chat_id,
                    "media_message_id": msg_id,
                    "file_unique_id": file_unique_id,
                    "file_name": file_name,
                    "media_type": media_type,
                    "post_text": text or None,
                    "posted_at": posted_at,
                    "source_message_id": source_msg_id,
                    "source_url": source_url,
                    "link_match_method": match_method,
                    "split_group_id": split_group_id,
                }
            )

            if scanned % 25 == 0:
                db.save_run_checkpoint(run_id, chat_id, last_msg_id, "running", scanned, linked, 0)
                if progress_callback:
                    progress_callback(scanned, linked)

        db.save_run_checkpoint(run_id, chat_id, last_msg_id, "running", scanned, linked, 0)
        if progress_callback:
            progress_callback(scanned, linked)
        return {"scanned": scanned, "linked": linked, "cancelled": 0}

    async def scan_chat(
        self,
        chat_id: int,
        db: CatalogueDB,
        run_id: str,
        resume_from_msg_id: int | None = None,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int], Any] | None = None,
        target_entity: str | int | None = None,
    ) -> dict[str, int]:
        from telethon.errors import FloodWaitError

        client = self._build_client()
        async with client:
            # In a 1-on-1 DM with the bot, chat_id is the user's own ID.
            # Telethon is logged in as that user, so passing chat_id would scan
            # Saved Messages instead of the DM with the bot.
            entity: str | int = chat_id
            me = await client.get_me()
            if me and chat_id == me.id and target_entity is not None:
                entity = target_entity
                self._log.info(
                    "DM detected (chat_id==me.id=%s); scanning bot entity=%r instead of Saved Messages",
                    chat_id,
                    entity,
                )

            while True:
                try:
                    kwargs: dict[str, Any] = {"reverse": True}
                    if resume_from_msg_id:
                        kwargs["min_id"] = resume_from_msg_id
                    messages_iter = client.iter_messages(entity, **kwargs)
                    return await self.scan_messages(
                        chat_id=chat_id,
                        db=db,
                        messages_iter=messages_iter,
                        run_id=run_id,
                        cancel_check=cancel_check,
                        progress_callback=progress_callback,
                    )
                except FloodWaitError as exc:
                    wait_s = int(getattr(exc, "seconds", 10)) + 1
                    self._log.warning("Telethon FloodWaitError — sleeping %ds", wait_s)
                    await asyncio.sleep(wait_s)
