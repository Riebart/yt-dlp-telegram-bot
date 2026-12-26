import asyncio
import logging
from typing import Any, Callable

from bot.catalogue.db import CatalogueDB
from bot.downloader import YtdlpDownloader

log = logging.getLogger("bot.catalogue.enricher")

RATE_LIMIT_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
    "throttl",
)

RECOVERABLE_MARKERS = (
    "403",
    "blocked",
    "impersonat",
    "cookies",
    "authentication is required",
    "sign in to confirm",
    "not a bot",
    "timed out",
    "timeout",
    "connection reset",
    "temporarily unavailable",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "unable to extract",
    "unsupported url",
)

UNAVAILABLE_MARKERS = (
    "video unavailable",
    "private video",
    "has been removed",
    "account associated with this video has been terminated",
    "not available in your country",
    "404",
    "410",
)


def _compact_metadata(info: dict[str, Any]) -> dict[str, Any]:
    desc = info.get("description") or ""
    return {
        "title": info.get("title"),
        "uploader": info.get("uploader"),
        "channel": info.get("channel"),
        "upload_date": info.get("upload_date"),
        "duration": info.get("duration"),
        "age_limit": info.get("age_limit"),
        "description": desc[:2000] if isinstance(desc, str) else "",
        "tags": (info.get("tags") or [])[:40],
        "categories": info.get("categories") or [],
        "cast": info.get("cast") or [],
        "performers": info.get("performers") or [],
        "series": info.get("series"),
        "webpage_url": info.get("webpage_url"),
        "extractor": info.get("extractor"),
    }


def _is_rate_limited(err: str) -> bool:
    lower = (err or "").lower()
    return any(marker in lower for marker in RATE_LIMIT_MARKERS)


def _is_recoverable_error(err: str) -> bool:
    lower = (err or "").lower()
    return _is_rate_limited(lower) or any(marker in lower for marker in RECOVERABLE_MARKERS)


def _is_permanent_unavailable(err: str) -> bool:
    lower = (err or "").lower()
    if _is_recoverable_error(lower):
        return False
    return any(marker in lower for marker in UNAVAILABLE_MARKERS)


class MetadataEnricher:
    """Fetches yt-dlp metadata for catalogued URLs with bounded concurrency, deduplication, and 429 backoff."""

    def __init__(
        self,
        downloader: YtdlpDownloader,
        max_concurrency: int = 2,
        delay_seconds: float = 1.0,
        rate_limit_base_backoff: float = 15.0,
    ) -> None:
        self._downloader = downloader
        self._max_concurrency = max_concurrency
        self._delay_seconds = delay_seconds
        self._rate_limit_base_backoff = rate_limit_base_backoff
        self._log = log

    async def enrich_pending(
        self,
        chat_id: int,
        db: CatalogueDB,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int, int, int], Any] | None = None,
        batch_limit: int = 2000,
        only_failed: bool = False,
    ) -> dict[str, int]:
        if only_failed:
            items = db.get_failed_metadata_items(chat_id, limit=batch_limit)
        else:
            items = db.get_pending_metadata_items(chat_id, limit=batch_limit)

        unique_urls: list[str] = []
        seen: set[str] = set()
        for item in items:
            url = item.get("source_url")
            if url and url not in seen:
                seen.add(url)
                unique_urls.append(url)

        total = len(unique_urls)
        processed = 0
        enriched = 0
        unavailable = 0
        failed = 0
        consecutive_429 = 0

        if total == 0:
            return {"total": 0, "enriched": 0, "unavailable": 0, "failed": 0}

        sem = asyncio.Semaphore(self._max_concurrency)
        loop = asyncio.get_running_loop()

        async def _process_url(url: str) -> None:
            nonlocal processed, enriched, unavailable, failed, consecutive_429
            if cancel_check and cancel_check():
                return

            async with sem:
                if cancel_check and cancel_check():
                    return
                ok, err, info = await loop.run_in_executor(None, self._downloader.get_info_sync, url)
                if ok and info:
                    consecutive_429 = 0
                    db.update_metadata_by_url(chat_id, url, "fetched", metadata=_compact_metadata(info), raw_metadata=info)
                    enriched += 1
                elif _is_rate_limited(err):
                    consecutive_429 += 1
                    backoff = min(120.0, self._rate_limit_base_backoff * (2 ** (consecutive_429 - 1)))
                    self._log.warning("Rate limited on %s — backing off %.1fs", url, backoff)
                    db.update_metadata_by_url(chat_id, url, "failed", error=(err or "HTTP 429 rate limited")[:500])
                    failed += 1
                    if backoff > 0:
                        await asyncio.sleep(backoff)
                elif _is_permanent_unavailable(err):
                    consecutive_429 = 0
                    db.update_metadata_by_url(chat_id, url, "unavailable", error=err[:500])
                    unavailable += 1
                else:
                    consecutive_429 = 0
                    db.update_metadata_by_url(chat_id, url, "failed", error=(err or "Unknown error")[:500])
                    failed += 1

                processed += 1
                if progress_callback and (processed % 10 == 0 or processed == total):
                    progress_callback(processed, total, enriched, unavailable)

                if self._delay_seconds > 0 and processed < total:
                    await asyncio.sleep(self._delay_seconds)

        await asyncio.gather(*(_process_url(u) for u in unique_urls))
        return {
            "total": total,
            "enriched": enriched,
            "unavailable": unavailable,
            "failed": failed,
        }
