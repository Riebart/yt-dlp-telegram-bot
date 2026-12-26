import logging
from telegram.ext import ContextTypes

from bot.catalogue.db import CatalogueDB
from bot.catalogue.search import CatalogueSearcher
from bot.config import Config
from bot.handlers.base import BaseIntentHandler

log = logging.getLogger("bot.handlers.search")


class SearchCatalogueIntentHandler(BaseIntentHandler):
    """Handles natural language catalogue search (`search_catalogue` intent and `/catalogue find`)."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._searcher = CatalogueSearcher(cfg)
        self._log = log

    async def handle(
        self,
        message,
        context: ContextTypes.DEFAULT_TYPE,
        text: str,
        override_action: str | None = None,
    ) -> None:
        query = (text or "").strip()
        if not query:
            await message.reply_text("Usage: `/catalogue find <query>`", parse_mode="Markdown")
            return

        chat_id = message.chat_id
        status_msg = await message.reply_text(f"🔎 Searching catalogue for `{query}`…", parse_mode="Markdown")
        try:
            db = CatalogueDB(self._cfg.catalogue_db_path)
            _, items = await self._searcher.search(chat_id, query, db)
            reply = self._searcher.format_results(query, items)
            await status_msg.edit_text(reply, parse_mode="Markdown", disable_web_page_preview=True)
        except Exception as exc:
            self._log.exception("Catalogue search failed: %s", exc)
            await status_msg.edit_text(f"❌ Search failed: {exc}")
