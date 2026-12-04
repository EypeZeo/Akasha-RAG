"""Download video audio, publish complete MP3 caches, and protect active readers."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import psutil
from yt_dlp import YoutubeDL

from app.core.config import settings
from app.core.network import detect_network_proxy
from app.core.secure_storage import read_json
from app.services.media_policy import (
    DEFAULT_MAX_MEDIA_BYTES,
    DEFAULT_USER_AGENT,
    media_policy_for,
)

logger = logging.getLogger(__name__)
_cookie_lock = threading.Lock()
_download_lock = threading.Lock()  # 串行化 yt-dlp 网络探测/直连下载（反爬敏感段，2~3s）
_browser_semaphore = threading.BoundedSemaphore(
    max(1, min(4, settings.download_browser_concurrency))
)  # 浏览器兜底解析/下载并发上限（每路一个 headless Chromium）
_cache_lock = threading.RLock()
_active_items: dict[str, tuple[threading.RLock, int]] = {}
#: 兼容别名：UA 与体积上限的唯一来源是 ``media_policy``，此处只保留历史名字，
#: 避免既有测试和外部调用点在本次改动里被动炸掉。
USER_AGENT = DEFAULT_USER_AGENT
PROTECTED_CACHE_FILENAMES = {"douyin_cookies.txt", ".gitkeep", "README.md"}


class MediaPipelineError(RuntimeError):
    """Download, validation, or transcode failure."""


class MediaDownloadCancelled(MediaPipelineError):
    """The download was interrupted at the caller's request."""


def _check_cancelled(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise MediaDownloadCancelled("音频下载已取消")


@contextmanager
def _download_slot(slot, cancel_check):
    while not slot.acquire(timeout=0.2):
        _check_cancelled(cancel_check)
    try:
        _check_cancelled(cancel_check)
        yield
    finally:
        slot.release()


@contextmanager
def audio_cache_lease(platform_item_id: str):
    """Protect download AND ASR readers; serialize repeated work on the same item."""
    # A lease is an internal cache key, not a Douyin-only numeric ID.  Keep a
    # strict filename-safe grammar so providers can namespace keys without
    # allowing traversal or unbounded lock-map growth.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", platform_item_id):
        raise MediaPipelineError("无效的音频缓存键")
    with _cache_lock:
        lock, users = _active_items.get(platform_item_id, (threading.RLock(), 0))
        _active_items[platform_item_id] = (lock, users + 1)
    try:
        with lock:
            yield
    finally:
        with _cache_lock:
            _, users = _active_items[platform_item_id]
            if users == 1:
                del _active_items[platform_item_id]
            else:
                _active_items[platform_item_id] = (lock, users - 1)


def _find_project_ffmpeg_executable(repo_root: Path | None = None) -> Path | None:
    """Locate the project-local ffmpeg that scripts/bootstrap.ps1 may have installed.

    bootstrap.ps1 records the resolved ``bin\\`` directory in ``.runtime/ffmpeg-dir.txt``
    (same pattern as ``node-dir.txt``). Fall back to a recursive glob if that file is
    missing or stale: gyan.dev's essentials build extracts into an unpredictable
    versioned folder name (e.g. ``ffmpeg-8.0-essentials_build``), so the exact path
    can't be assumed -- mirrors ``douyin_collector._find_project_chromium_executable``.

    :param repo_root: override for tests; production callers always use the real repo root.
    """
    if repo_root is None:
        repo_root = Path(__file__).resolve().parents[3]
    state_file = repo_root / ".runtime" / "ffmpeg-dir.txt"
    if state_file.is_file():
        try:
            bin_dir = state_file.read_text(encoding="utf-8").strip()
        except OSError:
            bin_dir = ""
        if bin_dir:
            candidate = Path(bin_dir) / "ffmpeg.exe"
            if candidate.is_file():
                return candidate
    ffmpeg_root = repo_root / ".runtime" / "ffmpeg"
    if not ffmpeg_root.exists():
        return None
    for candidate in sorted(ffmpeg_root.glob("**/bin/ffmpeg.exe"), reverse=True):
        if candidate.is_file():
            return candidate
    return None


def _resolve_ffmpeg_path() -> str:
    executable = shutil.which("ffmpeg")
    if executable:
        return executable
    for candidate in (Path("C:/ffmpeg/bin/ffmpeg.exe"), Path.home() / "ffmpeg/bin/ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    project_local = _find_project_ffmpeg_executable()
    if project_local:
        return str(project_local)
    raise MediaPipelineError("未找到 ffmpeg，请安装 ffmpeg 并加入 PATH")


def _find_state_file() -> Path:
    configured = Path(settings.playwright_user_data_dir) / "state.json"
    if configured.is_file() or configured.with_name(configured.name + ".dpapi").is_file():
        return configured
    return Path(__file__).resolve().parent.parent / "storage/playwright_user_data/state.json"


def _get_audio_cache_dir() -> Path:
    # Relative like `api_settings_path`/`bilibili_state_path`: resolved
    # against the process CWD (`backend/` for every entry point), not
    # manually climbed from `__file__` — that style is what produced the
    # off-by-one `backend/app/app/...` path in bilibili/client.py (BUG-16).
    # See settings_store.py's `_store_path()` for the same convention.
    path = Path(settings.audio_cache_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_cookies(cookies: list, destination: Path) -> None:
    lines = ["# Netscape HTTP Cookie File", "# Generated from Playwright storage state"]
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain, name = str(cookie.get("domain") or ""), str(cookie.get("name") or "")
        if not domain or not name:
            continue
        try:
            expires = max(0, int(float(cookie.get("expires") or 0)))
        except (TypeError, ValueError, OverflowError):
            expires = 0
        fields = [domain, "TRUE" if domain.startswith(".") else "FALSE",
                  str(cookie.get("path") or "/"), "TRUE" if cookie.get("secure") else "FALSE",
                  str(expires), name, str(cookie.get("value") or "")]
        if any(any(char in field for char in "\r\n\t") for field in fields):
            continue
        lines.append("\t".join(fields))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                     suffix=".tmp", delete=False) as output:
        temporary = Path(output.name)
        output.write("\n".join(lines) + "\n")
    try:
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _export_cookiefile(destination: Path | None = None) -> Path:
    destination = destination or _get_audio_cache_dir() / "douyin_cookies.txt"
    with _cookie_lock:
        try:
            state = read_json(_find_state_file())
            if state is None:
                raise ValueError("missing state")
            cookies = state.get("cookies", [])
            if not isinstance(cookies, list):
                raise ValueError("invalid cookies")
            _write_cookies(cookies, destination)
        except (OSError, ValueError, AttributeError) as exc:
            raise MediaPipelineError("无法读取抖音登录状态，请重新扫码登录") from exc
    return destination


def _run_media_tool(command: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


_MEDIA_EXTENSIONS = {".aac", ".m4a", ".mp3", ".mp4", ".ogg", ".wav", ".webm"}
_MAX_MEDIA_BYTES = DEFAULT_MAX_MEDIA_BYTES
_MAX_MEDIA_DOWNLOAD_SECONDS = 240


def _download_verified_media(
    media_url: str,
    headers: dict[str, str],
    cookies: list[dict] | None,
    destination: Path,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """Stream a browser-verified media URL when yt-dlp cannot fetch it.

    The browser resolver has already verified that this URL belongs to the
    requested Douyin item.  A small httpx stream is useful for signed CDN URLs:
    it avoids sending an already-resolved URL through yt-dlp's extractor and
    keeps the same browser headers/cookies.  This is a transport fallback, not
    a second extractor.
    """
    proxy = detect_network_proxy()
    # 移除 SOCKS 代理限制 - httpx 0.28+ 支持 SOCKS5 通过 httpx[socks]
    # 如果未安装 httpx[socks]，连接时会自动报错
    stream_proxy = proxy
    from app.services.douyin_media_resolver import is_allowed_media_url

    if not is_allowed_media_url(media_url):
        raise MediaPipelineError("备用媒体地址不在允许的抖音媒体域名范围内")
    cookie_values = {
        str(cookie.get("name")): str(cookie.get("value") or "")
        for cookie in (cookies or [])
        if isinstance(cookie, dict) and cookie.get("name")
    }
    request_headers = {
        str(key): str(value)
        for key, value in headers.items()
        if str(key).casefold() != "cookie"
    }
    request_headers.setdefault("Accept", "*/*")
    extension = Path(urlsplit(media_url).path).suffix.lower()
    if extension not in _MEDIA_EXTENSIONS:
        extension = ".mp4"
    target = destination.with_suffix(extension)
    partial = target.with_suffix(target.suffix + ".part")
    partial.unlink(missing_ok=True)

    initial_host = urlsplit(media_url).hostname
    current_url = media_url
    download_started = time.monotonic()
    try:
        timeout = httpx.Timeout(45.0, connect=20.0)
        with httpx.Client(
            proxy=stream_proxy,
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
        ) as client:
            for redirect_count in range(6):
                _check_cancelled(cancel_check)
                current_host = urlsplit(current_url).hostname
                request_cookies = cookie_values if current_host == initial_host else {}
                with client.stream(
                    "GET", current_url, headers=request_headers, cookies=request_cookies,
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        redirected_url = urljoin(current_url, location or "")
                        if (redirect_count == 5 or not location
                                or not is_allowed_media_url(redirected_url)):
                            raise MediaPipelineError("媒体地址重定向超出允许范围")
                        current_url = redirected_url
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").casefold()
                    if "text/" in content_type or "mpegurl" in content_type:
                        raise MediaPipelineError("媒体地址返回了播放列表而不是媒体文件")
                    content_length = response.headers.get("content-length")
                    if content_length and int(content_length) > _MAX_MEDIA_BYTES:
                        raise MediaPipelineError("媒体文件超过 256 MB 大小上限")
                    written = 0
                    with partial.open("wb") as output:
                        for chunk in response.iter_bytes(64 * 1024):
                            _check_cancelled(cancel_check)
                            if time.monotonic() - download_started > _MAX_MEDIA_DOWNLOAD_SECONDS:
                                raise MediaPipelineError("备用媒体下载超过 240 秒时限")
                            written += len(chunk)
                            if written > _MAX_MEDIA_BYTES:
                                raise MediaPipelineError("媒体下载超过 256 MB 大小上限")
                            output.write(chunk)
                break
            else:
                raise MediaPipelineError("媒体地址重定向超过最大次数")
    except MediaPipelineError:
        partial.unlink(missing_ok=True)
        raise
    except (httpx.HTTPError, OSError, ValueError) as exc:
        partial.unlink(missing_ok=True)
        raise MediaPipelineError(f"备用媒体传输失败 ({type(exc).__name__})") from None

    if written < 128:
        partial.unlink(missing_ok=True)
        raise MediaPipelineError("备用媒体传输返回空文件")
    try:
        _check_cancelled(cancel_check)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def _valid_mp3(path: Path, ffmpeg: str) -> bool:
    if not path.is_file() or path.stat().st_size < 128:
        return False
    probe = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    try:
        result = _run_media_tool([
            str(probe), "-v", "error", "-select_streams", "a:0", "-show_entries",
            "stream=codec_name,sample_rate,channels:format=duration", "-of", "json", str(path)
        ], 15)
        data = json.loads(result.stdout)
        stream = data.get("streams", [{}])[0]
        return (result.returncode == 0 and stream.get("codec_name") == "mp3"
                and stream.get("sample_rate") == "16000" and stream.get("channels") == 1
                and float(data.get("format", {}).get("duration", 0)) > 0)
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, TypeError):
        return False


def _transcode(source: Path, destination: Path, ffmpeg: str) -> None:
    try:
        result = _run_media_tool([
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(destination)
        ], 120)
    except subprocess.TimeoutExpired as exc:
        raise MediaPipelineError("ffmpeg 转码超时 (120 秒)，请重试") from exc
    if result.returncode != 0 or not _valid_mp3(destination, ffmpeg):
        raise MediaPipelineError(f"ffmpeg 音频转码失败: {result.stderr[-400:]}")


def probe_audio_duration_seconds(audio_path: Path, ffmpeg: str | None = None) -> float | None:
    """读音频总时长（秒）。读不到返回 ``None``，调用方据此决定"能不能分段"。

    ffmpeg 没有 ffprobe 那样的结构化输出，但 ``-i`` 的 stderr 里固定有
    ``Duration: HH:MM:SS.ss``；这是 ffmpeg 自身稳定的诊断格式。
    """
    ffmpeg = ffmpeg or _resolve_ffmpeg_path()
    try:
        result = _run_media_tool([ffmpeg, "-hide_banner", "-i", str(audio_path)], timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("读取音频时长失败: %s", exc)
        return None
    text = f"{result.stderr or ''}"
    match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2})\.(\d{2})", text)
    if not match:
        return None
    hours, minutes, seconds, centis = (int(part) for part in match.groups())
    total = hours * 3600 + minutes * 60 + seconds + centis / 100
    return total if total > 0 else None


def split_audio_for_asr(
    audio_path: Path,
    *,
    max_bytes: int,
    work_dir: Path,
    min_segment_seconds: float = 60.0,
) -> list[tuple[Path, float]]:
    """把超限音频切成若干份 mp3，返回 ``[(文件, 起始秒)]``（按时间顺序）。

    为什么要按**体积**而不是固定时长切：ASR 的上限就是体积（``asr_max_audio_size_mb``），
    固定切 10 分钟在低码率上仍然超限、在高码率上切得过碎。这里先按时长/体积算出
    份数，再均分时长，保证每一份都显著小于上限。

    :raises MediaPipelineError: 读不到时长，或 ffmpeg 切分失败
    """
    size = audio_path.stat().st_size
    if size <= max_bytes:
        return [(audio_path, 0.0)]
    ffmpeg = _resolve_ffmpeg_path()
    duration = probe_audio_duration_seconds(audio_path, ffmpeg)
    if not duration:
        raise MediaPipelineError("音频超过 ASR 体积上限，且无法读取时长，无法分段转写")
    pieces = max(2, math.ceil(size / max_bytes))
    segment_seconds = max(min_segment_seconds, math.ceil(duration / pieces))
    work_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[tuple[Path, float]] = []
    start = 0.0
    index = 0
    while start < duration:
        target = work_dir / f"asr_part_{index:03d}.mp3"
        command = [
            ffmpeg, "-nostdin", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-t", f"{segment_seconds:.3f}",
            "-i", str(audio_path),
            # 统一成 ASR 要求的 16kHz 单声道，避免 -c copy 在 mp3 帧边界上切出坏包。
            "-ac", "1", "-ar", "16000", "-vn", str(target),
        ]
        result = _run_media_tool(command, timeout=max(60, int(segment_seconds * 4)))
        if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
            raise MediaPipelineError(f"音频分段失败（第 {index + 1} 段）")
        outputs.append((target, start))
        start += segment_seconds
        index += 1
        if index >= pieces:
            break
    if len(outputs) < 2:
        raise MediaPipelineError("音频分段结果异常（只有一段）")
    return outputs


def transcode_audio_to_mp3(source: Path, destination: Path) -> None:
    """Convert provider audio to the single ASR-safe cache format."""
    ffmpeg = _resolve_ffmpeg_path()
    _transcode(source, destination, ffmpeg)


class _YDLLogger:
    def debug(self, message):
        pass

    def warning(self, message):
        pass

    def error(self, message):
        # YoutubeDL raises to the caller; don't log signed URLs or cookies.
        pass


def _extract_media(video_url: str, options: dict) -> None:
    started = time.monotonic()
    # 体积上限随策略走（options 会整体序列化交给子进程），不再固定读模块常量：
    # 否则 YouTube 这类可单独调小上限的平台拿不到自己的预算。
    max_bytes = options.get("max_filesize") or _MAX_MEDIA_BYTES

    def check_download_budget(progress):
        if (time.monotonic() - started > _MAX_MEDIA_DOWNLOAD_SECONDS
                or progress.get("downloaded_bytes", 0) > max_bytes):
            raise MediaPipelineError("媒体下载超过时间或体积上限，请稍后重试")

    with YoutubeDL({**options, "logger": _YDLLogger(), "progress_hooks": [check_download_budget]}) as ydl:
        ydl.extract_info(video_url, download=True)


def _run_ytdlp(video_url: str, options: dict, cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is None:
        _extract_media(video_url, options)
        return
    _check_cancelled(cancel_check)
    # Keep signed URLs and proxy credentials out of command-line arguments.
    payload = json.dumps([video_url, options]).encode("utf-8")
    entry = (
        "import json, sys; from app.services.media_service import _extract_media; "
        "_extract_media(*json.load(sys.stdin.buffer))"
    )
    deadline = time.monotonic() + _MAX_MEDIA_DOWNLOAD_SECONDS
    with subprocess.Popen(
        [sys.executable, "-c", entry], stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            while True:
                _check_cancelled(cancel_check)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MediaPipelineError("媒体下载超过时间上限")
                try:
                    process.communicate(input=payload, timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    payload = None
            _check_cancelled(cancel_check)
            if process.returncode:
                raise MediaPipelineError("yt-dlp 无法下载媒体")
        finally:
            if process.poll() is None:
                # yt-dlp can invoke FFmpeg for some stream formats.
                try:
                    children = psutil.Process(process.pid).children(recursive=True)
                except psutil.NoSuchProcess:
                    children = []
                process.kill()
                for child in children:
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                process.wait()
                psutil.wait_procs(children, timeout=2)


def _download_raw(
    video_url: str, item_id: str, work_dir: Path, ffmpeg: str,
    *, platform: str, cancel_check: Callable[[], bool] | None = None,
) -> Path:
    # 平台行为由 ``media_policy`` 声明，**不再按域名猜平台**：按域名判断会让
    # 任何 CDN 域名上的内容被当成抖音去读抖音登录态，也会让新平台无法表达自己
    # 的 Referer / cookie 边界。未声明策略的平台拿到的是「匿名普通 HTTPS 请求」。
    policy = media_policy_for(platform)
    headers = {"User-Agent": policy.resolved_user_agent}
    if policy.referer:
        headers["Referer"] = policy.referer
    options = {
        "outtmpl": str(work_dir / "raw.%(ext)s"), "format": "bestaudio/best",
        "noplaylist": True, "quiet": True, "noprogress": True, "no_warnings": True,
        "retries": 2, "extractor_retries": 1,
        "fragment_retries": 2, "skip_unavailable_fragments": False,
        "cachedir": False, "socket_timeout": 20, "ffmpeg_location": ffmpeg,
        "http_headers": headers,
    }
    if policy.extractor_args:
        options["extractor_args"] = {key: dict(value) for key, value in policy.extractor_args.items()}
    if proxy := detect_network_proxy():
        options["proxy"] = proxy
        logger.info("媒体下载使用本机代理（地址已隐藏）")
    if policy.playwright_cookie_state:
        try:
            options["cookiefile"] = str(_export_cookiefile(work_dir / "cookies.txt"))
        except MediaPipelineError:
            logger.warning("作品 %s 缺少可用登录状态", item_id)
    options["max_filesize"] = policy.resolved_max_bytes

    # 阶段 1：yt-dlp 直连探测/下载 —— 串行（反爬敏感，单次 2~3s）
    primary_error = None
    with _download_slot(_download_lock, cancel_check):
        try:
            _run_ytdlp(video_url, options, cancel_check)
        except MediaDownloadCancelled:
            raise
        except Exception as exc:
            if policy.browser_resolver != "douyin":
                raise MediaPipelineError(f"音频下载失败 [{item_id}]") from exc
            primary_error = exc

    if primary_error is None:
        prefix = "raw."
    else:
        # 阶段 2：浏览器兜底解析 + 下载 —— 移出 _download_lock，受 semaphore 限并发
        logger.info("yt-dlp 详情接口不可用 [%s]，转用浏览器验证后的媒体地址（预期降级路径）", item_id)
        from app.services.douyin_media_resolver import DouyinMediaResolveError, resolve_douyin_media
        with _download_slot(_browser_semaphore, cancel_check):
            fallback_error = None
            for attempt in range(2):
                _check_cancelled(cancel_check)
                media = None
                try:
                    media = resolve_douyin_media(item_id)
                    _check_cancelled(cancel_check)
                    options["outtmpl"] = str(work_dir / "browser.%(ext)s")
                    options["http_headers"] = media["http_headers"]
                    options.pop("cookiefile", None)
                    if media.get("cookies"):
                        _write_cookies(media["cookies"], work_dir / "browser_cookies.txt")
                        options["cookiefile"] = str(work_dir / "browser_cookies.txt")
                    _run_ytdlp(media["url"], options, cancel_check)
                    fallback_error = None
                    break
                except MediaDownloadCancelled:
                    raise
                except Exception as error:
                    fallback_error = error
                    if media is not None:
                        try:
                            _download_verified_media(
                                media["url"],
                                media.get("http_headers", {}),
                                media.get("cookies", []),
                                work_dir / "browser",
                                cancel_check=cancel_check,
                            )
                            fallback_error = None
                            break
                        except MediaDownloadCancelled:
                            raise
                        except Exception as stream_error:
                            fallback_error = stream_error
                    if attempt == 0:
                        logger.info("浏览器媒体兜底第 1 次失败 [%s]，1.5 秒后重试", item_id)
                        time.sleep(1.5)
            if fallback_error is not None:
                reason = (str(fallback_error) if isinstance(fallback_error, DouyinMediaResolveError)
                          else f"媒体传输失败 ({type(fallback_error).__name__})")
                raise MediaPipelineError(
                    f"音频下载失败 [{item_id}]: yt-dlp 详情接口不可用，浏览器备用解析/下载失败；"
                    f"{reason}；请确认作品可播放、登录有效后重试"
                ) from None
        prefix = "browser."

    files = [p for p in work_dir.iterdir() if p.name.startswith(prefix)
             and p.suffix.lower() in {".mp4", ".m4a", ".mp3", ".webm", ".wav", ".aac", ".ogg"}
             and p.stat().st_size > 0]
    if len(files) != 1:
        raise MediaPipelineError(f"未找到完整且唯一的下载文件 [{item_id}]")
    return files[0]


_CACHE_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
#: 平台标识允许下划线：注册表对 id 没有字符约束，缓存键也不解析回平台，因此这里
#: 只拒绝会破坏文件名的字符，不去发明一条注册表本身并不存在的命名规则。
_PLATFORM_KEY_RE = re.compile(r"[a-z0-9_]{1,32}")


def audio_cache_key(platform: str | None, platform_item_id: str) -> str:
    """音频缓存与租约的唯一键：``{platform}_{item_id}``。

    历史实现是裸的 ``{item_id}.mp3``：YouTube 的 11 位 id 与抖音/知乎的 id 一旦
    相同，就会**命中别人的音频缓存**并拿它去做 ASR，全程不报错。加平台前缀把
    这类静默串台变成结构上不可能。``platform`` 为空时退回裸 id，兼容既有调用点。
    """
    item = (platform_item_id or "").strip()
    if not _CACHE_KEY_RE.fullmatch(item):
        raise MediaPipelineError("无效的音频缓存键")
    key = (platform or "").strip().lower()
    if not key:
        return item
    if not _PLATFORM_KEY_RE.fullmatch(key):
        raise MediaPipelineError("无效的平台标识")
    return f"{key}_{item}"


def _audio_cache_target(audio_dir: Path, policy, platform_item_id: str) -> Path:
    return audio_dir / f"{audio_cache_key(policy.platform, platform_item_id)}.mp3"


def download_audio(
    video_url: str, platform_item_id: str, *,
    platform: str = "", cancel_check: Callable[[], bool] | None = None,
) -> Path:
    """下载并转码为 mp3，按 ``{platform}_{item_id}`` 命名缓存。

    :param platform: 平台 id（决定下载策略与缓存命名空间）；空串走通用策略。
    """
    policy = media_policy_for(platform)
    lease_key = audio_cache_key(platform, platform_item_id)
    with audio_cache_lease(lease_key):
        _check_cancelled(cancel_check)
        audio_dir = _get_audio_cache_dir()
        ffmpeg = _resolve_ffmpeg_path()
        target = _audio_cache_target(audio_dir, policy, platform_item_id)
        if _valid_mp3(target, ffmpeg):
            target.touch()
            logger.info("命中音频缓存 [%s]: %d bytes", lease_key, target.stat().st_size)
            return target
        # 历史缓存文件名（无平台前缀）只在策略显式允许时复用：新平台若也去认领
        # 这些裸 id 文件，就会重新引入串台问题。
        legacy_mp3 = audio_dir / f"{platform_item_id}.mp3"
        if policy.legacy_audio_cache and _valid_mp3(legacy_mp3, ffmpeg):
            legacy_mp3.touch()
            logger.info("命中历史音频缓存 [%s]: %d bytes", platform_item_id, legacy_mp3.stat().st_size)
            return legacy_mp3
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=f"download_{platform_item_id}_", dir=audio_dir) as work:
            work_dir = Path(work)
            legacy_wav = audio_dir / f"{platform_item_id}.wav"
            source = legacy_wav if (policy.legacy_audio_cache and legacy_wav.is_file()) else _download_raw(
                video_url, platform_item_id, work_dir, ffmpeg,
                platform=platform, cancel_check=cancel_check)
            _check_cancelled(cancel_check)
            temporary_mp3 = work_dir / "audio.mp3"
            _transcode(source, temporary_mp3, ffmpeg)
            _check_cancelled(cancel_check)
            temporary_mp3.replace(target)
            if source == legacy_wav:
                legacy_wav.unlink(missing_ok=True)
        logger.info("音频就绪 [%s]: %d bytes, %.2f 秒", lease_key,
                    target.stat().st_size, time.monotonic() - started)
        return target


def _is_temporary(path: Path) -> bool:
    return ("_raw" in path.name or path.name.startswith("cookies_")
            or path.suffix.lower() in {".part", ".ytdl", ".tmp"})


def get_audio_cache_stats() -> dict:
    total = size = audio = temporary = 0
    for path in _get_audio_cache_dir().iterdir():
        if path.name in PROTECTED_CACHE_FILENAMES:
            continue
        try:
            if not path.is_file():
                continue
            size += path.stat().st_size
        except FileNotFoundError:
            continue
        total += 1
        if _is_temporary(path):
            temporary += 1
        else:
            audio += 1
    return {"total_files": total, "total_bytes": size, "total_mb": round(size / 1048576, 2),
            "audio_files": audio, "temp_files": temporary}


def _active_cache_stems() -> set[str]:
    """正在使用中的缓存文件名主干（含平台前缀与裸 id 两种历史形态）。

    租约键现在是 ``{platform}_{item_id}``，但**历史缓存文件**仍叫 ``{item_id}.mp3``。
    清理器必须同时保护这两种名字，否则会把一个正在被 ASR 读取的老文件删掉。
    """
    stems: set[str] = set()
    for key in _active_items:
        stems.add(key)
        _, _, tail = key.partition("_")
        if tail and tail != key:
            stems.add(tail)
    return stems


def clean_audio_cache(max_age_hours: float | None = None, max_size_mb: float | None = None) -> dict:
    age_limit = settings.audio_cache_retention_hours if max_age_hours is None else max_age_hours
    size_limit = settings.audio_cache_max_size_mb if max_size_mb is None else max_size_mb
    if not all(math.isfinite(v) and v >= 0 for v in (age_limit, size_limit)):
        raise ValueError("音频缓存时长和容量必须是非负有限数值")
    deleted = freed = 0
    now = time.time()
    with _cache_lock:
        candidates = []
        protected_bytes = 0
        for path in _get_audio_cache_dir().iterdir():
            if path.name in PROTECTED_CACHE_FILENAMES:
                continue
            if path.is_dir():
                # 临时目录名是 ``download_{item_id}_{8 位随机}``。item_id 不再假定为
                # 纯数字：YouTube 的 id 是 base64url 串（含字母），旧正则会把它们
                # 全部漏掉，导致中断残留永远不被回收。
                match = re.fullmatch(r"download_([A-Za-z0-9_-]{1,120})_[a-z0-9]{1,12}", path.name)
                # Recover only our abandoned work dirs, never a linked or active
                # directory. Resolve containment before any recursive deletion.
                if (not match or match[1] in _active_items or path.is_symlink()
                        or path.resolve().parent != _get_audio_cache_dir().resolve()):
                    continue
                try:
                    files = [entry for entry in path.iterdir() if entry.is_file()]
                    newest = max([path.stat().st_mtime] + [entry.stat().st_mtime for entry in files])
                    if now - newest > 1800:
                        size = sum(entry.stat().st_size for entry in files)
                        shutil.rmtree(path)
                        deleted += len(files)
                        freed += size
                except OSError:
                    logger.debug("暂不能回收中断下载目录: %s", path.name)
                continue
            if not path.is_file():
                continue
            try:
                stat = path.stat()
                active_stems = _active_cache_stems()
                if any(path.name == f"{stem}.mp3" or path.name == f"{stem}.wav"
                       or path.name.startswith(f"{stem}_raw.") for stem in active_stems):
                    protected_bytes += stat.st_size
                    continue
                age = now - stat.st_mtime
                if age > age_limit * 3600 or (_is_temporary(path) and age > 1800):
                    path.unlink()
                    deleted += 1
                    freed += stat.st_size
                else:
                    candidates.append((stat.st_mtime, path, stat.st_size))
            except OSError:
                logger.debug("缓存文件暂不可清理: %s", path.name)
        remaining = protected_bytes + sum(row[2] for row in candidates)
        if remaining > size_limit * 1048576:
            for _, path, size in sorted(candidates):
                if remaining <= size_limit * 1048576 * .8:
                    break
                try:
                    path.unlink()
                except OSError:
                    continue
                deleted += 1
                freed += size
                remaining -= size
    return {"deleted_files": deleted, "freed_bytes": freed, "freed_mb": round(freed / 1048576, 2)}


_cleaner_thread: threading.Thread | None = None
_cleaner_stop = threading.Event()
_cleaner_lock = threading.Lock()


def start_cache_cleaner_scheduler() -> None:
    global _cleaner_thread
    with _cleaner_lock:
        if _cleaner_thread and _cleaner_thread.is_alive():
            return
        _cleaner_stop.clear()

        def cleanup_loop():
            while not _cleaner_stop.is_set():
                try:
                    clean_audio_cache()
                except Exception:
                    logger.exception("音频缓存定时清理失败")
                _cleaner_stop.wait(max(1, settings.audio_cache_clean_interval_seconds))

        _cleaner_thread = threading.Thread(target=cleanup_loop, daemon=True, name="audio-cache-cleaner")
        _cleaner_thread.start()


def stop_cache_cleaner_scheduler() -> None:
    with _cleaner_lock:
        _cleaner_stop.set()
        if _cleaner_thread:
            _cleaner_thread.join(timeout=2)
