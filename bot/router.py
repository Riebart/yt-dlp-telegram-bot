import asyncio
import logging
import time
import uuid
from typing import Any
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from bot.config import Config
from bot.classifier import OllamaClassifier
from bot.handlers.base import BaseIntentHandler
from bot.state import URL_CACHE, CANCELLATIONS, ACTIVE_PROCESSES, USER_JOBS
from bot.utils import terminate_process_group

log = logging.getLogger("bot.router")

EXPLICIT_VIDEO_INTENTS = {
    "large_video_split",
    "large_video_compress",
    "large_video_auto",
}

CATALOGUE_HELP_TEXT = (
    "📚 *Catalogue Commands*\n"
    "- `/catalogue <query>` or `/catalogue find <query>` — Search by artist, tag, keyword, or natural language\n"
    "- `/catalogue detail` — Detailed breakdown by metadata completeness, URL link method, extractor, category, and top tags\n"
    "- `/catalogue status` — Quick summary counts\n"
    "- `/catalogue repair` — Retry failed or rate-limited metadata fetches (skips history scan)\n"
    "- `/catalogue build` — Scan Telegram history and enrich metadata (`build fresh` to ignore checkpoint)\n"
    "- `/catalogue reset` — Clear scan checkpoint\n"
    "- `/catalogue help` — Show this help\n\n"
    "💬 *Natural Language (no command needed):*\n"
    "- _\"find my longest comedy videos\"_\n"
    "- _\"show catalogue detail\"_\n"
    "- _\"repair failed metadata\"_\n"
    "- _\"build catalogue\"_"
)


class BotRouter:
    """
    Receives every Telegram message, runs auth, classifies intent via Ollama,
    and dispatches to the appropriate handler.
    """

    def __init__(
        self,
        cfg: Config,
        classifier: OllamaClassifier,
        handlers: dict[str, BaseIntentHandler],
        downloader: Any = None,
    ) -> None:
        self._cfg        = cfg
        self._classifier = classifier
        self._handlers   = handlers
        self._downloader = downloader
        self._log        = log

    def _is_authorized(self, chat_id: int) -> bool:
        return not self._cfg.allowed_chat_ids or chat_id in self._cfg.allowed_chat_ids

    async def handle_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.message
        if message is None:
            return

        chat_id  = message.chat_id
        msg_id   = message.message_id
        username = (message.from_user.username
                    or message.from_user.full_name
                    or "unknown")
        text     = (message.text or message.caption or "").strip()

        self._log.info(
            "Inbound  chat_id=%s  msg_id=%s  user=%s  text=%r",
            chat_id, msg_id, username, text[:120],
        )

        # Auth
        if not self._is_authorized(chat_id):
            self._log.warning("Unauthorised  chat_id=%s  user=%s", chat_id, username)
            await message.reply_text("⛔ You are not authorised to use this bot.")
            return

        if not text:
            return

        # Classify
        status_msg = await message.reply_text(
            f"🧠 Classifying…  (`{self._cfg.ollama_model}`)",
            parse_mode="Markdown",
        )
        # Ensure it's fully awaited before moving on
        await asyncio.sleep(0)

        self._log.info("Classifying  model=%s", self._cfg.ollama_model)
        try:
            intent, decline_reply = await self._classifier.classify(
                text, self._cfg.ollama_timeout
            )
        except Exception as e:
            self._log.exception("Classifier crash: %s", e)
            await status_msg.edit_text("❌ Sorry, I encountered an error while classifying your request.")
            return

        self._log.info("Intent=%r", intent)

        await status_msg.edit_text(
            f"🧠 `{self._cfg.ollama_model}` → `{intent}`",
            parse_mode="Markdown",
        )
        await asyncio.sleep(2)
        await status_msg.delete()

        # Built-in natural-language catalogue intents
        if intent == "catalogue_detail":
            await self._send_catalogue_detail(message)
            return
        if intent == "catalogue_repair":
            await self._run_catalogue_repair(message)
            return
        if intent == "catalogue_build":
            await self._run_catalogue_build(message, context, resume=True)
            return

        # Dispatch
        handler = self._handlers.get(intent)
        if handler is not None:
            override = intent if intent in EXPLICIT_VIDEO_INTENTS else None
            await handler.handle(message, context, text, override_action=override)
        else:
            self._log.info("No handler for intent=%r — sending decline.", intent)
            await message.reply_text(decline_reply)

    async def handle_cancel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Terminate all active jobs for this chat."""
        message = update.message
        if message is None:
            return
        chat_id = message.chat_id

        if not self._is_authorized(chat_id):
            self._log.warning("Unauthorised /cancel  chat_id=%s", chat_id)
            await message.reply_text("⛔ You are not authorised to use this bot.")
            return

        self._log.info("Global cancellation request received for chat %d", chat_id)

        user_jobs = USER_JOBS.get(chat_id, set()).copy()
        if not user_jobs:
            await message.reply_text("ℹ️ No active tasks to cancel.")
            return

        count = 0
        for job_id in user_jobs:
            # Flag for cancellation
            CANCELLATIONS.add(job_id)

            # Kill processes for this job
            procs = ACTIVE_PROCESSES.get(job_id, set())
            for proc in list(procs):
                try:
                    terminate_process_group(proc.pid)
                except Exception as e:
                    self._log.error("Error killing process %d for job %s: %s", proc.pid, job_id, e)

            ACTIVE_PROCESSES.pop(job_id, None)
            count += 1

        await message.reply_text(f"🛑 Cancelled {count} active task(s).")

    async def _send_catalogue_detail(self, message) -> None:
        from bot.catalogue.db import CatalogueDB

        chat_id = message.chat_id
        db = CatalogueDB(self._cfg.catalogue_db_path)
        detail = db.get_detailed_stats(chat_id)
        s = detail["summary"]

        lines = [
            "📊 *Catalogue Detail*",
            f"Total media: {s['total']} | Linked: {s['linked']} | Unlinked: {s['unlinked']}",
            "",
            "*Metadata completeness:*",
        ]
        for k, v in detail["by_meta"]:
            lines.append(f"- {k}: {v}")

        lines.append("\n*URL link method:*")
        for k, v in detail["by_link"]:
            lines.append(f"- {k}: {v}")

        if detail["by_extractor"]:
            lines.append("\n*Top extractors:*")
            for k, v in detail["by_extractor"]:
                lines.append(f"- {k}: {v}")

        if detail["by_category"]:
            lines.append("\n*Categories:*")
            for k, v in detail["by_category"]:
                lines.append(f"- {k}: {v}")

        if detail["top_tags"]:
            tag_str = ", ".join(f"{t} ({c})" for t, c in detail["top_tags"])
            lines.append(f"\n*Top tags:*\n{tag_str}")

        await message.reply_text("\n".join(lines)[:4000], parse_mode="Markdown")

    async def _run_catalogue_repair(self, message) -> None:
        from bot.catalogue.db import CatalogueDB
        from bot.catalogue.enricher import MetadataEnricher

        if self._downloader is None:
            await message.reply_text("❌ Downloader is not configured for cataloguing.")
            return

        chat_id = message.chat_id
        db = CatalogueDB(self._cfg.catalogue_db_path)
        job_id = f"catrep_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        USER_JOBS.setdefault(chat_id, set()).add(job_id)
        cancel_keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Cancel", callback_data=f"cn:{job_id}")]
        ])
        status_msg = await message.reply_text(
            "🔧 Repairing failed/rate-limited metadata fetches…",
            reply_markup=cancel_keyboard,
        )
        loop = asyncio.get_running_loop()

        def _rep_progress(done: int, total: int, enriched: int, unavailable: int) -> None:
            loop.create_task(
                status_msg.edit_text(
                    f"🔧 Repairing metadata: {done}/{total} URLs ({enriched} recovered, {unavailable} unavailable)…",
                    reply_markup=cancel_keyboard,
                )
            )

        try:
            enricher = MetadataEnricher(self._downloader, max_concurrency=1, delay_seconds=2.5)
            res = await enricher.enrich_pending(
                chat_id=chat_id,
                db=db,
                cancel_check=lambda: job_id in CANCELLATIONS,
                progress_callback=_rep_progress,
                only_failed=True,
            )
            if job_id in CANCELLATIONS:
                await status_msg.edit_text("❌ Catalogue repair cancelled.")
            else:
                lines = [
                    f"✅ Catalogue repair complete! Retried: {res['total']} | Recovered: {res['enriched']} | Still failed: {res['failed']} | Unavailable: {res['unavailable']}"
                ]
                top_errs = db.get_failed_error_summary(chat_id, limit=5)
                if top_errs:
                    lines.append("\nTop remaining errors:")
                    for err, cnt in top_errs:
                        lines.append(f"- ({cnt}x) {err}")
                await status_msg.edit_text("\n".join(lines)[:4000])
        except Exception as exc:
            self._log.exception("Catalogue repair failed: %s", exc)
            await status_msg.edit_text(f"❌ Catalogue repair failed: {exc}")
        finally:
            USER_JOBS[chat_id].discard(job_id)
            CANCELLATIONS.discard(job_id)

    async def _run_catalogue_build(self, message, context: ContextTypes.DEFAULT_TYPE, resume: bool = True) -> None:
        from bot.catalogue.db import CatalogueDB
        from bot.catalogue.task import catalogue_history

        if self._downloader is None:
            await message.reply_text("❌ Downloader is not configured for cataloguing.")
            return

        chat_id = message.chat_id
        db = CatalogueDB(self._cfg.catalogue_db_path)
        job_id = f"cat_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        USER_JOBS.setdefault(chat_id, set()).add(job_id)
        cancel_keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Cancel", callback_data=f"cn:{job_id}")]
        ])

        status_msg = await message.reply_text(
            "📚 Starting historical media catalogue build…",
            reply_markup=cancel_keyboard,
        )

        loop = asyncio.get_running_loop()

        def _progress(text: str) -> None:
            loop.create_task(status_msg.edit_text(text, reply_markup=cancel_keyboard))

        bot_entity = None
        if getattr(context, "bot", None) is not None:
            bot_entity = getattr(context.bot, "username", None) or getattr(context.bot, "id", None)

        try:
            result = await catalogue_history(
                chat_id=chat_id,
                cfg=self._cfg,
                downloader=self._downloader,
                db=db,
                resume=resume,
                job_id=job_id,
                progress_callback=_progress,
                target_entity=bot_entity,
            )
            if result.get("status") == "cancelled":
                await status_msg.edit_text("❌ Catalogue task cancelled. Progress was checkpointed.")
            else:
                s = result["summary"]
                await status_msg.edit_text(
                    f"✅ Catalogue build complete!\n"
                    f"Total: {s['total']} | Linked: {s['linked']} | Enriched: {s['enriched']} | Failed: {s['failed']} | Unavailable: {s['unavailable']}"
                )
        except Exception as exc:
            self._log.exception("Catalogue build failed: %s", exc)
            await status_msg.edit_text(f"❌ Catalogue build failed: {exc}")
        finally:
            USER_JOBS[chat_id].discard(job_id)
            CANCELLATIONS.discard(job_id)

    async def handle_catalogue(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Default `/catalogue <query>` to find; support build, detail, status, repair, reset, help."""
        message = update.message
        if message is None:
            return
        chat_id = message.chat_id

        if not self._is_authorized(chat_id):
            self._log.warning("Unauthorised /catalogue  chat_id=%s", chat_id)
            await message.reply_text("⛔ You are not authorised to use this bot.")
            return

        from bot.catalogue.db import CatalogueDB

        args = (context.args or []) if hasattr(context, "args") else []
        if not args:
            await message.reply_text(CATALOGUE_HELP_TEXT, parse_mode="Markdown")
            return

        subcmd = args[0].lower()

        if subcmd == "help":
            await message.reply_text(CATALOGUE_HELP_TEXT, parse_mode="Markdown")
            return

        if subcmd == "status":
            db = CatalogueDB(self._cfg.catalogue_db_path)
            stats = db.get_summary_stats(chat_id)
            await message.reply_text(
                f"📚 *Catalogue Status*\n"
                f"Total media: {stats['total']}\n"
                f"Linked to URL: {stats['linked']} (Unlinked: {stats['unlinked']})\n"
                f"Metadata fetched: {stats['enriched']} | Failed (retryable): {stats['failed']} | Unavailable: {stats['unavailable']}\n"
                f"Tagged: {stats['tagged']} | Categorized: {stats['categorized']} | Sorted: {stats['sorted']}",
                parse_mode="Markdown",
            )
            return

        if subcmd == "detail":
            await self._send_catalogue_detail(message)
            return

        if subcmd == "reset":
            db = CatalogueDB(self._cfg.catalogue_db_path)
            db.clear_checkpoint(chat_id)
            await message.reply_text("🔄 Catalogue checkpoint cleared. Run `/catalogue build` to rescan.", parse_mode="Markdown")
            return

        if subcmd == "repair":
            await self._run_catalogue_repair(message)
            return

        if subcmd == "build":
            fresh = len(args) > 1 and args[1].lower() == "fresh"
            await self._run_catalogue_build(message, context, resume=(not fresh))
            return

        # Default: `/catalogue <query>` or `/catalogue find <query>`
        query = " ".join(args[1:] if subcmd == "find" else args).strip()
        search_handler = self._handlers.get("search_catalogue")
        if search_handler is not None:
            await search_handler.handle(message, context, query)
        else:
            from bot.handlers.search import SearchCatalogueIntentHandler
            await SearchCatalogueIntentHandler(self._cfg).handle(message, context, query)

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if not query or not query.message:
            return

        chat_id = query.message.chat_id
        if not self._is_authorized(chat_id):
            self._log.warning("Unauthorised callback  chat_id=%s", chat_id)
            await query.answer("⛔ You are not authorised to use this bot.", show_alert=True)
            return

        await query.answer()
        data = query.data
        if not data or ":" not in data:
            return

        action, u_id = data.split(":", 1)

        if action == "cn":
            # Handle both report-menu cancellations (u_id in URL_CACHE)
            # and active-job cancellations (u_id is job_id).
            URL_CACHE.pop(u_id, None)
            job_id = u_id
            self._log.info("Targeted cancellation for job %s", job_id)
            CANCELLATIONS.add(job_id)

            procs = ACTIVE_PROCESSES.get(job_id, set())
            for proc in list(procs):
                try:
                    terminate_process_group(proc.pid)
                except Exception as e:
                    self._log.error("Error killing process %d for job %s: %s", proc.pid, job_id, e)

            ACTIVE_PROCESSES.pop(job_id, None)
            await query.edit_message_text("❌ Action cancelled.")
            return

        cached = URL_CACHE.get(u_id)
        if not cached:
            await query.edit_message_text("⚠️ This session has expired or the URL is no longer in cache.")
            return

        url = cached["url"]
        intent_map = {
            "dl": "download",
            "au": "audio",
            "cp": "large_video_compress",
            "sp": "large_video_split",
        }

        intent = intent_map.get(action)
        handler = self._handlers.get(intent)

        if handler:
            URL_CACHE.pop(u_id, None)
            await query.edit_message_text(f"✅ Selected: `{intent}`\nProcessing: `{url}`", parse_mode="Markdown")
            await handler.handle(query.message, context, url, override_action=intent)
        else:
            await query.edit_message_text(f"❌ No handler for action: {action}")
