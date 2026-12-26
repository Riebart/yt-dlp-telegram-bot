import json
import logging
import re
import ollama
from bot.config import Config

log = logging.getLogger("bot.classifier")

class OllamaClassifier:
    """
    Classifies incoming messages into named intents using a local Ollama model.
    """

    SYSTEM_PROMPT = """
/no_think

You are the intent classifier for a Telegram bot.

Identify the user's intent and respond ONLY with a single JSON object.
No prose, no markdown, no code fences.

The default intent if it is unclear, or if only a URL or link is provided
must always be `download`.

Supported intents and their required response shapes:

  {"intent": "download"}
      The message contains a URL pointing to a video on a platform yt-dlp
      supports (YouTube, Reddit, Twitter/X, TikTok, Instagram, Vimeo,
      Twitch, Dailymotion, redgifs, etc.) with no audio-only preference.

  {"intent": "audio"}
      The message contains a URL AND the user explicitly wants audio only —
      e.g. "audio only", "just the audio", "as MP3", "extract audio",
      "download the song", or the URL points to a music/podcast platform
      (SoundCloud, Bandcamp, Mixcloud, etc.)

  {"intent": "large_video_split"}
      The URL points to a very large video (> MAX_SIZE_MB) and the user
      wants to split it into smaller chunks without re-encoding.
      Example: "this file is too big, can you split it?"

  {"intent": "large_video_compress"}
      The URL points to a large video and the user wants it compressed
      to fit within size limits, possibly with quality reduction.
      Example: "compress this video" or "make this file smaller"

  {"intent": "large_video_auto"}
      The URL points to a large video and user wants the bot to decide
      whether to split or compress automatically.
      Example: "this file is too big, do what you think is best"

  {"intent": "report_size"}
      The user wants to know the file size, duration, or details of the
      video BEFORE downloading it. This will unambiguously be identified
      if the user uses the word "stat", or "info", or "probe". But may also
      be indicated if the user uses
      Example: "how big is this?", "size?", "info", "duration", "stat", "info".

  {"intent": "search_catalogue"}
      The message has NO URL and the user wants to search, find, or list
      previously downloaded or catalogued videos/audio by artist, performer,
      tag, genre, visual description, keyword, or duration.
      Example: "find my tutorials", "search for Daft Punk",
      "show me videos of a beach", "what videos do I have of ...".

  {"intent": "catalogue_detail"}
      The message has NO URL and the user asks for catalogue statistics,
      detailed breakdown, counts by tag/category/URL/metadata completeness,
      or "how many videos do I have".
      Example: "catalogue stats", "show catalogue detail", "what are my top tags".

  {"intent": "catalogue_vision"}
      The message has NO URL and the user wants to run vision analysis or
      visual tagging on archived videos.
      Example: "run vision on my last 10 videos", "analyze archived videos".

  {"intent": "catalogue_repair"}
      The message has NO URL and the user wants to retry or repair failed or
      rate-limited metadata fetches.
      Example: "repair catalogue", "retry failed metadata", "fix failed links".

  {"intent": "catalogue_build"}
      The message has NO URL and the user wants to scan chat history and
      build or rebuild the media catalogue.
      Example: "build catalogue", "scan chat history", "index my media".

  {"intent": "unknown", "reply": "<one or two friendly sentences>"}
      Anything else: general chat, questions unrelated to media, non-media URLs
      (news articles, GitHub repos, Google Docs, product pages).

Auto-detection rules for large videos:
- For videos > 60 minutes: recommend split (preserves quality)
- For videos < 10 minutes: recommend compress (faster, good enough)
- For videos 10-60 minutes: offer both options

As new intents are added they will be listed here.
"""

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def _keyword_classify(self, text: str) -> str:
        t = text.lower()
        has_url = bool(re.search(r"https?://", t))
        if not has_url:
            if re.search(r"\b(vision|analyze.{0,15}video|visual.{0,10}tag)\b", t):
                return "catalogue_vision"
            if re.search(r"\b(repair|retry failed|fix failed)\b", t):
                return "catalogue_repair"
            if re.search(r"\b(build|rebuild|scan history|index my)\b", t) and re.search(r"\b(catalogue|catalog|history|media|videos)\b", t):
                return "catalogue_build"
            if re.search(r"\b(detail|stats|status|top tags|how many)\b", t) and re.search(r"\b(catalogue|catalog|tags|videos|media)\b", t):
                return "catalogue_detail"
            if re.search(r"\b(find|search|lookup|show me|list my|what videos)\b", t):
                return "search_catalogue"
        if re.search(r'\b(compress|shrink|make.{0,10}smaller|reduce.{0,10}size)\b', t):
            return "large_video_compress"
        if re.search(r'\b(split|chunk|part|divide)\b', t):
            return "large_video_split"
        if re.search(r'\b(audio|mp3|music|song|podcast|sound)\b', t):
            return "audio"
        if re.search(r'\b(stat|info|probe|size|duration|how big)\b', t):
            return "report_size"
        return "download"

    def classify_sync(self, text: str) -> tuple[str, str]:
        """
        Synchronous — call via run_in_executor.
        Returns (intent, reply).  reply is only set for 'unknown'.
        """
        client = ollama.Client(host=self._cfg.ollama_host)
        chat_kwargs = {
            "model": self._cfg.ollama_model,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user",   "content": text},
            ],
            "options": {"temperature": 0},
            "think": False,
        }
        if self._cfg.ollama_keep_alive is not None:
            chat_kwargs["keep_alive"] = self._cfg.ollama_keep_alive
        response = client.chat(**chat_kwargs)
        raw = response["message"]["content"].strip()
        self._log.debug("Raw response: %r", raw)

        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            self._log.warning("Non-JSON response (%r) — defaulting to 'download'.", raw[:200])
            return "download", ""

        intent = data.get("intent", "unknown")
        reply  = data.get("reply", "Sorry, I can't handle that message.")
        return intent, reply

    async def classify(self, text: str, timeout: int) -> tuple[str, str]:
        """Async wrapper with timeout. Fails open to 'download' on any error."""
        import asyncio
        try:
            return await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, self.classify_sync, text),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            self._log.warning("Timed out after %ds — falling back to keyword classifier.", timeout)
            return self._keyword_classify(text), ""
        except Exception as exc:
            self._log.warning("Error (%s) — falling back to keyword classifier.", exc)
            return self._keyword_classify(text), ""
