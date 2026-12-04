"""YouTube 数据获取：HTTP（服务端渲染页面）+ yt-dlp（播放列表/单条元数据）。

为什么不启动浏览器
------------------
WL 和 LL 的 HTML 在 ``ytInitialData`` 中包含条目。同步时使用当前登录状态读取页面，
解析条目无需打开浏览器窗口。

cookie 的用法
-------------
只从 DPAPI 保护的 ``youtube_state.json`` 读，组进 ``Cookie`` 请求头；
**不落盘任何明文副本**，也不把 cookie 写进日志或异常消息。

两条通道的分工
--------------
* **页面 HTML + 解析**：WL / LL / 自建播放列表的枚举（登录态可见性）；
* **yt-dlp ``extract_flat``**：自建播放列表的条目（实测时长覆盖率 100%，
  见 C6/C8），以及单条视频的时长补全（LL 页面没有时长，见 C5）。

yt-dlp 全程匿名：公开内容不需要账号 cookie，交给下载器反而会招来 cookie 轮换
失效与风控（Y5/Y6）。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.core.config import settings
from app.core.secure_storage import read_json
from app.services.media_policy import DEFAULT_USER_AGENT
from app.services.youtube.page_parser import (
    ParsedPlaylist,
    ParsedVideo,
    YoutubeParseError,
    page_alerts,
    parse_playlists,
    parse_video_items,
)
from app.services.youtube_collector import has_youtube_session

logger = logging.getLogger(__name__)

_BASE = "https://www.youtube.com"
_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_HTML_TIMEOUT_SECONDS = 30.0
_MAX_HTML_BYTES = 12 * 1024 * 1024

#: "该播放列表不存在"的提示词——登录态失效时 YouTube 给的就是这个。
_MISSING_PLAYLIST_MARKERS = ("不存在", "does not exist", "unavailable")


class YoutubeClientError(RuntimeError):
    """抓取/解析 YouTube 数据失败（消息可直接展示给用户）。"""


@dataclass(frozen=True)
class PageResult:
    items: list[ParsedVideo] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------
# HTML -> ytInitialData
# ----------------------------------------------------------------------
_ASSIGNMENT = re.compile(r"(?:var\s+ytInitialData|window\[\"ytInitialData\"\])\s*=\s*")


def extract_initial_data(html: str) -> dict[str, Any]:
    """从页面 HTML 里抠出 ``ytInitialData`` 并解析为 dict。

    用花括号配对而不是正则一把梭：JSON 内部含大量嵌套字符串，非贪婪正则会
    在第一个 ``}`` 处截断，得到的"合法 JSON"缺一半数据，而且看起来毫无异常。
    """
    for match in _ASSIGNMENT.finditer(html):
        start = html.find("{", match.end())
        if start < 0:
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(html)):
            char = html[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(html[start:index + 1])
                    except json.JSONDecodeError:
                        break
    raise YoutubeClientError(
        "YouTube 页面里没有可解析的数据（可能被重定向到登录/同意页），请重新登录后再试"
    )


def _looks_like_consent(final_url: str, html: str) -> bool:
    return "consent" in final_url.lower() or "consent.youtube.com" in html[:4000]


# ----------------------------------------------------------------------
# 客户端
# ----------------------------------------------------------------------
class YoutubeClient:
    """带登录态的只读客户端。

    ``_get`` 是唯一的网络出口，测试整体替换它即可，不需要 mock httpx。
    """

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._state_path = Path(state_path or settings.youtube_state_path)
        self._cookies = self._load_cookies()

    # -- 凭证 ---------------------------------------------------------
    def _load_cookies(self) -> dict[str, str]:
        try:
            state = read_json(self._state_path)
        except Exception as exc:
            logger.debug("读取 YouTube 会话失败: %s", exc)
            return {}
        cookies = state.get("cookies", []) if isinstance(state, dict) else []
        if not has_youtube_session(cookies):
            return {}
        return {
            str(cookie["name"]): str(cookie["value"])
            for cookie in cookies
            if isinstance(cookie, dict) and cookie.get("name") and cookie.get("value")
        }

    @property
    def is_logged_in(self) -> bool:
        return bool(self._cookies)

    def _cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self._cookies.items())

    # -- 网络 ---------------------------------------------------------
    async def _get(self, url: str) -> tuple[str, str]:
        headers = dict(_HEADERS)
        if self._cookies:
            headers["Cookie"] = self._cookie_header()
        try:
            async with httpx.AsyncClient(
                follow_redirects=True, timeout=_HTML_TIMEOUT_SECONDS, headers=headers
            ) as client:
                response = await client.get(url)
        except httpx.HTTPError as exc:
            raise YoutubeClientError(f"访问 YouTube 失败：{type(exc).__name__}") from exc
        text = response.text
        if len(text) > _MAX_HTML_BYTES:
            raise YoutubeClientError("YouTube 返回的页面异常巨大，已放弃解析")
        if _looks_like_consent(str(response.url), text):
            raise YoutubeClientError(
                "YouTube 要求先在浏览器里接受 Cookie 提示，请打开 youtube.com 完成一次后重试"
            )
        if response.status_code >= 400:
            raise YoutubeClientError(f"YouTube 返回 HTTP {response.status_code}")
        return str(response.url), text

    @staticmethod
    def _guard_page(final_url: str, html: str) -> None:
        """同意页/登录跳转不能当成"空收藏夹"——必须报出可执行的错误。"""
        if _looks_like_consent(final_url, html):
            raise YoutubeClientError(
                "YouTube 要求先在浏览器里接受 Cookie 提示，请打开 youtube.com 完成一次后重试"
            )

    async def _playlist_page(self, playlist_id: str) -> PageResult:
        final, html = await self._get(f"{_BASE}/playlist?list={playlist_id}")
        self._guard_page(final, html)
        data = extract_initial_data(html)
        try:
            items = parse_video_items(data)
        except YoutubeParseError as exc:
            raise YoutubeClientError(str(exc)) from exc
        alerts = page_alerts(data)
        if not items and any(
            marker in alert.lower() for alert in alerts for marker in _MISSING_PLAYLIST_MARKERS
        ):
            raise YoutubeClientError(
                "YouTube 说该播放列表不存在——通常是登录态失效，请重新登录后再同步"
            )
        return PageResult(items=items, alerts=alerts)

    async def fetch_watch_later(self) -> PageResult:
        return await self._playlist_page("WL")

    async def fetch_liked(self) -> PageResult:
        return await self._playlist_page("LL")

    async def fetch_playlist(self, playlist_id: str) -> PageResult:
        return await self._playlist_page(playlist_id)

    async def list_playlists(self) -> list[ParsedPlaylist]:
        final, html = await self._get(f"{_BASE}/feed/playlists")
        self._guard_page(final, html)
        data = extract_initial_data(html)
        try:
            return parse_playlists(data)
        except YoutubeParseError as exc:
            raise YoutubeClientError(str(exc)) from exc

    # -- yt-dlp（同步 API，调用方负责放到线程里）-----------------------
    @staticmethod
    def _base_ydl_options(**extra: Any) -> dict[str, Any]:
        options = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "cachedir": False,
            "socket_timeout": 20,
            "retries": 1,
            "extractor_retries": 1,
        }
        options.update(extra)
        return options

    def fetch_playlist_videos_flat(self, playlist_id: str, limit: int = 500) -> list[ParsedVideo]:
        """用 yt-dlp ``extract_flat`` 枚举自建播放列表（含时长）。"""
        from yt_dlp import YoutubeDL

        url = f"{_BASE}/playlist?list={playlist_id}"
        try:
            with YoutubeDL(self._base_ydl_options(extract_flat="in_playlist", playlistend=limit)) as ydl:
                info = ydl.extract_info(url, download=False) or {}
        except Exception as exc:
            raise YoutubeClientError(f"读取播放列表 {playlist_id} 失败：{type(exc).__name__}") from exc
        videos: list[ParsedVideo] = []
        for entry in info.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            video_id = str(entry.get("id") or "").strip()
            if not video_id:
                continue
            videos.append(
                ParsedVideo(
                    video_id=video_id,
                    title=str(entry.get("title") or ""),
                    author=str(entry.get("uploader") or entry.get("channel") or ""),
                    duration=entry.get("duration") if isinstance(entry.get("duration"), int) else None,
                    is_live=str(entry.get("live_status") or "") not in ("", "not_live"),
                )
            )
        return videos

    def probe_video(self, video_id: str) -> dict[str, Any]:
        """单条视频的时长/直播状态（LL 页面没有时长，只能这样补）。"""
        from yt_dlp import YoutubeDL

        try:
            with YoutubeDL(self._base_ydl_options(noplaylist=True)) as ydl:
                info = ydl.extract_info(f"{_BASE}/watch?v={video_id}", download=False) or {}
        except Exception as exc:
            raise YoutubeClientError(f"读取视频 {video_id} 元数据失败：{type(exc).__name__}") from exc
        duration = info.get("duration")
        return {
            "duration": int(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
            "is_live": str(info.get("live_status") or "not_live") != "not_live",
        }


def default_client_factory() -> YoutubeClient:
    """同步路径默认用的客户端（测试替换这一个函数即可）。"""
    return YoutubeClient()
