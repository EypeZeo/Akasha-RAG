"""YouTube 页面数据解析（纯函数，不碰网络、不碰浏览器）。

输入是页面里的 ``ytInitialData`` 字典；输出是本项目自己的最小结构。
之所以单独一层，是因为实测定到三件必须被测试钉住的事：

1. **同一份数据有两种渲染结构**：WL 用 ``playlistVideoRenderer``（自带
   ``lengthSeconds``），LL / 播放列表用 ``lockupViewModel``（**没有任何时长字段**）。
   只支持一种的解析器会对另一类**静默返回 0 条**——看起来就像"收藏夹是空的"。
2. **0 条有两种含义**：真空列表，还是结构变了。前者正常，后者必须报错。
3. ``/feed/playlists`` 会把 ``WL`` / ``LL`` 也当作播放列表列出（``contentId`` 只有
   2 个字符），枚举自建列表时必须排除，否则同一份数据出现两次、计数永久对不上。

"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

#: 视作"页面是合法播放列表页、只是没有条目"的结构键。
_EMPTY_STATE_KEYS = frozenset({
    "alertRenderer",
    "alertWithButtonRenderer",
    "playlistHeaderRenderer",
    "emptyStateViewModel",
})

#: 系统播放列表：在 ``/feed/playlists`` 里也会出现，必须排除。
SYSTEM_PLAYLISTS = {"WL": "稍后观看", "LL": "赞过的视频"}

_MAX_DEPTH = 32


class YoutubeParseError(RuntimeError):
    """页面结构与预期不符（YouTube 改版、登录页、同意页等）。

    这个异常存在的唯一目的：让"解析不到"和"没有数据"不再长得一样。
    """


@dataclass(frozen=True)
class ParsedVideo:
    video_id: str
    title: str
    author: str = ""
    duration: int | None = None
    is_live: bool = False


@dataclass(frozen=True)
class ParsedPlaylist:
    playlist_id: str
    title: str = ""


# ----------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------
def parse_duration_seconds(value: Any) -> int | None:
    """把 ``"1:02:03"`` / ``"49:43"`` / ``2983`` / ``"2983"`` 统一成秒。

    无法识别时返回 ``None``，**绝不返回 0**：0 在本项目里意味着"图文"，
    会让一条视频走进抖音图集分支（``content_kind.py``）。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        seconds = int(text)
        return seconds or None
    parts = text.split(":")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total or None


def _text_of(node: Any) -> str:
    """从 YouTube 的三种文本结构里取字符串：simpleText / runs / content。"""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    if isinstance(node.get("simpleText"), str):
        return node["simpleText"]
    if isinstance(node.get("content"), str):
        return node["content"]
    runs = node.get("runs")
    if isinstance(runs, list):
        return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict))
    return ""


def _walk(node: Any, visit) -> bool:
    """深度优先遍历，返回是否命中过任何被访问的结构。"""
    if isinstance(node, list):
        hit = False
        for item in node:
            hit = _walk(item, visit) or hit
        return hit
    if not isinstance(node, dict):
        return False
    hit = visit(node)
    for value in node.values():
        hit = _walk(value, visit) or hit
    return hit


def _collect(node: Any) -> tuple[list[dict], list[dict], set[str], list[str]]:
    """一次遍历收集：播放列表视频条目、lockup 条目、出现过的键、alert 文本。"""
    playlist_items: list[dict] = []
    lockups: list[dict] = []
    keys: set[str] = set()
    alerts: list[str] = []

    def visit(current: dict) -> bool:
        for key in current:
            keys.add(key)
        if isinstance(current.get("playlistVideoRenderer"), dict):
            playlist_items.append(current["playlistVideoRenderer"])
        if isinstance(current.get("lockupViewModel"), dict):
            lockups.append(current["lockupViewModel"])
        if isinstance(current.get("alertRenderer"), dict):
            text = _text_of(current["alertRenderer"].get("text"))
            if text:
                alerts.append(text)
        if isinstance(current.get("alertWithButtonRenderer"), dict):
            text = _text_of(current["alertWithButtonRenderer"].get("text"))
            if text:
                alerts.append(text)
        return False

    _walk(node, visit)
    return playlist_items, lockups, keys, alerts


def page_alerts(data: Any) -> list[str]:
    """页面上的提示文本（"已隐藏 N 个无法播放的视频"、登录提示等）。"""
    return _collect(data)[3]


# ----------------------------------------------------------------------
# 视频条目
# ----------------------------------------------------------------------
def _node_texts(node: Any) -> list[str]:
    """收集子树里所有短文本（用于识别 LIVE 徽标这类没有固定结构的信息）。"""
    texts: list[str] = []

    def visit(current: dict) -> bool:
        for key in ("simpleText", "content", "text"):
            value = current.get(key)
            if isinstance(value, str) and value and len(value) <= 40:
                texts.append(value)
        for run in current.get("runs") or []:
            if isinstance(run, dict) and isinstance(run.get("text"), str):
                texts.append(run["text"])
        return False

    _walk(node, visit)
    return texts


_LIVE_MARKERS = {"LIVE", "直播", "直播中", "正在直播"}


def _is_live_node(node: Any) -> bool:
    return any(text.strip().upper() in _LIVE_MARKERS for text in _node_texts(node))


def _video_from_playlist_renderer(node: dict) -> ParsedVideo | None:
    video_id = str(node.get("videoId") or "").strip()
    if not video_id:
        return None
    title = _text_of(node.get("title"))
    author = _text_of(node.get("shortBylineText")) or _text_of(node.get("longBylineText"))
    duration = parse_duration_seconds(node.get("lengthSeconds")) or parse_duration_seconds(
        _text_of(node.get("lengthText"))
    )
    is_live = bool(node.get("isLive")) or _is_live_node(node.get("thumbnailOverlays"))
    return ParsedVideo(video_id=video_id, title=title, author=author,
                       duration=duration, is_live=is_live)


def _video_from_lockup(node: dict) -> ParsedVideo | None:
    if str(node.get("contentType") or "") != "LOCKUP_CONTENT_TYPE_VIDEO":
        return None
    video_id = str(node.get("contentId") or "").strip()
    if not video_id:
        return None
    metadata = (node.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    title = _text_of(metadata.get("title"))
    author = ""
    duration: int | None = None
    rows = (((metadata.get("metadata") or {}).get("contentMetadataViewModel") or {})
            .get("metadataRows") or [])
    for row in rows:
        for part in (row or {}).get("metadataParts") or []:
            text = _text_of((part or {}).get("text"))
            if not text:
                continue
            if not author:
                author = text
            # LL 页面通常没有时长；有的话形如 "12:34"。识别不出来就不猜。
            if duration is None and ":" in text:
                duration = parse_duration_seconds(text)
    is_live = _is_live_node(node.get("contentImage")) or _is_live_node(node.get("metadata"))
    return ParsedVideo(video_id=video_id, title=title, author=author,
                       duration=duration, is_live=is_live)


def parse_video_items(data: Any) -> list[ParsedVideo]:
    """解析播放列表页里的视频条目（两种渲染结构都支持，按出现顺序去重）。

    :raises YoutubeParseError: 既没有条目、也没有任何已知的"空列表"结构时
    """
    playlist_items, lockups, keys, _alerts = _collect(data)
    videos: list[ParsedVideo] = []
    seen: set[str] = set()

    for node in playlist_items:
        video = _video_from_playlist_renderer(node)
        if video and video.video_id not in seen:
            seen.add(video.video_id)
            videos.append(video)
    for node in lockups:
        video = _video_from_lockup(node)
        if video and video.video_id not in seen:
            seen.add(video.video_id)
            videos.append(video)

    if videos:
        return videos
    if keys & _EMPTY_STATE_KEYS:
        return []
    raise YoutubeParseError(
        "YouTube 页面结构无法识别（既没有条目也没有空列表标记）——"
        "可能是登录页/同意页，或 YouTube 改版，请重新登录后再试"
    )


# ----------------------------------------------------------------------
# 播放列表条目
# ----------------------------------------------------------------------
def _playlist_from_lockup(node: dict) -> ParsedPlaylist | None:
    if str(node.get("contentType") or "") != "LOCKUP_CONTENT_TYPE_PLAYLIST":
        return None
    playlist_id = str(node.get("contentId") or "").strip()
    if not playlist_id:
        # 少数结构把 id 放在 browseEndpoint（"VLPL..."），去掉 VL 前缀。
        text = str(node)
        marker = '"browseId":"VL'
        index = text.find(marker)
        if index >= 0:
            playlist_id = text[index + len(marker):].split('"', 1)[0]
    if not playlist_id:
        return None
    metadata = (node.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    return ParsedPlaylist(playlist_id=playlist_id, title=_text_of(metadata.get("title")))


def parse_playlists(data: Any) -> list[ParsedPlaylist]:
    """解析 ``/feed/playlists``：**排除** WL / LL 这两个系统播放列表。

    :raises YoutubeParseError: 结构无法识别时（同 :func:`parse_video_items`）
    """
    _items, lockups, keys, _alerts = _collect(data)
    playlists: list[ParsedPlaylist] = []
    seen: set[str] = set()
    for node in lockups:
        playlist = _playlist_from_lockup(node)
        if not playlist or playlist.playlist_id in seen:
            continue
        if playlist.playlist_id in SYSTEM_PLAYLISTS:
            continue
        seen.add(playlist.playlist_id)
        playlists.append(playlist)
    if playlists or keys & _EMPTY_STATE_KEYS:
        return playlists
    raise YoutubeParseError(
        "YouTube 播放列表页结构无法识别（没有播放列表条目，也没有空列表标记）"
    )


def collection_title(playlist_id: str) -> str:
    """系统播放列表的展示名；自建列表由页面标题决定。"""
    return SYSTEM_PLAYLISTS.get(playlist_id, "")


def system_playlist_ids() -> Iterable[str]:
    return tuple(SYSTEM_PLAYLISTS)
