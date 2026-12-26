import re
from typing import Any

HASHTAG_RE = re.compile(r"#([A-Za-z0-9_][A-Za-z0-9_\-]{0,48})")
BRACKET_RE = re.compile(r"\[([^\[\]\r\n]{1,48})\]")
LABELED_LINE_RE = re.compile(
    r"^(?:tags?|genres?|categories|category|facets?)\s*:\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def _normalize_tag(raw: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip().lower())
    cleaned = cleaned.strip("#[]().,;:/\\")
    if not cleaned or len(cleaned) < 2 or cleaned.isdigit():
        return None
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return None
    return cleaned


def extract_post_facets(post_text: str | None) -> list[str]:
    """Deterministically extract genre/tag facets from Telegram media post text."""
    if not post_text:
        return []

    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        tag = _normalize_tag(val)
        if tag and tag not in seen:
            seen.add(tag)
            found.append(tag)

    for m in HASHTAG_RE.findall(post_text):
        _add(m.replace("_", " "))

    for m in BRACKET_RE.findall(post_text):
        # Skip technical markers like [1080p] or [part 1/2]
        if re.match(r"^(?:\d+p|part\s*\d+(?:/\d+)?)$", m.strip(), re.IGNORECASE):
            continue
        for piece in re.split(r"[,/|]+", m):
            _add(piece)

    for m in LABELED_LINE_RE.findall(post_text):
        for piece in re.split(r"[,;|/]+", m):
            _add(piece)

    return found


def extract_metadata_facets(
    meta: dict[str, Any] | None,
) -> tuple[list[str], int | None, str | None]:
    """Extract normalized tags, age_limit, and extractor from yt-dlp metadata."""
    if not meta:
        return [], None, None

    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if not isinstance(val, str):
            return
        tag = _normalize_tag(val)
        if tag and tag not in seen:
            seen.add(tag)
            found.append(tag)

    for key in ("tags", "categories", "cast", "performers"):
        vals = meta.get(key)
        if isinstance(vals, list):
            for v in vals:
                _add(v)
        elif isinstance(vals, str):
            for piece in re.split(r"[,;|]+", vals):
                _add(piece)

    if meta.get("series"):
        _add(meta.get("series"))

    age_raw = meta.get("age_limit")
    age_limit: int | None = None
    if isinstance(age_raw, int):
        age_limit = age_raw
    elif isinstance(age_raw, str) and age_raw.isdigit():
        age_limit = int(age_raw)

    extractor = meta.get("extractor")
    return found, age_limit, (str(extractor) if extractor else None)


def merge_facets(*tag_lists: list[str]) -> list[str]:
    """Order-preserving deduplicated merge of tag lists."""
    merged: list[str] = []
    seen: set[str] = set()
    for tags in tag_lists:
        for t in tags or []:
            norm = _normalize_tag(t)
            if norm and norm not in seen:
                seen.add(norm)
                merged.append(norm)
    return merged
