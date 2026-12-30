# -*- coding: utf-8 -*-
"""
FFmpeg zero-transcode (-c copy) live stream recorder for Douyin live rooms.
Supports FLV/HLS pull streams, crash-safe fragmented MP4 / TS / FLV output,
graceful 'q' stdin shutdown, and real-time duration / file size telemetry.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from app.paths import detect_ffmpeg_binary, detect_ffprobe_binary, get_default_recordings_dir

QUALITY_PRIORITY: dict[str, tuple[str, ...]] = {
    "FULL_HD1": ("FULL_HD1", "ORIGIN", "HD1", "SD1", "SD2"),
    "HD1": ("HD1", "FULL_HD1", "SD1", "SD2"),
    "SD1": ("SD1", "HD1", "SD2", "FULL_HD1"),
    "SD2": ("SD2", "SD1", "HD1", "FULL_HD1"),
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)


def _sanitize_filename(text: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|$`\r\n\t]+', "_", str(text or ""))
    return cleaned[:40].strip(" ._") or "douyin_live"


def _format_bytes(size: int) -> str:
    n = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return "0 B"


def _is_public_ip(ip_obj: Any) -> bool:
    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_safe_stream_url(url: str, allow_loopback: bool = False) -> bool:
    u = str(url or "").strip()
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return bool(allow_loopback)
    try:
        ip = ipaddress.ip_address(host)
        if allow_loopback and ip.is_loopback:
            return True
        return _is_public_ip(ip)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0]
            try:
                ip = ipaddress.ip_address(addr)
                if allow_loopback and ip.is_loopback:
                    continue
                if not _is_public_ip(ip):
                    return False
            except ValueError:
                return False
    except Exception:
        if host.endswith((".local", ".internal", ".localhost")):
            return False
    return True


def _clean_header_value(val: str) -> str:
    return re.sub(r"[\r\n\x00]+", "", str(val or "")).strip()


def select_stream_pair(stream_urls: dict[str, Any], quality: str = "FULL_HD1") -> tuple[str, str, str]:
    """
    Pick the best playable stream URL (plus optional paired audio HLS URL for split
    video+audio manifests such as YouTube Live HLS).
    Returns: (video_or_muxed_url, audio_url_or_empty, resolved_quality_label)
    """
    if not isinstance(stream_urls, dict):
        return "", "", ""
    flv_map = stream_urls.get("flv") or {}
    hls_map = stream_urls.get("hls") or {}
    hls_audio_map = stream_urls.get("hls_audio") or {}
    default_audio = str(stream_urls.get("default_audio") or "").strip()
    order = QUALITY_PRIORITY.get(str(quality or "FULL_HD1").upper(), QUALITY_PRIORITY["FULL_HD1"])

    for q in order:
        if isinstance(flv_map, dict) and flv_map.get(q):
            return str(flv_map[q]), "", f"{q} (FLV)"
    if isinstance(flv_map, dict):
        for k, v in flv_map.items():
            if v:
                return str(v), "", f"{k} (FLV)"

    # Strictly pair per-tier audio only (never attach split default_audio onto a muxed lower tier!)
    for q in order:
        if isinstance(hls_map, dict) and hls_map.get(q):
            aud = str(hls_audio_map.get(q) or "") if isinstance(hls_audio_map, dict) else ""
            return str(hls_map[q]), aud, f"{q} (HLS)"
    if isinstance(hls_map, dict):
        for k, v in hls_map.items():
            if v:
                aud = str(hls_audio_map.get(k) or "") if isinstance(hls_audio_map, dict) else ""
                return str(v), aud, f"{k} (HLS)"

    fallback = str(stream_urls.get("default") or "")
    return fallback, (default_audio if fallback else ""), ("DEFAULT" if fallback else "")


def select_stream_url(stream_urls: dict[str, Any], quality: str = "FULL_HD1") -> tuple[str, str]:
    """
    Pick the best playable stream URL (FLV preferred over HLS for fast start)
    from extracted live room stream_url metadata.
    Returns: (url, resolved_quality_label)
    """
    url, _aud, label = select_stream_pair(stream_urls, quality)
    return url, label


def check_ffmpeg_status(preferred_path: str = "") -> dict[str, Any]:
    binary = detect_ffmpeg_binary(preferred_path)
    if not binary:
        return {
            "available": False,
            "path": "",
            "version": "",
            "error": "未检测到 ffmpeg.exe，请在录制设置中指定路径或安装 FFmpeg 至系统 PATH。",
        }
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.run(
            [binary, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creation_flags,
        )
        first_line = (proc.stdout or proc.stderr or "").splitlines()[0] if (proc.stdout or proc.stderr) else ""
        return {
            "available": proc.returncode == 0,
            "path": binary,
            "version": first_line.strip(),
            "error": "" if proc.returncode == 0 else "FFmpeg 执行异常",
        }
    except Exception as exc:
        return {"available": False, "path": binary, "version": "", "error": str(exc)}


class FFmpegRecorder:
    """Manages one FFmpeg recording subprocess for a single live room."""

    def __init__(
        self,
        live_id: str,
        on_log: Callable[[str], None] | None = None,
        on_start: Callable[[dict[str, Any]], int | None] | None = None,
        on_finish: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.live_id = str(live_id)
        self._on_log = on_log
        self._on_start = on_start
        self._on_finish = on_finish
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stop_requested = False

        self._started_at: float | None = None
        self._output_path: Path | None = None
        self._recording_path: Path | None = None
        self._active_rec_id: int | None = None
        self._quality_used: str = ""
        self._format_used: str = "mp4"
        self._last_error: str = ""
        self._segments_count: int = 0
        self._last_saved_path: str = ""
        self._stderr_tail: list[str] = []

    def is_recording(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(
        self,
        stream_url: str,
        anchor_name: str = "",
        save_dir: str = "",
        ffmpeg_path: str = "",
        fmt: str = "mp4",
        quality_label: str = "",
        use_system_proxy: bool = False,
        referer: str = "https://live.douyin.com/",
        audio_stream_url: str = "",
        extra_headers: dict[str, str] | None = None,
        user_agent: str = "",
        allow_loopback_test: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self.is_recording():
                return {"ok": True, "already_recording": True, "status": self.status()}
            if self.is_finalizing():
                self._last_error = "上一场录制正在无损封装为 MP4，请稍候片刻再开启新录制"
                return {"ok": False, "error": self._last_error}

            binary = detect_ffmpeg_binary(ffmpeg_path)
            if not binary:
                self._last_error = "未检测到 FFmpeg，请点击「一键部署 FFmpeg」自动安装后再开始录制"
                return {"ok": False, "missing_tool": "ffmpeg", "error": self._last_error}

            url = str(stream_url or "").strip()
            if not _is_safe_stream_url(url, allow_loopback=allow_loopback_test):
                self._last_error = "未获取到有效的公开直播拉流地址（请确认主播正在开播）"
                return {"ok": False, "error": self._last_error}

            audio_url = str(audio_stream_url or "").strip()
            if audio_url and not _is_safe_stream_url(audio_url, allow_loopback=allow_loopback_test):
                audio_url = ""

            out_dir = Path(save_dir.strip()) if (save_dir and save_dir.strip()) else get_default_recordings_dir()
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                probe = out_dir / ".dlp_rec_probe"
                probe.touch(exist_ok=True)
                probe.unlink(missing_ok=True)
            except OSError as exc:
                self._last_error = f"录制保存文件夹不可写或磁盘未就绪（{out_dir}）：{exc}"
                logger.error(f"[{self.live_id}] {self._last_error}")
                return {"ok": False, "error": self._last_error}

            ext = fmt.lower() if fmt and fmt.lower() in ("mp4", "ts", "flv") else "mp4"
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_anchor = _sanitize_filename(anchor_name or f"room_{self.live_id}")
            safe_lid = _sanitize_filename(self.live_id)
            out_file = out_dir / f"{stamp}_{safe_anchor}_{safe_lid}.{ext}"

            # For MP4 targets: record internally to crash-safe MPEG-TS first, then losslessly remux to avc3/hev1 faststart MP4.
            # Why: Live FLV/HLS streams change H.264 SPS/PPS mid-broadcast (PK layout switch / ad discontinuity / CDN switch),
            # which corrupts static-header avc1 MP4 into macroblock artifacts ("花屏"). MPEG-TS preserves in-band SPS/PPS!
            use_ts_staging = (ext == "mp4")
            rec_target = out_file.with_suffix(".recording.ts") if use_ts_staging else out_file

            ua_val = _clean_header_value(user_agent) or USER_AGENT
            ref = _clean_header_value(referer)
            hdr_lines = [f"User-Agent: {ua_val}"]
            if ref:
                hdr_lines.append(f"Referer: {ref}")
            if isinstance(extra_headers, dict):
                for hk, hv in extra_headers.items():
                    ck = _clean_header_value(hk)
                    cv = _clean_header_value(hv)
                    if ck and cv and ck.lower() not in ("user-agent", "referer"):
                        hdr_lines.append(f"{ck}: {cv}")
            headers = "\r\n".join(hdr_lines) + "\r\n"

            is_hls = (".m3u8" in url.lower()) or ("hls" in str(quality_label or "").lower()) or bool(audio_url)

            # Per-input network & resilience options MUST precede EACH -i argument in FFmpeg
            input_net_opts = [
                "-fflags", "+discardcorrupt",
                "-thread_queue_size", "1024",
                "-headers", headers,
                "-rw_timeout", "15000000",
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_on_network_error", "1",
                "-reconnect_on_http_error", "5xx",
                "-reconnect_delay_max", "5",
                "-http_persistent", "0",
            ]
            cmd = [
                binary,
                "-y",
                "-hide_banner",
                "-loglevel", "warning",
                *input_net_opts,
                "-i", url,
            ]
            if audio_url:
                cmd += [*input_net_opts, "-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-max_muxing_queue_size", "1024", "-c", "copy"]
            if use_ts_staging or ext == "ts":
                cmd += ["-f", "mpegts"]
            elif ext == "flv":
                # Live HLS carries ADTS AAC which requires aac_adtstoasc bitstream filter when muxing into FLV
                if is_hls:
                    cmd += ["-bsf:a", "aac_adtstoasc"]
                cmd += ["-f", "flv"]
            cmd.append(str(rec_target))

            env = os.environ.copy()
            if not use_system_proxy:
                for pk in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
                    env.pop(pk, None)

            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    env=env,
                    creationflags=creation_flags,
                )
            except Exception as exc:
                self._last_error = f"启动 FFmpeg 失败: {exc}"
                logger.error(self._last_error)
                return {"ok": False, "error": self._last_error}

            self._proc = proc
            self._stop_requested = False
            started_ts = time.time()
            self._started_at = started_ts
            self._output_path = out_file
            self._recording_path = rec_target
            self._quality_used = quality_label
            self._format_used = ext
            self._last_error = ""
            self._stderr_tail = []
            self._segments_count += 1

            rec_id: int | None = None
            if self._on_start:
                try:
                    rec_id = self._on_start({
                        "live_id": self.live_id,
                        "anchor_name": anchor_name or self.live_id,
                        "file_path": str(out_file),
                        "format": ext,
                        "quality": quality_label or ext.upper(),
                    })
                except Exception as exc:
                    logger.debug(f"[{self.live_id}] on_start callback err: {exc}")
            self._active_rec_id = rec_id

            self._monitor_thread = threading.Thread(
                target=self._watch_process,
                args=(proc, out_file, rec_target, rec_id, started_ts, binary, ext),
                name=f"FFmpegWatch-{self.live_id}",
                daemon=True,
            )
            self._monitor_thread.start()

        msg = f"开始 FFmpeg 录制（{quality_label or ext.upper()}）→ {out_file.name}"
        logger.info(f"[{self.live_id}] {msg}")
        if self._on_log:
            self._on_log(msg)
        return {"ok": True, "file": str(out_file), "rec_id": rec_id, "status": self.status()}

    @staticmethod
    def _detect_video_codec(binary: str, media_path: Path) -> str:
        """Detect primary video codec (h264 / hevc) via ffprobe without flashing a console window on Windows."""
        ffprobe = detect_ffprobe_binary(binary)
        if not ffprobe:
            return "h264"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "quiet", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(media_path)],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=creation_flags,
            )
            return (proc.stdout or "").strip().lower()
        except Exception:
            return "h264"

    @classmethod
    def _remux_ts_to_mp4(cls, binary: str, ts_path: Path, mp4_path: Path) -> bool:
        """Lossless zero-transcode (-c copy) remux from MPEG-TS staging to avc3/hev1 faststart MP4.
        Using avc3 (H.264) / hev1 (HEVC) keeps in-band SPS/PPS inside MP4 samples so mid-stream PK
        or CDN resolution switches never cause macroblock corruption ("花屏") when seeking!
        """
        if not ts_path.is_file() or ts_path.stat().st_size <= 0:
            return False
        tmp_out = mp4_path.with_suffix(".faststart.tmp.mp4")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        vcodec = cls._detect_video_codec(binary, ts_path)
        vtag = "hev1" if vcodec in ("hevc", "h265") else ("avc3" if vcodec in ("h264", "avc", "") else "")

        cmd = [
            binary, "-y", "-hide_banner", "-loglevel", "error",
            "-fflags", "+discardcorrupt",
            "-i", str(ts_path),
            "-map", "0:v:0?", "-map", "0:a:0?",
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart",
            "-avoid_negative_ts", "make_zero",
        ]
        if vtag:
            cmd += ["-tag:v", vtag]
        cmd.append(str(tmp_out))

        try:
            # Scale timeout with file size: faststart rewrites the whole file (2 passes) — 8 GB 3h recordings need >300s on slow disks
            size_gb = ts_path.stat().st_size / (1024 ** 3)
            remux_timeout = int(max(300, 300 + size_gb * 90))
            proc = subprocess.run(cmd, capture_output=True, timeout=remux_timeout, creationflags=creation_flags)
            if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                os.replace(str(tmp_out), str(mp4_path))
                ts_path.unlink(missing_ok=True)
                return True
            if tmp_out.is_file():
                tmp_out.unlink(missing_ok=True)
            # Retry without -bsf:a in case audio stream is not ADTS AAC
            cmd2 = [c for c in cmd if c not in ("-bsf:a", "aac_adtstoasc")]
            proc2 = subprocess.run(cmd2, capture_output=True, timeout=remux_timeout, creationflags=creation_flags)
            if proc2.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                os.replace(str(tmp_out), str(mp4_path))
                ts_path.unlink(missing_ok=True)
                return True
            if tmp_out.is_file():
                tmp_out.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning(f"TS->MP4 remux failed for {mp4_path.name}: {exc}")
            try:
                if tmp_out.is_file():
                    tmp_out.unlink()
            except Exception:
                pass
        # Fallback: preserve the playable TS file renamed if MP4 remux failed
        return False

    def _watch_process(
        self,
        proc: subprocess.Popen,
        out_file: Path,
        rec_target: Path,
        rec_id: int | None = None,
        started_ts: float = 0.0,
        binary: str = "",
        ext: str = "mp4",
    ) -> None:
        try:
            if proc.stderr is not None:
                for raw_line in iter(proc.stderr.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line:
                        with self._lock:
                            self._stderr_tail.append(line)
                            if len(self._stderr_tail) > 12:
                                self._stderr_tail.pop(0)
            rc = proc.wait()
        except Exception as exc:
            rc = -1
            logger.debug(f"[{self.live_id}] FFmpeg watcher exception: {exc}")
        finally:
            for stream in (proc.stdin, proc.stderr, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        final_file = out_file
        if ext == "mp4" and rec_target != out_file:
            if rec_target.is_file() and rec_target.stat().st_size > 0 and binary:
                ok = self._remux_ts_to_mp4(binary, rec_target, out_file)
                if not ok and rec_target.is_file():
                    # Keep the clean TS recording rather than losing user's video
                    fallback_ts = out_file.with_suffix(".ts")
                    try:
                        os.replace(str(rec_target), str(fallback_ts))
                        final_file = fallback_ts
                    except Exception:
                        final_file = rec_target
            else:
                rec_target.unlink(missing_ok=True)

        with self._lock:
            was_manual = self._stop_requested
            if self._proc is proc:
                self._proc = None
                self._active_rec_id = None
            if self._output_path == out_file:
                self._recording_path = None
                self._output_path = final_file
            size = final_file.stat().st_size if final_file.is_file() else 0
            dur_sec = max(1, int(time.time() - started_ts)) if started_ts else 0
            if size > 0:
                self._last_saved_path = str(final_file)
            else:
                try:
                    if final_file.is_file() and size == 0:
                        final_file.unlink()
                except Exception:
                    pass
            tail = " | ".join(self._stderr_tail[-2:]) if self._stderr_tail else ""
            if not was_manual and rc not in (0, 255):
                self._last_error = tail or f"FFmpeg 退出 (code={rc})"

        if self._on_finish and rec_id is not None:
            try:
                self._on_finish({
                    "rec_id": rec_id,
                    "size_bytes": size,
                    "duration_sec": dur_sec,
                    "file_path": str(final_file),
                })
            except Exception as exc:
                logger.debug(f"[{self.live_id}] on_finish callback err: {exc}")

        if was_manual:
            msg = f"FFmpeg 录制已保存：{final_file.name}（{_format_bytes(size)}）"
        elif size > 0:
            msg = f"直播流结束，FFmpeg 录制已自动保存：{final_file.name}（{_format_bytes(size)}）"
        else:
            msg = f"FFmpeg 录制异常中止：{self._last_error or '未能读取流数据'}"
        logger.info(f"[{self.live_id}] {msg}")
        if self._on_log:
            self._on_log(msg)

    def stop(self, timeout: float = 5.0) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._stop_requested = True
        if proc is None:
            return {"ok": True, "status": self.status()}

        if proc.poll() is None:
            # Send graceful 'q' to FFmpeg stdin so MP4/FLV headers flush cleanly
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        with self._lock:
            if self._proc is proc:
                self._proc = None
        return {"ok": True, "status": self.status()}

    def is_finalizing(self) -> bool:
        """True while the watcher thread is still remuxing/saving the last segment."""
        t = getattr(self, "_monitor_thread", None)
        return bool(t is not None and t.is_alive())

    def wait_finalized(self, timeout: float = 240.0) -> bool:
        """Block until TS->MP4 remux + DB finish callback complete (used on graceful shutdown)."""
        t = getattr(self, "_monitor_thread", None)
        if t is None or t is threading.current_thread():
            return True
        t.join(timeout=max(0.0, float(timeout)))
        return not t.is_alive()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._proc is not None and self._proc.poll() is None
            out = self._output_path
            size_src = self._recording_path if (active and self._recording_path) else out
            size = 0
            if size_src and size_src.is_file():
                try:
                    size = size_src.stat().st_size
                except OSError:
                    size = 0
            dur = int(time.time() - self._started_at) if (active and self._started_at) else 0
            return {
                "recording": active,
                "finalizing": (not active) and self.is_finalizing(),
                "rec_id": self._active_rec_id if active else None,
                "duration_sec": dur,
                "size_bytes": size,
                "size_str": _format_bytes(size),
                "file_name": out.name if out else "",
                "file_path": str(out) if out else self._last_saved_path,
                "last_saved_path": self._last_saved_path,
                "quality": self._quality_used,
                "format": self._format_used,
                "segments_count": self._segments_count,
                "last_error": self._last_error,
            }

    def get_active_offset(self) -> tuple[int | None, int]:
        with self._lock:
            active = self._proc is not None and self._proc.poll() is None
            if not active or not self._active_rec_id:
                return None, -1
            dur = max(0, int(time.time() - self._started_at)) if self._started_at else 0
            return int(self._active_rec_id), dur
