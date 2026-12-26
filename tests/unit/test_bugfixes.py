import asyncio
import io
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import Config
from bot.handlers.audio import AudioIntentHandler
from bot.handlers.report import ReportSizeIntentHandler
from bot.processor import FFmpegProcessor
from bot.router import BotRouter
from bot.state import ACTIVE_PROCESSES, CANCELLATIONS, URL_CACHE, USER_JOBS
from bot.utils import markdown_escape


def test_markdown_escape_legacy_v1():
    assert markdown_escape("My_Video*Title`[1]") == r"My\_Video\*Title\`\[1]"
    # Legacy Markdown v1 must not escape punctuation like . - ( ) !
    assert markdown_escape("Video.Title-(2026)!") == "Video.Title-(2026)!"


def test_qsv_unavailable_when_device_not_accessible(mocker):
    cfg = Config()
    proc = FFmpegProcessor(cfg)
    mocker.patch.object(sys, "platform", "linux")
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("os.access", return_value=False)
    assert proc._check_qsv_available() is False


def test_qsv_runtime_failure_falls_back_to_software_with_notice(tmp_path, mocker):
    cfg = Config()
    ffmpeg = FFmpegProcessor(cfg)
    inp = tmp_path / "video.mp4"
    inp.write_bytes(b"fake")

    mocker.patch.object(ffmpeg, "get_duration", return_value=60.0)
    mocker.patch.object(ffmpeg, "_check_qsv_available", return_value=True)

    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append(cmd)
        p = MagicMock()
        p.pid = 12345
        if "h264_qsv" in cmd:
            p.stdout = io.StringIO("QSV init error\n")
            p.returncode = 1
        else:
            p.stdout = io.StringIO("out_time_us=30000000\ntotal_size=1048576\nspeed=2.0x\nprogress=end\n")
            p.returncode = 0
        p.poll.return_value = p.returncode
        p.wait.return_value = p.returncode
        return p

    mocker.patch("subprocess.Popen", side_effect=fake_popen)

    notices = []
    progress_updates = []

    ok, out, err = ffmpeg.compress_to_size(
        inp,
        500_000,
        audio_bps=128_000,
        progress_callback=lambda pct, sz, spd: progress_updates.append((pct, sz, spd)),
        chat_id="job_test_qsv",
        status_callback=notices.append,
    )

    assert ok is True
    assert err == ""
    assert len(calls) == 2
    assert "h264_qsv" in calls[0]
    assert "libx264" in calls[1]
    assert any("QSV unavailable" in n for n in notices)
    assert len(progress_updates) >= 1


@pytest.mark.asyncio
async def test_router_passes_override_action_for_explicit_intents():
    cfg = Config()
    cfg.allowed_chat_ids = set()
    classifier = MagicMock()
    classifier.classify = AsyncMock(return_value=("large_video_compress", ""))
    dl_handler = MagicMock()
    dl_handler.handle = AsyncMock()

    router = BotRouter(cfg, classifier, {"large_video_compress": dl_handler})

    update = MagicMock()
    update.message.chat_id = 100
    update.message.message_id = 1
    update.message.from_user.username = "tester"
    update.message.text = "compress https://example.com/v"
    update.message.caption = None
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()
    update.message.reply_text = AsyncMock(return_value=status_msg)

    with patch("asyncio.sleep", new=AsyncMock()):
        await router.handle_message(update, MagicMock())

    dl_handler.handle.assert_awaited_once_with(
        update.message,
        pytest.approx(update.message) if False else dl_handler.handle.call_args.args[1],
        "compress https://example.com/v",
        override_action="large_video_compress",
    )


@pytest.mark.asyncio
async def test_router_cancel_callback_works_without_url_cache():
    cfg = Config()
    cfg.allowed_chat_ids = {100}
    router = BotRouter(cfg, MagicMock(), {})

    job_id = "job_active_999"
    CANCELLATIONS.discard(job_id)
    URL_CACHE.pop(job_id, None)

    update = MagicMock()
    query = MagicMock()
    query.message.chat_id = 100
    query.data = f"cn:{job_id}"
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update.callback_query = query

    await router.handle_callback(update, MagicMock())

    assert job_id in CANCELLATIONS
    query.edit_message_text.assert_awaited_once_with("❌ Action cancelled.")
    CANCELLATIONS.discard(job_id)


@pytest.mark.asyncio
async def test_router_enforces_auth_on_callback_and_cancel():
    cfg = Config()
    cfg.allowed_chat_ids = {100}
    router = BotRouter(cfg, MagicMock(), {})

    # Unauthorized callback
    cb_update = MagicMock()
    cb_update.callback_query.message.chat_id = 999
    cb_update.callback_query.answer = AsyncMock()
    cb_update.callback_query.edit_message_text = AsyncMock()
    await router.handle_callback(cb_update, MagicMock())
    cb_update.callback_query.answer.assert_awaited_once_with(
        "⛔ You are not authorised to use this bot.", show_alert=True
    )
    cb_update.callback_query.edit_message_text.assert_not_called()

    # Unauthorized /cancel
    cancel_update = MagicMock()
    cancel_update.message.chat_id = 999
    cancel_update.message.reply_text = AsyncMock()
    await router.handle_cancel(cancel_update, MagicMock())
    cancel_update.message.reply_text.assert_awaited_once_with(
        "⛔ You are not authorised to use this bot."
    )


@pytest.mark.asyncio
async def test_report_uses_legacy_markdown_bold():
    cfg = Config()
    downloader = MagicMock()
    downloader.get_info_sync.return_value = (
        True,
        "",
        {"title": "Test.Video", "duration": 120, "filesize": 10 * 1_048_576},
    )
    handler = ReportSizeIntentHandler(cfg, downloader)
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()

    await handler.send_report(status_msg, "https://example.com/v")

    sent_text = status_msg.edit_text.call_args.args[0]
    assert "**Duration**" not in sent_text
    assert "**Size**" not in sent_text
    assert "*Duration*" in sent_text
    assert "*Size*" in sent_text
    assert "Test.Video" in sent_text


@pytest.mark.asyncio
async def test_audio_handler_tracks_and_cleans_up_job():
    cfg = Config()
    downloader = MagicMock()
    downloader.get_info_sync.return_value = (True, "", {"duration": 60, "filesize": 1_000_000})
    downloader.download_audio_sync.return_value = (False, "Download cancelled by user", {})

    handler = AudioIntentHandler(cfg, downloader)
    message = MagicMock()
    message.chat_id = 555
    message.message_id = 10
    status_msg = MagicMock()
    status_msg.message_id = 11
    status_msg.edit_text = AsyncMock()
    message.reply_text = AsyncMock(return_value=status_msg)

    context = MagicMock()
    context.bot.send_chat_action = AsyncMock()

    await handler.handle(message, context, "audio https://example.com/song")

    # Job should be cleaned up in finally
    assert len(USER_JOBS.get(555, set())) == 0
    # Cancel keyboard should have been attached on initial status_msg
    assert message.reply_text.call_args.kwargs.get("reply_markup") is not None
