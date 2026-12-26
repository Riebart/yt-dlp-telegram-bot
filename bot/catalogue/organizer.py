import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import ollama

from bot.catalogue.db import CatalogueDB
from bot.config import Config
from bot.processor import FFmpegProcessor

log = logging.getLogger("bot.catalogue.organizer")

SAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n]+')


def _sanitize_filename(name: str, max_len: int = 100) -> str:
    cleaned = SAFE_FILENAME_RE.sub("_", (name or "untitled").strip()).strip(" .")
    return (cleaned or "untitled")[:max_len]


class MediaCategorizer:
    """Categorizes catalogued media into a fixed taxonomy using local Ollama."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def _build_prompt(self) -> str:
        cats = ", ".join(self._cfg.catalogue_categories)
        return (
            "/no_think\n"
            "You categorize archived videos/audio into exactly one allowed category.\n"
            f"Allowed categories: [{cats}]\n"
            "Respond ONLY with a single JSON object (no markdown, no prose):\n"
            '{"category": "<one allowed category>", "confidence": 0.0-1.0, "clean_title": "<short clean title>"}'
        )

    def categorize_sync(self, item: dict[str, Any]) -> tuple[str, float, str]:
        meta = {}
        if item.get("metadata_json"):
            try:
                meta = json.loads(item["metadata_json"])
            except json.JSONDecodeError:
                meta = {}

        extracted_tags = []
        if item.get("tags_json"):
            try:
                extracted_tags = json.loads(item["tags_json"])
            except json.JSONDecodeError:
                extracted_tags = []

        payload = {
            "media_type": item.get("media_type"),
            "file_name": item.get("file_name"),
            "post_text": (item.get("post_text") or "")[:500],
            "facets": extracted_tags[:25],
            "age_limit": item.get("age_limit") or meta.get("age_limit"),
            "extractor": item.get("extractor") or meta.get("extractor"),
            "title": meta.get("title"),
            "uploader": meta.get("uploader") or meta.get("channel"),
            "tags": meta.get("tags", [])[:15],
            "categories": meta.get("categories", []),
            "description": (meta.get("description") or "")[:500],
        }

        client = ollama.Client(host=self._cfg.ollama_host)
        response = client.chat(
            model=self._cfg.ollama_model,
            messages=[
                {"role": "system", "content": self._build_prompt()},
                {"role": "user", "content": json.dumps(payload)},
            ],
            options={"temperature": 0},
            think=False,
            keep_alive=0,
        )
        raw = response["message"]["content"].strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)

        fallback_title = _sanitize_filename(meta.get("title") or item.get("file_name") or f"media_{item.get('media_message_id')}")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return "Unsorted", 0.0, fallback_title

        category = data.get("category", "Unsorted")
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0

        clean_title = _sanitize_filename(data.get("clean_title") or fallback_title)
        if category not in self._cfg.catalogue_categories or confidence < self._cfg.catalogue_min_confidence:
            return "Unsorted", confidence, clean_title
        return category, confidence, clean_title

    async def categorize_pending(self, chat_id: int, db: CatalogueDB) -> dict[str, int]:
        items = db.get_uncategorized_items(chat_id, limit=2000)
        loop = asyncio.get_running_loop()
        counts: dict[str, int] = {}
        for item in items:
            cat, conf, _ = await loop.run_in_executor(None, self.categorize_sync, item)
            db.update_category(item["id"], cat, conf)
            counts[cat] = counts.get(cat, 0) + 1
        return counts


class MediaOrganizer:
    """Downloads catalogued media via Telethon and sorts it into category folders locally."""

    def __init__(self, cfg: Config, ffmpeg: FFmpegProcessor | None = None) -> None:
        self._cfg = cfg
        self._ffmpeg = ffmpeg or FFmpegProcessor(cfg)
        self._log = log

    def concat_parts(self, part_paths: list[Path], output_path: Path) -> bool:
        list_file = output_path.with_suffix(".concat.txt")
        try:
            with open(list_file, "w", encoding="utf-8") as fh:
                for p in sorted(part_paths, key=lambda x: x.name):
                    fh.write(f"file '{p.resolve()}'\n")
            cmd = [
                self._ffmpeg.binary("ffmpeg"),
                "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(list_file),
                "-c", "copy",
                str(output_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            return res.returncode == 0 and output_path.exists()
        finally:
            if list_file.exists():
                list_file.unlink(missing_ok=True)
