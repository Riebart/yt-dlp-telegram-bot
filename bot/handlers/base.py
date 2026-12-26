import abc
import logging
from pathlib import Path
from typing import Any
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

log = logging.getLogger("bot.handlers.base")

class BaseIntentHandler(abc.ABC):
    """All intent handlers implement this interface."""

    async def run_preflight_check(self, url: str, status_msg: Any, downloader: Any, report_handler: Any = None, duration_threshold_min: int | None = None) -> bool:
        """
        Perform metadata pre-flight check. 
        Returns True if it's okay to proceed, False if it pivoted to a report.
        """
        import asyncio
        success, err, info = await asyncio.get_event_loop().run_in_executor(
            None, downloader.get_info_sync, url
        )

        if success:
            duration = info.get("duration", 0) or 0
            size_bytes = info.get("filesize") or info.get("filesize_approx") or 0

            cfg = getattr(self, "_cfg", None)
            if not cfg:
                return True

            thresh_min = duration_threshold_min if duration_threshold_min is not None else cfg.preflight_duration_min
            
            large_size = size_bytes > cfg.max_size_mb * 1_048_576
            long_duration = duration > thresh_min * 60

            if large_size or long_duration:
                if report_handler:
                    await report_handler.send_report(status_msg, url)
                    return False
                else:
                    self._log.warning("No report_handler registered, proceeding anyway.")

        return True

    async def upload_media(self, message, context: ContextTypes.DEFAULT_TYPE, file_path: Path, caption: str, media_type: str) -> Any:
        """
        Centralized media upload: handles chat action, file opening, and the actual upload.
        Returns the sent Telegram Message object (or None on error).
        media_type: 'video' or 'audio'
        """
        chat_id = message.chat_id
        try:
            action = ChatAction.UPLOAD_VIDEO if media_type == "video" else ChatAction.UPLOAD_VOICE
            await context.bot.send_chat_action(chat_id=chat_id, action=action)

            with open(file_path, "rb") as fh:
                if media_type == "video":
                    return await message.reply_video(
                        video=fh, supports_streaming=True,
                        caption=caption, parse_mode="Markdown",
                        write_timeout=180,
                    )
                else:
                    return await message.reply_audio(
                        audio=fh,
                        caption=caption, parse_mode="Markdown",
                        write_timeout=180,
                    )
        except Exception as exc:
            self._log.error("Upload failed for %s: %s", file_path.name, exc)
            await message.reply_text(f"❌ Failed to upload {media_type}: {exc}")
            return None

    def record_live_catalogue(
        self,
        *,
        chat_id: int,
        source_message_id: int | None,
        source_url: str,
        request_text: str,
        request_intent: str,
        media_type: str,
        file_name: str,
        caption: str,
        info: dict[str, Any] | None = None,
        sent_msg: Any = None,
        local_path: Path | None = None,
        split_group_id: str | None = None,
    ) -> None:
        """Go-forward cataloguing: persist full request, intent, and yt-dlp response metadata."""
        cfg = getattr(self, "_cfg", None)
        if not cfg or not getattr(cfg, "catalogue_db_path", None):
            return

        media_msg_id = getattr(sent_msg, "message_id", None)
        if not isinstance(media_msg_id, int):
            return

        file_unique_id = None
        media_obj = getattr(sent_msg, media_type, None) or getattr(sent_msg, "document", None)
        if media_obj is not None:
            uid = getattr(media_obj, "file_unique_id", None)
            if isinstance(uid, str):
                file_unique_id = uid

        try:
            from bot.catalogue.db import CatalogueDB
            from bot.catalogue.enricher import _compact_metadata

            db = CatalogueDB(cfg.catalogue_db_path)
            compact = _compact_metadata(info) if isinstance(info, dict) and info else None
            db.upsert_media_item(
                {
                    "chat_id": chat_id,
                    "media_message_id": media_msg_id,
                    "file_unique_id": file_unique_id,
                    "file_name": file_name,
                    "media_type": media_type,
                    "post_text": caption,
                    "source_message_id": source_message_id,
                    "source_url": source_url,
                    "request_text": request_text,
                    "request_intent": request_intent,
                    "link_match_method": "live",
                    "split_group_id": split_group_id,
                    "metadata_status": "fetched" if compact else "pending",
                    "metadata": compact,
                    "raw_metadata": info if isinstance(info, dict) and info else None,
                    "local_path": str(local_path) if local_path else None,
                    "sync_status": "downloaded" if local_path else "catalogued",
                }
            )
        except Exception as exc:
            self._log.warning("Could not record live catalogue entry: %s", exc)

    @abc.abstractmethod
    async def handle(
        self,
        message,
        context: ContextTypes.DEFAULT_TYPE,
        text: str,
        override_action: str | None = None,
    ) -> None: ...
