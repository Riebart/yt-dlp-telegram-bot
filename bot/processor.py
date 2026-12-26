import logging
import os
import subprocess
import sys
import signal
import time
import json
import threading
import queue
import shlex
from pathlib import Path
from bot import state
from bot.config import Config
from bot.utils import terminate_process_group, track_process, untrack_process

log = logging.getLogger("bot.processor")

class FFmpegProcessor:
    """
    Wraps ffprobe and ffmpeg operations.
    Reusable by any intent handler that needs video processing.
    """

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._log = log

    def binary(self, name: str) -> str:
        if self._cfg.ffmpeg_location:
            return str(Path(self._cfg.ffmpeg_location) / name)
        return name

    def get_duration(self, path: Path) -> float | None:
        """Return video duration in seconds, or None on failure."""
        try:
            result = subprocess.run(
                [
                    self.binary("ffprobe"), "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                self._log.error("ffprobe failed: %s", result.stderr.strip())
                return None
            return float(result.stdout.strip())
        except Exception as exc:
            self._log.error("ffprobe exception: %s", exc)
            return None

    def get_video_bitrate(self, path: Path) -> int | None:
        """
        Return average video bitrate in bps, or None on failure.
        Checks stream bitrate first, falls back to format bitrate.
        """
        try:
            result = subprocess.run(
                [
                    self.binary("ffprobe"), "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=bits_per_second",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True, text=True, timeout=30,
            )
            bitrate_str = result.stdout.strip() if result.returncode == 0 else ""

            if not bitrate_str:
                result = subprocess.run(
                    [
                        self.binary("ffprobe"), "-v", "error",
                        "-show_entries", "format=bit_rate",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        str(path),
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                bitrate_str = result.stdout.strip() if result.returncode == 0 else ""

            if bitrate_str:
                return int(float(bitrate_str.replace(',', '.')))
            return None
        except Exception as exc:
            self._log.error("ffprobe exception: %s", exc)
            return None

    def _check_qsv_available(self) -> bool:
        """Check for existence and read/write access to the Intel QSV device."""
        device = "/dev/dri/renderD128"
        if sys.platform == "linux" and os.path.exists(device):
            if os.access(device, os.R_OK | os.W_OK):
                return True
            self._log.warning(
                "Intel QSV device %s exists but is not readable/writable by the current user.",
                device,
            )
        return False

    def compress_to_size(
        self,
        input_path: Path,
        target_video_bps: int,
        audio_bps: int = 0,
        output_path: Path | None = None,
        progress_callback: callable = None,
        chat_id: int | str | None = None,
        depth: int = 0,
        force_software: bool = False,
        status_callback: callable = None,
    ) -> tuple[bool, Path | None, str]:
        """
        Re-encode input_path using a target video bitrate.
        """
        if depth > 2:
            return False, None, "Maximum compression retry depth exceeded."

        duration = self.get_duration(input_path)
        if duration is None or duration <= 0:
            return False, None, "Could not determine video duration."

        if target_video_bps <= 50_000:
            return False, None, f"Target bitrate too low ({target_video_bps/1000:.0f} kbps)."

        out = output_path or (input_path.parent / f"{input_path.stem}_compressed.mp4")

        use_qsv = False if force_software else self._check_qsv_available()
        if use_qsv:
            self._log.info("Intel QSV hardware acceleration detected and enabled.")
        else:
            if not force_software:
                self._log.warning(
                    "Intel QSV not available (missing or inaccessible /dev/dri/renderD128). "
                    "Falling back to software encoding (libx264)."
                )
                if status_callback:
                    status_callback(
                        "⚠️ Intel QSV unavailable — falling back to software encoding (libx264)."
                    )

        cmd = [
            self.binary("ffmpeg"), "-y",
            "-i", str(input_path),
            "-c:v", "h264_qsv" if use_qsv else "libx264",
            "-preset", "veryfast",
            "-b:v", str(target_video_bps),
            "-maxrate", str(int(target_video_bps * 1.5)),
            "-bufsize", str(target_video_bps * 2),
            "-pix_fmt", "nv12" if use_qsv else "yuv420p",
            "-vf", "scale=w=min(1280\\,iw):h=min(1280\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-movflags", "+faststart",
            "-progress", "pipe:1",
            "-stats_period", "1",
            "-nostats",
        ]

        if audio_bps > 0:
            cmd.extend(["-c:a", "aac", "-b:a", f"{audio_bps//1000}k"])
        else:
            cmd.extend(["-c:a", "copy"])

        cmd.append(str(out))
        self._log.debug("ffmpeg cmd: %s", shlex.join(cmd))

        t0 = time.monotonic()

        # Check cancellation before launch
        if chat_id and chat_id in state.CANCELLATIONS:
            self._log.info("[%s] Cancellation detected before compression for job %s.", input_path.name, chat_id)
            return False, None, "Process was cancelled by user."

        try:
            popen_kwargs = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["preexec_fn"] = os.setsid

            proc = subprocess.Popen(cmd, **popen_kwargs)
            if chat_id:
                track_process(chat_id, proc)
        except Exception as exc:
            return False, None, f"Failed to launch ffmpeg: {exc}"

        out_queue: queue.Queue[str | None] = queue.Queue()

        def _reader() -> None:
            try:
                if proc.stdout:
                    with proc.stdout:
                        for line in proc.stdout:
                            out_queue.put(line)
            except Exception:
                pass
            finally:
                out_queue.put(None)

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        stdout_buffer: list[str] = []
        progress: dict[str, str] = {}
        last_progress_t = 0.0
        max_duration = 1200

        def _process_line(raw_line: str) -> None:
            nonlocal progress, last_progress_t
            stdout_buffer.append(raw_line)
            line_stripped = raw_line.strip()
            if "=" in line_stripped:
                k, _, v = line_stripped.partition("=")
                progress[k.strip()] = v.strip()
            if line_stripped.startswith("progress="):
                try:
                    out_us = int(progress.get("out_time_us", 0))
                    pct = min(out_us / (duration * 1_000_000) * 100, 100.0)
                    size_mib = int(progress.get("total_size", 0)) / 1_048_576
                    speed = progress.get("speed", "?")
                    self._log.info("  %5.1f%%  written=%.2f MiB  speed=%s",
                                   pct, size_mib, speed)
                    now = time.monotonic()
                    if progress_callback and (now - last_progress_t >= 5.0):
                        last_progress_t = now
                        progress_callback(pct, size_mib, speed)
                except Exception:
                    pass
                progress = {}

        try:
            while True:
                if chat_id and chat_id in state.CANCELLATIONS:
                    self._log.info("[%s] Cancellation detected during compression for job %s. Terminating process %d.",
                                   input_path.name, chat_id, proc.pid)
                    terminate_process_group(proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._log.warning("[%s] Process %d did not terminate gracefully after 5s.", input_path.name, proc.pid)
                    return False, None, "Process was cancelled by user."

                if time.monotonic() - t0 > max_duration:
                    self._log.error("[%s] Hard timeout reached (%ds). Terminating process %d.", input_path.name, max_duration, proc.pid)
                    terminate_process_group(proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._log.warning("[%s] Process %d did not terminate gracefully after 5s.", input_path.name, proc.pid)
                    return False, None, "Operation timed out."

                try:
                    line = out_queue.get(timeout=0.2)
                    if line is None:
                        break
                    _process_line(line)
                except queue.Empty:
                    if proc.poll() is not None:
                        break

            # Drain any remaining lines after process exit
            while True:
                try:
                    line = out_queue.get_nowait()
                    if line is None:
                        break
                    _process_line(line)
                except queue.Empty:
                    break

            proc.wait(timeout=5)
        finally:
            if chat_id:
                untrack_process(chat_id, proc)

        output_text = "".join(stdout_buffer)
        elapsed = time.monotonic() - t0

        if proc.returncode != 0:
            if proc.returncode == -signal.SIGTERM or (sys.platform == "win32" and proc.returncode == 1):
                 return False, None, "Process was cancelled by user."

            if use_qsv:
                self._log.warning(
                    "Intel QSV encoding failed (exit %d); falling back to software encoding (libx264).",
                    proc.returncode,
                )
                if status_callback:
                    status_callback(
                        "⚠️ Intel QSV unavailable — falling back to software encoding (libx264)."
                    )
                return self.compress_to_size(
                    input_path,
                    target_video_bps,
                    audio_bps=audio_bps,
                    output_path=output_path,
                    progress_callback=progress_callback,
                    chat_id=chat_id,
                    depth=depth + 1,
                    force_software=True,
                    status_callback=status_callback,
                )

            if "-c:a copy" in " ".join(cmd):
                self._log.warning("ffmpeg copy-audio failed, retrying with aac re-encode...")
                return self.compress_to_size(input_path, target_video_bps, audio_bps=64000,
                                           output_path=output_path, progress_callback=progress_callback,
                                           chat_id=chat_id, depth=depth+1,
                                           force_software=force_software,
                                           status_callback=status_callback)

            # ── Diagnostic block: preserve input and emit debug info ──────────────────
            # 1. Save the input file to a permanent debug location outside tmpdir
            import shutil as _shutil
            debug_dir = Path("/tmp/ytdlp_ffmpeg_debug")
            debug_dir.mkdir(parents=True, exist_ok=True)
            debug_input = debug_dir / input_path.name
            try:
                _shutil.copy2(input_path, debug_input)
            except Exception as _copy_err:
                self._log.warning("ffmpeg debug: could not copy input file: %s", _copy_err)
                debug_input = input_path  # fall back to original path for the command

            # 2. Build the exact debug command referencing the preserved input path
            debug_cmd = cmd.copy()
            # Replace the input path argument (always follows -i) with the preserved path
            try:
                i_idx = debug_cmd.index("-i")
                debug_cmd[i_idx + 1] = str(debug_input)
            except ValueError:
                pass  # -i not found, leave cmd as-is
            # Replace the output path (last element) with a debug output path
            debug_output = debug_dir / f"{input_path.stem}_debug_out.mp4"
            debug_cmd[-1] = str(debug_output)

            debug_cmd_str = shlex.join(debug_cmd)

            # 3. Emit all diagnostic lines at WARNING so they appear at LOG_LEVEL=INFO
            self._log.warning(
                "ffmpeg exited %d. Full output follows:\n%s",
                proc.returncode,
                output_text if output_text else "(no output captured)",
            )
            self._log.warning(
                "ffmpeg debug: input preserved at: %s", debug_input
            )
            self._log.warning(
                "ffmpeg debug: run this command inside the container to reproduce:\n%s",
                debug_cmd_str,
            )
            # ── End diagnostic block ──────────────────────────────────────────────────

            tail = output_text[-500:] if output_text else "Unknown error"
            return False, None, f"ffmpeg exited {proc.returncode}: {tail}"

        return True, out, ""

class LargeVideoSplitter:
    """
    Splits a large video into smaller chunks that fit within size limits.
    """

    def __init__(self, cfg: Config, ffmpeg: FFmpegProcessor) -> None:
        self._cfg = cfg
        self._ffmpeg = ffmpeg
        self._log = logging.getLogger("splitter")
        self._manifest_path = None
        self._chunks = []

    def get_keyframes(self, path: Path) -> list[float]:
        """Return a list of keyframe timestamps using ffprobe."""
        try:
            cmd = [
                self._ffmpeg.binary("ffprobe"), "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "frame=pts_time",
                "-skip_frame", "nokey",
                "-of", "csv=p=0",
                str(path)
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                self._log.warning("ffprobe keyframe check failed: %s", result.stderr.strip())
                return []

            keyframes = []
            for line in result.stdout.splitlines():
                cleaned = line.strip().rstrip(',')
                if not cleaned: continue
                try:
                    keyframes.append(float(cleaned))
                except ValueError:
                    continue
            return sorted(keyframes)
        except Exception as exc:
            self._log.error("Error getting keyframes: %s", exc)
            return []

    def split_video(
        self,
        input_path: Path,
        max_size_mb: float,
        chat_id: int | str | None = None,
    ) -> tuple[list[Path], str]:
        """
        Split input_video into chunks that fit within max_size_mb.
        """
        input_size = input_path.stat().st_size
        max_size_bytes = int(max_size_mb * 1_048_576)

        if input_size <= max_size_bytes:
            return [input_path], ""

        duration = self._ffmpeg.get_duration(input_path)
        if duration is None or duration <= 0:
            return [], "Could not determine video duration."

        keyframes = self.get_keyframes(input_path)
        if not keyframes:
            self._log.warning("No keyframes found, falling back to time-based split.")
            keyframes = [i * 30.0 for i in range(int(duration / 30.0) + 1)]

        bitrate = (input_size * 8) / duration
        target_chunk_duration = (max_size_bytes * 0.9) * 8 / bitrate

        splits = [0.0]
        last_split = 0.0
        for k in keyframes:
            if k - last_split >= target_chunk_duration:
                splits.append(k)
                last_split = k
        if splits[-1] < duration - 1.0:
            splits.append(duration)

        self._log.info("Splitting into %d chunks using keyframes", len(splits) - 1)

        chunks = []
        for i in range(len(splits) - 1):
            start = splits[i]
            end = splits[i+1]
            dur = end - start
            if dur < 0.1: continue

            out_path = input_path.parent / f"{input_path.stem}_part{i+1:03d}.mp4"

            cmd = [
                self._ffmpeg.binary("ffmpeg"), "-y",
                "-ss", str(round(start, 3)),
                "-t", str(round(dur, 3)),
                "-i", str(input_path),
                "-c", "copy",
                "-map", "0",
                "-copyts",
                "-avoid_negative_ts", "make_zero",
                str(out_path),
            ]

            try:
                popen_kwargs = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                }
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kwargs["preexec_fn"] = os.setsid

                proc = subprocess.Popen(cmd, **popen_kwargs)
                if chat_id: track_process(chat_id, proc)

                out_queue = queue.Queue()
                def reader():
                    try:
                        with proc.stdout:
                            for line in proc.stdout:
                                out_queue.put(line)
                    except Exception:
                        pass
                    finally:
                        out_queue.put(None)

                reader_thread = threading.Thread(target=reader, daemon=True)
                reader_thread.start()

                stdout_buffer = []
                max_duration = 1200
                start_time = time.monotonic()

                while True:
                    try:
                        # Use wait with a small timeout to avoid busy-waiting and check status
                        proc.wait(timeout=0.1)
                        break # Process finished naturally
                    except subprocess.TimeoutExpired:
                        # Process still running, check overall timeout
                        if time.monotonic() - start_time > max_duration:
                            self._log.error("[%s] Hard timeout reached (5m). Terminating process %d.", input_path.name, proc.pid)
                            terminate_process_group(proc.pid)
                            if proc.stdout: proc.stdout.close()
                            if chat_id: untrack_process(chat_id, proc)
                            return [], "Operation timed out."

                        # Drain pipe to prevent deadlock
                        try:
                            while True:
                                line = out_queue.get_nowait()
                                if line is None: break
                                print(f"[FFmpeg Split] {line.strip()}", flush=True)
                                stdout_buffer.append(line)
                        except queue.Empty:
                            pass

                        if chat_id and chat_id in state.CANCELLATIONS:
                            self._log.info("[%s] Cancellation detected during splitting for job %s. Terminating process %d.",
                                           input_path.name, chat_id, proc.pid)
                            terminate_process_group(proc.pid)
                            if proc.stdout: proc.stdout.close()
                            try:
                                proc.wait(timeout=5)
                                self._log.info("[%s] Process %d terminated successfully after cancellation.", input_path.name, proc.pid)
                            except subprocess.TimeoutExpired:
                                self._log.warning("[%s] Process %d did not terminate gracefully after 5s.", input_path.name, proc.pid)
                            if chat_id: untrack_process(chat_id, proc)
                            return [], "Process was cancelled by user."


                if chat_id: untrack_process(chat_id, proc)

                if proc.returncode == 0 and out_path.exists():
                    chunks.append(out_path)
                elif proc.returncode != 0:
                    if proc.returncode == -signal.SIGTERM or (sys.platform == "win32" and proc.returncode == 1):
                         return [], "Process was cancelled by user."

                    err_msg = "".join(stdout_buffer)[-500:]
                    return [], f"FFmpeg failed at part {i+1}: {err_msg}"
            except Exception as e:
                return [], str(e)
        manifest_path = input_path.parent / f"{input_path.stem}_split_manifest.json"
        self._generate_manifest(manifest_path, chunks, input_path)
        self._chunks = chunks
        return chunks, ""

    def _generate_manifest(self, manifest_path: Path, chunks: list[Path], original: Path) -> None:
        total_size = sum(c.stat().st_size for c in chunks)
        manifest = {
            "original_file": str(original),
            "original_size_bytes": original.stat().st_size,
            "total_size_bytes": total_size,
            "total_duration_seconds": self._ffmpeg.get_duration(original) or 0,
            "split_into": len(chunks),
            "chunks": [
                {
                    "file": str(chunk.name),
                    "size_bytes": chunk.stat().st_size,
                    "size_mb": chunk.stat().st_size / 1_048_576,
                }
                for chunk in sorted(chunks, key=lambda p: p.name)
            ],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=2)

        playlist_path = manifest_path.with_suffix(".txt")
        with open(playlist_path, "w") as f:
            for chunk in sorted(chunks, key=lambda p: p.name):
                f.write(f"file '{chunk.name}'\n")
