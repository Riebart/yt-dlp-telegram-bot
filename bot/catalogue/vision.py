import asyncio
import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import ollama

from bot.catalogue.db import CatalogueDB
from bot.config import Config

log = logging.getLogger("bot.catalogue.vision")

VISION_PROMPT = """
You are analyzing a contact sheet of evenly spaced frames from a video.
Describe what is visually happening in the video in 1-2 plain, concrete sentences
(subjects, setting, clothing, actions, mood) — do NOT focus on OCR or UI text.
Then provide 5-10 concise lowercase visual search tags.

Respond ONLY with a single JSON object (no markdown, no code fences):
{
  "description": "<1-2 sentence visual summary>",
  "tags": ["<tag1>", "<tag2>", "..."]
}
"""


def _resolve_bin(name: str, ffmpeg_location: str | None) -> str:
    if ffmpeg_location:
        candidate = Path(ffmpeg_location)
        if candidate.is_dir():
            candidate = candidate / name
        elif name == "ffprobe":
            candidate = candidate.parent / "ffprobe"
        if candidate.exists():
            return str(candidate)
    return shutil.which(name) or name


def _probe_duration(video_path: Path, ffmpeg_location: str | None = None) -> float:
    ffprobe = _resolve_bin("ffprobe", ffmpeg_location)
    cmd = [
        ffprobe,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    try:
        return max(0.0, float(res.stdout.strip()))
    except (TypeError, ValueError):
        return 0.0


def extract_contact_sheet(
    video_path: Path,
    frame_count: int,
    output_path: Path,
    ffmpeg_location: str | None = None,
) -> Path:
    """Extract `frame_count` evenly spaced frames from `video_path` and tile them into a single JPEG contact sheet."""
    count = max(1, min(16, int(frame_count)))
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)
    ffmpeg = _resolve_bin("ffmpeg", ffmpeg_location)
    duration = _probe_duration(video_path, ffmpeg_location)

    with tempfile.TemporaryDirectory(prefix="vision_frames_") as tmpdir:
        tmp = Path(tmpdir)
        frame_files: list[Path] = []
        for idx in range(count):
            ts = ((idx + 0.5) / count) * duration if duration > 0 else 0.0
            out_frame = tmp / f"frame_{idx:02d}.jpg"
            cmd = [
                ffmpeg,
                "-y",
                "-ss", f"{ts:.3f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=512:-2",
                "-q:v", "4",
                str(out_frame),
            ]
            subprocess.run(cmd, capture_output=True, timeout=30)
            if out_frame.exists() and out_frame.stat().st_size > 0:
                frame_files.append(out_frame)

        if not frame_files:
            raise RuntimeError(f"Could not extract any frames from {video_path}")

        if len(frame_files) == 1:
            shutil.copy2(frame_files[0], output_path)
            return output_path

        tile_cmd = [
            ffmpeg,
            "-y",
            "-i", str(tmp / "frame_%02d.jpg"),
            "-vf", f"tile={cols}x{rows}:padding=4:color=black",
            "-frames:v", "1",
            "-q:v", "4",
            str(output_path),
        ]
        res = subprocess.run(tile_cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not output_path.exists():
            raise RuntimeError(f"ffmpeg contact sheet failed: {res.stderr[-300:]}")
        return output_path


class VisionAnalyzer:
    """Extracts contact sheets via ffmpeg and generates visual descriptions + tags via local Ollama vision models."""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def analyze_video_sync(self, video_path: Path) -> dict[str, Any]:
        if not video_path.exists():
            raise FileNotFoundError(f"Video file not found: {video_path}")

        frame_count = max(1, int(self._cfg.vision_frame_count))
        with tempfile.TemporaryDirectory(prefix="vision_sheet_") as tmpdir:
            sheet_path = Path(tmpdir) / "contact_sheet.jpg"
            extract_contact_sheet(
                video_path=video_path,
                frame_count=frame_count,
                output_path=sheet_path,
                ffmpeg_location=self._cfg.ffmpeg_location,
            )

            client = ollama.Client(host=self._cfg.ollama_host)
            chat_kwargs: dict[str, Any] = {
                "model": self._cfg.ollama_vision_model,
                "messages": [
                    {
                        "role": "user",
                        "content": VISION_PROMPT,
                        "images": [str(sheet_path)],
                    }
                ],
                "options": {"temperature": 0},
            }
            if self._cfg.ollama_keep_alive is not None:
                chat_kwargs["keep_alive"] = self._cfg.ollama_keep_alive

            response = client.chat(**chat_kwargs)
            raw = response["message"]["content"].strip()

        cleaned = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)

        description = ""
        tags: list[str] = []
        try:
            data = json.loads(cleaned)
            if isinstance(data, dict):
                description = str(data.get("description") or "").strip()
                raw_tags = data.get("tags") or []
                if isinstance(raw_tags, list):
                    tags = [str(t).strip().lower() for t in raw_tags if str(t).strip()]
        except json.JSONDecodeError:
            description = cleaned[:1000]

        return {
            "model": self._cfg.ollama_vision_model,
            "frame_count": frame_count,
            "description": description,
            "tags": tags[:15],
            "raw_response": raw[:4000],
        }

    async def analyze_item(self, item: dict[str, Any], db: CatalogueDB) -> dict[str, Any] | None:
        local_path = item.get("local_path")
        if not local_path:
            return None
        video_path = Path(local_path)
        if not video_path.exists():
            self._log.warning("Skipping vision for missing file: %s", video_path)
            return None

        loop = asyncio.get_running_loop()
        result = await asyncio.wait_for(
            loop.run_in_executor(None, self.analyze_video_sync, video_path),
            timeout=self._cfg.vision_timeout,
        )
        db.save_vision_analysis(
            media_item_id=item["id"],
            model=result["model"],
            frame_count=result["frame_count"],
            description=result["description"],
            tags=result["tags"],
            raw_response=result["raw_response"],
        )
        return result
