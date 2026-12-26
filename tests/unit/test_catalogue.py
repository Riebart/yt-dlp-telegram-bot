import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.catalogue.db import CatalogueDB
from bot.catalogue.enricher import MetadataEnricher
from bot.catalogue.facets import extract_metadata_facets, extract_post_facets
from bot.catalogue.organizer import MediaCategorizer
from bot.catalogue.scanner import HistoryScanner
from bot.catalogue.search import CatalogueSearcher
from bot.catalogue.task import catalogue_history
from bot.config import Config
from bot.handlers.download import DownloadIntentHandler


async def _async_iter(items):
    for item in items:
        yield item


def _make_video_msg(msg_id, text="", reply_to=None, file_name="clip.mp4", ts=1700000000):
    attr = SimpleNamespace(file_name=file_name)
    video = SimpleNamespace(id=msg_id * 10, attributes=[attr])
    return SimpleNamespace(
        id=msg_id,
        message=text,
        date=datetime.fromtimestamp(ts, tz=timezone.utc),
        reply_to_msg_id=reply_to,
        video=video,
        audio=None,
        document=None,
    )


def _make_text_msg(msg_id, text, ts=1700000000):
    return SimpleNamespace(
        id=msg_id,
        message=text,
        date=datetime.fromtimestamp(ts, tz=timezone.utc),
        reply_to_msg_id=None,
        video=None,
        audio=None,
        document=None,
    )


def test_facet_extraction_from_post_text_and_metadata():
    post = "Great clip [POV, Amateur] #solo #hd_video [1080p]\nTags: vintage, indie"
    post_tags = extract_post_facets(post)
    assert "solo" in post_tags
    assert "hd video" in post_tags
    assert "pov" in post_tags
    assert "amateur" in post_tags
    assert "vintage" in post_tags
    assert "1080p" not in post_tags

    meta = {
        "age_limit": 18,
        "extractor": "CustomSite",
        "tags": ["Amateur", "4K"],
        "categories": ["Clips"],
        "cast": ["Performer A"],
    }
    meta_tags, age_limit, extractor = extract_metadata_facets(meta)
    assert age_limit == 18
    assert extractor == "CustomSite"
    assert "amateur" in meta_tags
    assert "performer a" in meta_tags


def test_catalogue_db_upsert_facets_and_queries(tmp_path):
    db = CatalogueDB(tmp_path / "cat.db")
    db.upsert_media_item(
        {
            "chat_id": 100,
            "media_message_id": 10,
            "file_name": "vid.mp4",
            "media_type": "video",
            "post_text": "Cool clip #synthwave [Retro]",
            "source_url": "https://example.com/1",
            "link_match_method": "reply",
        }
    )
    # Idempotent upsert
    db.upsert_media_item(
        {
            "chat_id": 100,
            "media_message_id": 10,
            "media_type": "video",
            "post_text": "Cool clip #synthwave [Retro]",
        }
    )
    stats = db.get_summary_stats(100)
    assert stats["total"] == 1
    assert stats["linked"] == 1
    assert stats["tagged"] == 1

    by_tag = db.get_items_by_tag(100, "synthwave")
    assert len(by_tag) == 1
    assert by_tag[0]["media_message_id"] == 10

    db.save_run_checkpoint("run1", 100, 10, "completed", 1, 1, 0, finished=True)
    latest = db.get_latest_run(100)
    assert latest["last_message_id"] == 10


@pytest.mark.asyncio
async def test_catalogue_search_free_text_tags_and_fallback(tmp_path, mocker):
    db = CatalogueDB(tmp_path / "search.db")
    db.upsert_media_item(
        {
            "chat_id": 100,
            "media_message_id": 1,
            "file_name": "daft_punk_live.mp4",
            "media_type": "video",
            "post_text": "Concert #electronic",
            "source_url": "https://example.com/dp",
            "metadata": {"title": "Daft Punk Live", "duration": 3600, "tags": ["electronic", "french"]},
        }
    )
    db.upsert_media_item(
        {
            "chat_id": 100,
            "media_message_id": 2,
            "file_name": "short_clip.mp4",
            "media_type": "video",
            "post_text": "#comedy",
            "source_url": "https://example.com/short",
            "metadata": {"title": "Funny Clip", "duration": 30, "tags": ["comedy"]},
        }
    )

    # Direct DB free-text search for artist
    res = db.search_media(100, keywords=["Daft", "Punk"])
    assert len(res) == 1
    assert res[0]["media_message_id"] == 1

    # Longest sort
    longest = db.search_media(100, sort="longest")
    assert longest[0]["media_message_id"] == 1

    # CatalogueSearcher with mocked Ollama
    cfg = Config()
    searcher = CatalogueSearcher(cfg)
    mock_client = mocker.patch("ollama.Client").return_value
    mock_client.chat.return_value = {
        "message": {
            "content": json.dumps(
                {"keywords": ["Daft Punk"], "tags": ["electronic"], "media_type": "video", "sort": "longest", "limit": 5}
            )
        }
    }
    _, items = await searcher.search(100, "find longest Daft Punk electronic videos", db)
    assert len(items) == 1
    formatted = searcher.format_results("Daft Punk", items)
    assert "Daft Punk Live" in formatted


def test_go_forward_live_catalogue_retains_request_intent_and_raw_metadata(tmp_path):
    cfg = Config()
    cfg.catalogue_db_path = str(tmp_path / "live.db")
    handler = DownloadIntentHandler(cfg, MagicMock(), MagicMock())

    sent_msg = SimpleNamespace(
        message_id=555,
        video=SimpleNamespace(file_unique_id="uniq_555"),
        document=None,
    )
    raw_info = {
        "id": "abc123",
        "title": "Live Video",
        "age_limit": 18,
        "extractor": "SiteX",
        "tags": ["TagOne", "TagTwo"],
        "custom_extra_field": "retained_for_future_indexing",
    }

    handler.record_live_catalogue(
        chat_id=100,
        source_message_id=554,
        source_url="https://example.com/live",
        request_text="download https://example.com/live #favorite [GenreA]",
        request_intent="large_video_compress",
        media_type="video",
        file_name="live.mp4",
        caption="✅ Live Video",
        info=raw_info,
        sent_msg=sent_msg,
        local_path=Path("/archive/live.mp4"),
    )

    db = CatalogueDB(cfg.catalogue_db_path)
    items = db.get_items_by_tag(100, "favorite")
    assert len(items) == 1
    row = items[0]
    assert row["request_intent"] == "large_video_compress"
    assert row["source_url"] == "https://example.com/live"
    assert row["age_limit"] == 18
    assert row["extractor"] == "SiteX"
    assert row["local_path"] == "/archive/live.mp4"
    assert "retained_for_future_indexing" in row["raw_metadata_json"]
    assert len(db.get_items_by_tag(100, "tagone")) == 1
    assert len(db.get_items_by_tag(100, "genrea")) == 1


@pytest.mark.asyncio
async def test_scanner_correlates_reply_caption_proximity_and_split(tmp_path):
    db = CatalogueDB(tmp_path / "cat.db")
    scanner = HistoryScanner(Config())

    messages = [
        _make_text_msg(1, "https://example.com/reply_vid", ts=1700000000),
        _make_video_msg(2, "✅ Reply Video #comedy", reply_to=1, file_name="reply.mp4", ts=1700000010),
        _make_video_msg(3, "Check https://example.com/caption_vid [Tutorial]", file_name="cap.mp4", ts=1700000020),
        _make_text_msg(4, "https://example.com/prox_vid", ts=1700000100),
        _make_video_msg(5, "✅ Prox Video (part 1/2)", file_name="prox_part001.mp4", ts=1700000120),
        _make_video_msg(6, "✅ Prox Video (part 2/2)", file_name="prox_part002.mp4", ts=1700000125),
    ]

    stats = await scanner.scan_messages(100, db, _async_iter(messages), run_id="r1")
    assert stats["scanned"] == 4
    assert stats["linked"] == 4

    pending = db.get_pending_metadata_items(100)
    by_id = {p["media_message_id"]: p for p in pending}
    assert by_id[2]["link_match_method"] == "reply"
    assert by_id[3]["link_match_method"] == "caption"
    assert by_id[5]["link_match_method"] == "proximity"
    assert by_id[5]["split_group_id"] == by_id[6]["split_group_id"]
    assert len(db.get_items_by_tag(100, "comedy")) == 1
    assert len(db.get_items_by_tag(100, "tutorial")) == 1


@pytest.mark.asyncio
async def test_enricher_deduplicates_urls_and_merges_facets(tmp_path):
    db = CatalogueDB(tmp_path / "cat.db")
    for mid in (1, 2):
        db.upsert_media_item(
            {
                "chat_id": 100,
                "media_message_id": mid,
                "media_type": "video",
                "post_text": "#frompost",
                "source_url": "https://example.com/shared",
                "link_match_method": "proximity",
            }
        )
    db.upsert_media_item(
        {
            "chat_id": 100,
            "media_message_id": 3,
            "media_type": "video",
            "source_url": "https://example.com/dead",
            "link_match_method": "reply",
        }
    )

    dl = MagicMock()

    def fake_info(url):
        if "shared" in url:
            return True, "", {
                "title": "Shared Title",
                "uploader": "Chan",
                "duration": 90,
                "age_limit": 18,
                "extractor": "AdultHost",
                "tags": ["GenreX", "GenreY"],
            }
        return False, "ERROR: Video unavailable", {}

    dl.get_info_sync.side_effect = fake_info
    enricher = MetadataEnricher(dl, max_concurrency=2, delay_seconds=0)
    res = await enricher.enrich_pending(100, db)

    assert res["total"] == 2
    assert res["enriched"] == 1
    assert res["unavailable"] == 1
    assert dl.get_info_sync.call_count == 2

    stats = db.get_summary_stats(100)
    assert stats["enriched"] == 2
    assert stats["unavailable"] == 1

    assert len(db.get_items_by_tag(100, "frompost")) == 2
    assert len(db.get_items_by_tag(100, "genrex")) == 2


@pytest.mark.asyncio
async def test_catalogue_history_orchestration_and_cancellation(tmp_path):
    cfg = Config()
    db = CatalogueDB(tmp_path / "cat.db")
    scanner = MagicMock()
    scanner.scan_chat = AsyncMock(return_value={"scanned": 5, "linked": 4, "cancelled": 0})
    enricher = MagicMock()
    enricher.enrich_pending = AsyncMock(return_value={"total": 4, "enriched": 3, "unavailable": 1, "failed": 0})

    result = await catalogue_history(
        chat_id=100,
        cfg=cfg,
        downloader=MagicMock(),
        db=db,
        scanner=scanner,
        enricher=enricher,
        job_id="cat_job_1",
    )
    assert result["status"] == "completed"
    scanner.scan_chat.assert_awaited_once()
    enricher.enrich_pending.assert_awaited_once()


def test_media_categorizer_enforces_taxonomy_and_confidence(mocker):
    cfg = Config()
    cfg.catalogue_categories = ["Music", "Tutorials", "Unsorted"]
    cfg.catalogue_min_confidence = 0.7
    categorizer = MediaCategorizer(cfg)

    mock_client = mocker.patch("ollama.Client").return_value
    mock_client.chat.return_value = {
        "message": {"content": json.dumps({"category": "Tutorials", "confidence": 0.92, "clean_title": "Python Tips"})}
    }
    cat, conf, title = categorizer.categorize_sync({"media_type": "video", "post_text": "Python tutorial"})
    assert cat == "Tutorials"
    assert conf == 0.92
    assert title == "Python Tips"

    mock_client.chat.return_value = {
        "message": {"content": json.dumps({"category": "Music", "confidence": 0.4, "clean_title": "Amb"})}
    }
    cat2, _, _ = categorizer.categorize_sync({"media_type": "audio", "post_text": "???"})
    assert cat2 == "Unsorted"
