import asyncio
import json
import logging
import re
from typing import Any

import ollama

from bot.catalogue.db import CatalogueDB
from bot.config import Config

log = logging.getLogger("bot.catalogue.search")

STOP_WORDS = {
    "a", "an", "the", "my", "me", "find", "search", "show", "list", "get",
    "for", "of", "in", "on", "to", "with", "from", "all", "any", "videos",
    "video", "audio", "clips", "clip", "files", "file", "catalogue", "catalog",
}

NL_MODIFIER_RE = re.compile(
    r"\b(longest|oldest|newest|shortest|audio|mp3|nsfw|18\+|adult|youtube|instagram|reddit|tiktok|twitter|top\s+\d+)\b",
    re.IGNORECASE,
)

QUERY_SYSTEM_PROMPT = """
/no_think

You convert a user's natural language search query over a media archive into a JSON filter object.
Respond ONLY with a single JSON object (no markdown, no prose):
{
  "keywords": ["<artist, performer, title, or free-text terms>"],
  "tags": ["<genre or hashtag facets, lowercase>"],
  "media_type": "video" | "audio" | null,
  "extractor": "<site name if mentioned, else null>",
  "age_limit_min": <integer like 18 if adult/NSFW requested, else null>,
  "sort": "newest" | "oldest" | "longest",
  "limit": <integer 1-20, default 10>
}
Put names, artists, performers, or general words in "keywords". Keep "tags" for explicit genres/tags.
"""


def _fallback_parse(query: str) -> dict[str, Any]:
    tokens = re.findall(r"[A-Za-z0-9_#-]+", query or "")
    tags = [t.lstrip("#").lower() for t in tokens if t.startswith("#") and len(t) > 1]
    keywords = [
        t.lower()
        for t in tokens
        if not t.startswith("#") and t.lower() not in STOP_WORDS and len(t) >= 2
    ]
    return {
        "keywords": keywords[:6],
        "tags": tags[:6],
        "media_type": None,
        "extractor": None,
        "age_limit_min": None,
        "sort": "newest",
        "limit": 10,
    }


def _is_simple_query(query: str) -> bool:
    tokens = re.findall(r"[A-Za-z0-9_#-]+", query or "")
    return 1 <= len(tokens) <= 2 and not NL_MODIFIER_RE.search(query or "")


class CatalogueSearcher:
    """Natural language + free-text search over CatalogueDB powered by local Ollama."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def parse_query_sync(self, query: str) -> dict[str, Any]:
        if _is_simple_query(query):
            return _fallback_parse(query)
        try:
            client = ollama.Client(host=self._cfg.ollama_host)
            chat_kwargs = {
                "model": self._cfg.ollama_model,
                "messages": [
                    {"role": "system", "content": QUERY_SYSTEM_PROMPT},
                    {"role": "user", "content": query},
                ],
                "options": {"temperature": 0},
                "think": False,
            }
            if self._cfg.ollama_keep_alive is not None:
                chat_kwargs["keep_alive"] = self._cfg.ollama_keep_alive
            response = client.chat(**chat_kwargs)
            raw = response["message"]["content"].strip()
            raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
            raw = re.sub(r"\s*```$", "", raw)
            data = json.loads(raw)
            if not isinstance(data, dict):
                return _fallback_parse(query)
        except Exception as exc:
            self._log.warning("Query parse fallback (%s) for %r", exc, query)
            return _fallback_parse(query)

        keywords = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()]
        tags = [str(t).strip().lstrip("#").lower() for t in (data.get("tags") or []) if str(t).strip()]
        media_type = data.get("media_type")
        if media_type not in ("video", "audio"):
            media_type = None
        extractor = str(data["extractor"]).strip() if data.get("extractor") else None
        age_raw = data.get("age_limit_min")
        age_limit_min = int(age_raw) if isinstance(age_raw, int) else None
        sort = data.get("sort") if data.get("sort") in ("newest", "oldest", "longest") else "newest"
        try:
            limit = max(1, min(20, int(data.get("limit") or 10)))
        except (TypeError, ValueError):
            limit = 10

        return {
            "keywords": keywords,
            "tags": tags,
            "media_type": media_type,
            "extractor": extractor,
            "age_limit_min": age_limit_min,
            "sort": sort,
            "limit": limit,
        }

    async def search(
        self,
        chat_id: int,
        query: str,
        db: CatalogueDB,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        filters = await loop.run_in_executor(None, self.parse_query_sync, query)
        items = db.search_media(
            chat_id=chat_id,
            keywords=filters["keywords"],
            tags=filters["tags"],
            media_type=filters["media_type"],
            extractor=filters["extractor"],
            age_limit_min=filters["age_limit_min"],
            sort=filters["sort"],
            limit=filters["limit"],
        )
        # If strict LLM-parsed filters returned nothing, fall back to raw free-text tokens
        # without any LLM-inferred extractor/media_type/age_limit constraints.
        if not items:
            raw_filters = _fallback_parse(query)
            combined = list(dict.fromkeys(raw_filters["keywords"] + raw_filters["tags"]))
            if combined:
                items = db.search_media(
                    chat_id=chat_id,
                    keywords=combined,
                    sort=filters["sort"],
                    limit=filters["limit"],
                )
        return filters, items

    @staticmethod
    def format_results(query: str, items: list[dict[str, Any]]) -> str:
        if not items:
            return f"🔎 No catalogue matches found for: `{query}`"

        lines = [f"🔎 *Catalogue results for:* `{query}` ({len(items)} shown)\n"]
        for idx, item in enumerate(items, 1):
            meta = {}
            if item.get("metadata_json"):
                try:
                    meta = json.loads(item["metadata_json"])
                except json.JSONDecodeError:
                    meta = {}

            title = (
                meta.get("title")
                or item.get("file_name")
                or (item.get("post_text") or "").splitlines()[0][:60]
                or f"Message #{item['media_message_id']}"
            )
            title = str(title).replace("*", "").replace("_", " ").replace("`", "'")[:70]

            tags = []
            if item.get("tags_json"):
                try:
                    tags = json.loads(item["tags_json"])[:5]
                except json.JSONDecodeError:
                    tags = []

            parts = [f"{idx}. *{title}*"]
            meta_bits = [item.get("media_type", "media")]
            if item.get("extractor"):
                meta_bits.append(str(item["extractor"]))
            if meta.get("duration"):
                dur = int(meta["duration"])
                meta_bits.append(f"{dur // 60}m{dur % 60:02d}s")
            meta_bits.append(f"msg #{item['media_message_id']}")
            parts.append("   " + " | ".join(meta_bits))
            if tags:
                parts.append("   Tags: " + ", ".join(tags))
            if item.get("source_url"):
                parts.append(f"   {item['source_url']}")
            lines.append("\n".join(parts))

        return "\n\n".join(lines)[:4000]
