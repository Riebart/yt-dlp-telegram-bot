import os
import logging

log = logging.getLogger("bot.config")

class Config:
    """All configuration loaded from environment variables."""

    def __init__(self) -> None:
        self.bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.allowed_chat_ids: set[int] = set()
        allowed = os.environ.get("ALLOWED_CHAT_IDS")
        if allowed and allowed.strip():
            try:
                self.allowed_chat_ids = {int(x.strip()) for x in allowed.split(",")}
            except ValueError:
                log.error("Invalid ALLOWED_CHAT_IDS format. Expected comma-separated integers.")

        self.download_timeout: int = int(os.environ.get("DOWNLOAD_TIMEOUT", "3600"))
        self.max_size_mb: float = float(os.environ.get("MAX_SIZE_MB", "50"))
        self.compress_mb: float = float(os.environ.get("COMPRESS_MB", "40"))
        self.min_video_bitrate_kbps: int = int(os.environ.get("MIN_VIDEO_BITRATE_KBPS", "250"))
        self.audio_bps: int = int(os.environ.get("AUDIO_BPS", "128000"))

        self.preflight_duration_min: int = int(os.environ.get("PREFLIGHT_DURATION_MIN", "30"))
        self.ffmpeg_location: str | None = os.environ.get("FFMPEG_LOCATION")
        self.save_dir: str | None = os.environ.get("SAVE_DIR")

        # Ollama Config
        self.ollama_model: str = os.environ.get("OLLAMA_MODEL", "qwen3.5:0.8b")
        self.ollama_tcp_host: str = os.environ.get("OLLAMA_LISTEN_TCP_HOST", "127.0.0.1")
        self.ollama_tcp_port: str = os.environ.get("OLLAMA_LISTEN_TCP_PORT", "11434")
        self.ollama_host: str = os.environ.get("OLLAMA_HOST", f"http://{self.ollama_tcp_host}:{self.ollama_tcp_port}")
        self.ollama_timeout: int = int(os.environ.get("OLLAMA_TIMEOUT", "30"))
        keep_alive_raw = os.environ.get("OLLAMA_KEEP_ALIVE", "").strip()
        if not keep_alive_raw:
            self.ollama_keep_alive: str | int | None = None
        elif keep_alive_raw.lstrip("-").isdigit():
            self.ollama_keep_alive = int(keep_alive_raw)
        else:
            self.ollama_keep_alive = keep_alive_raw

        # Vision Metadata Extraction Config
        self.ollama_vision_model: str = os.environ.get("OLLAMA_VISION_MODEL", "qwen3-vl:2b")
        self.vision_enabled: bool = os.environ.get("VISION_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
        self.vision_frame_count: int = int(os.environ.get("VISION_FRAME_COUNT", "4"))
        self.vision_timeout: int = int(os.environ.get("VISION_TIMEOUT", "120"))

        self.log_level: str = os.environ.get("LOG_LEVEL", "INFO")

        # Catalogue & MTProto History Config
        self.catalogue_db_path: str = os.environ.get("CATALOGUE_DB_PATH", "data/catalogue.db")
        api_id_raw = os.environ.get("TELEGRAM_API_ID", "").strip()
        self.telegram_api_id: int | None = int(api_id_raw) if api_id_raw.isdigit() else None
        self.telegram_api_hash: str | None = os.environ.get("TELEGRAM_API_HASH") or None
        self.telegram_session_path: str = os.environ.get("TELEGRAM_SESSION_PATH", "data/telethon.session")
        self.archive_dir: str | None = os.environ.get("ARCHIVE_DIR") or self.save_dir
        raw_cats = os.environ.get("CATALOGUE_CATEGORIES", "Music,Tutorials,Comedy,News,Clips,Unsorted")
        self.catalogue_categories: list[str] = [c.strip() for c in raw_cats.split(",") if c.strip()] or ["Unsorted"]
        self.catalogue_min_confidence: float = float(os.environ.get("CATALOGUE_MIN_CONFIDENCE", "0.7"))

    def validate(self) -> None:
        """Validate critical configuration."""
        if not self.bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN environment variable is required.")

    def log_startup(self) -> None:
        """Log the current configuration at startup."""
        log.info("yt-dlp Telegram bot starting")
        log.info("MAX_SIZE_MB=%s, COMPRESS_MB=%s", self.max_size_mb, self.compress_mb)
        log.info(
            "OLLAMA_MODEL=%s, OLLAMA_HOST=%s, OLLAMA_KEEP_ALIVE=%s",
            self.ollama_model,
            self.ollama_host,
            self.ollama_keep_alive if self.ollama_keep_alive is not None else "server-default",
        )
        log.info(
            "VISION_ENABLED=%s, OLLAMA_VISION_MODEL=%s, VISION_FRAME_COUNT=%s",
            self.vision_enabled,
            self.ollama_vision_model,
            self.vision_frame_count,
        )
        if not self.allowed_chat_ids:
            log.warning("ALLOWED_CHAT_IDS not set — ANY user can trigger downloads!")
