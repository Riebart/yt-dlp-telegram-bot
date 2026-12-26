import logging
import time
import uuid
from typing import Any, Callable

from bot.catalogue.db import CatalogueDB
from bot.catalogue.enricher import MetadataEnricher
from bot.catalogue.scanner import HistoryScanner
from bot.config import Config
from bot.downloader import YtdlpDownloader
from bot.state import CANCELLATIONS

log = logging.getLogger("bot.catalogue.task")


async def catalogue_history(
    chat_id: int,
    cfg: Config,
    downloader: YtdlpDownloader,
    db: CatalogueDB | None = None,
    scanner: HistoryScanner | None = None,
    enricher: MetadataEnricher | None = None,
    resume: bool = True,
    job_id: str | None = None,
    progress_callback: Callable[[str], Any] | None = None,
    target_entity: str | int | None = None,
) -> dict[str, Any]:
    """
    Callable async task that scans historical Telegram media, correlates each video
    to its source link, and enriches it with yt-dlp metadata + Telegram post text.
    """
    db = db or CatalogueDB(cfg.catalogue_db_path)
    scanner = scanner or HistoryScanner(cfg)
    enricher = enricher or MetadataEnricher(downloader)

    run_id = job_id or f"cat_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    resume_from: int | None = None
    if resume:
        latest = db.get_latest_run(chat_id)
        if latest and latest.get("last_message_id"):
            resume_from = int(latest["last_message_id"])

    def _is_cancelled() -> bool:
        return bool(job_id and job_id in CANCELLATIONS)

    db.save_run_checkpoint(run_id, chat_id, resume_from, "running", 0, 0, 0)

    try:
        if progress_callback:
            progress_callback("📚 Phase 1/2: Scanning Telegram history and linking source URLs…")

        scan_stats = await scanner.scan_chat(
            chat_id=chat_id,
            db=db,
            run_id=run_id,
            resume_from_msg_id=resume_from,
            cancel_check=_is_cancelled,
            progress_callback=(
                (lambda sc, lk: progress_callback(f"📚 Scanning history: {sc} media found ({lk} linked)…"))
                if progress_callback
                else None
            ),
            target_entity=target_entity,
        )

        if scan_stats.get("cancelled") or _is_cancelled():
            db.save_run_checkpoint(
                run_id, chat_id, None, "cancelled", scan_stats["scanned"], scan_stats["linked"], 0, finished=True
            )
            return {"status": "cancelled", **scan_stats, "enriched": 0}

        if progress_callback:
            progress_callback(
                f"🔍 Phase 2/2: Fetching link metadata ({scan_stats['linked']} linked items)…"
            )

        enrich_stats = await enricher.enrich_pending(
            chat_id=chat_id,
            db=db,
            cancel_check=_is_cancelled,
            progress_callback=(
                (
                    lambda proc, tot, enr, unav: progress_callback(
                        f"🔍 Enriching metadata: {proc}/{tot} URLs ({enr} fetched, {unav} unavailable)…"
                    )
                )
                if progress_callback
                else None
            ),
        )

        status = "cancelled" if _is_cancelled() else "completed"
        db.save_run_checkpoint(
            run_id,
            chat_id,
            None,
            status,
            scan_stats["scanned"],
            scan_stats["linked"],
            enrich_stats["enriched"],
            finished=True,
        )

        summary = db.get_summary_stats(chat_id)
        return {
            "status": status,
            "run_id": run_id,
            "scan": scan_stats,
            "enrich": enrich_stats,
            "summary": summary,
        }
    except Exception as exc:
        log.exception("catalogue_history failed for chat %s: %s", chat_id, exc)
        db.save_run_checkpoint(run_id, chat_id, None, "failed", finished=True)
        raise
