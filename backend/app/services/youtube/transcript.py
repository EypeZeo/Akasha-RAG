"""YouTube 正文提取器：字幕优先 → 音频 ASR 兜底。

这是 YT-03 契约的第一个"新平台用户"——流水线一行都没改，只加了这个文件和
派发表里的一行（``transcript_registry``）。

优先级（路线图 D3，实测后的定稿）：

1. **人工字幕**（``subtitles``）；
2. **自动字幕**（``automatic_captions``）——质量低但免费，比付费 ASR 仍更划算；
3. **音频 ASR**（``bestaudio`` → DashScope）——最贵，只在没有任何字幕时走。

来源归因是这次改动的核心收益：``transcript_source`` 终于能写
``subtitle_manual`` / ``subtitle_auto`` / ``audio_asr``，而不是全仓库一律 ``unknown``。

字幕的 PO Token 风险（Y4）按"当次失败当次降级"处理：取不到字幕就走 ASR，
不因为找不到 token 就让整条内容失败——但**每次降级都记日志**，避免悄悄变贵。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.services.adapters.transcript import (
    SOURCE_AUDIO_ASR,
    SOURCE_SUBTITLE_AUTO,
    SOURCE_SUBTITLE_MANUAL,
    PartTranscript,
    TranscriptSegment,
    TranscriptProvider,
    TranscriptRequest,
    TranscriptResult,
)
from app.services.subtitles.vtt import parse_to_text

logger = logging.getLogger(__name__)

_BASE = "https://www.youtube.com"
#: 字幕容器优先级：VTT 与 json3 都能解析；srv 系列是 YouTube 私有的滚动格式，跳过。
_PREFERRED_EXTS = ("vtt", "json3")


@dataclass(frozen=True)
class _Track:
    url: str
    ext: str
    source: str
    lang: str


class YoutubeTranscriptProvider(TranscriptProvider):
    """YouTube：字幕优先，ASR 兜底。"""

    type_tag = "YouTube视频"

    @property
    def platform(self) -> str:
        return "youtube"

    # -- 契约入口 -----------------------------------------------------
    async def fetch(self, request: TranscriptRequest) -> TranscriptResult:
        if not request.remote_item_id:
            raise RuntimeError("YouTube 内容缺少视频 id，无法提取正文")
        part = request.parts[0] if request.parts else None
        if part is None:
            raise RuntimeError(f"{self.type_tag}缺少分P元数据，请先重新同步收藏夹")

        probe = await asyncio.to_thread(self._probe_metadata, request.remote_item_id)
        if probe.get("is_live"):
            raise RuntimeError("该 YouTube 内容是直播，已跳过（直播无法提取稳定正文）")

        track = self._select_track(probe)
        if track is not None:
            segments: tuple[TranscriptSegment, ...] = ()
            try:
                payload = await asyncio.to_thread(self._download_track, probe, track)
                text, parsed = parse_to_text(payload, track.ext)
                segments = tuple(
                    TranscriptSegment(start=item.start, end=item.end, text=item.text)
                    for item in parsed
                )
            except Exception as exc:  # 取字幕失败 → 降级，但不能静默
                logger.warning(
                    "YouTube 字幕获取失败 [%s/%s]：%s；改用音频 ASR",
                    request.remote_item_id, track.lang, type(exc).__name__,
                )
                text = ""
            if text.strip():
                body = self._with_header(text, request.title, track.source)
                logger.info(
                    "YouTube 正文来源 [%s]：%s (%s)", request.remote_item_id, track.source, track.lang
                )
                return TranscriptResult(
                    text=body,
                    source=track.source,
                    parts=(PartTranscript(content_part_id=part.content_part_id,
                                          text=body, source=track.source,
                                          segments=segments),),
                )

        body, asr_segments = await self._transcribe_audio(request, part)
        return TranscriptResult(
            text=body,
            source=SOURCE_AUDIO_ASR,
            parts=(PartTranscript(content_part_id=part.content_part_id,
                                  text=body, source=SOURCE_AUDIO_ASR,
                                  segments=asr_segments),),
        )

    # -- 元数据 / 字幕 -------------------------------------------------
    @staticmethod
    def _base_options(**extra: Any) -> dict[str, Any]:
        options = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "cachedir": False,
            "socket_timeout": 20,
            "retries": 1,
            "extractor_retries": 1,
        }
        options.update(extra)
        return options

    def _probe_metadata(self, video_id: str) -> dict[str, Any]:
        """取一次元数据：直播状态 + 字幕清单（不下载）。"""
        from yt_dlp import YoutubeDL

        try:
            with YoutubeDL(self._base_options()) as ydl:
                info = ydl.extract_info(f"{_BASE}/watch?v={video_id}", download=False) or {}
        except Exception as exc:
            raise RuntimeError(f"读取 YouTube 视频元数据失败：{type(exc).__name__}") from exc
        return {
            "is_live": str(info.get("live_status") or "not_live") != "not_live",
            "subtitles": info.get("subtitles") or {},
            "automatic_captions": info.get("automatic_captions") or {},
        }

    def _language_preference(self) -> list[str]:
        raw = settings.youtube_subtitle_languages or ""
        return [item.strip() for item in raw.split(",") if item.strip()]

    def _select_track(self, probe: dict[str, Any]) -> _Track | None:
        """人工字幕优先；其次自动字幕；语言按配置顺序。"""
        if not settings.youtube_prefer_subtitles:
            return None
        manual = probe.get("subtitles") or {}
        auto = probe.get("automatic_captions") or {}
        for languages, source in ((manual, SOURCE_SUBTITLE_MANUAL), (auto, SOURCE_SUBTITLE_AUTO)):
            for lang in self._language_preference():
                entries = languages.get(lang)
                if not entries:
                    continue
                track = _pick_ext(entries, source, lang)
                if track is not None:
                    return track
        return None

    @staticmethod
    def _download_track(probe: dict[str, Any], track: _Track) -> str:
        from yt_dlp import YoutubeDL

        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True,
                        "cachedir": False, "socket_timeout": 20}) as ydl:
            response = ydl.urlopen(track.url)
            data = response.read()
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _with_header(text: str, title: str, source: str) -> str:
        label = "视频字幕" if source != SOURCE_AUDIO_ASR else "视频语音转写"
        header = f"【{label}】{title}".strip()
        return f"{header}\n\n{text.strip()}"

    # -- 音频 ASR 兜底 -------------------------------------------------
    async def _transcribe_audio(self, request: TranscriptRequest, part):
        """下载音频 → 转写。超长音频由 ``transcribe_long_audio`` 自动分段。

        返回 ``(文本, 时间轴段落)``：ASR 本来就带毫秒片段，没有理由把它丢掉。
        """
        from app.services.asr_service import asr_service
        from app.services.media_service import download_audio
        from app.services.platform_registry import build_canonical_url

        url = build_canonical_url("youtube", request.remote_item_id)
        if not url:
            raise RuntimeError("YouTube 缺少规范链接模板，无法下载音频")

        cancel = request.cancel_check

        def _cancelled() -> bool:
            return bool(cancel()) if cancel else False

        audio_path = await asyncio.to_thread(
            lambda: download_audio(url, request.remote_item_id, platform="youtube",
                                   cancel_check=_cancelled)
        )
        try:
            if not audio_path or not audio_path.is_file():
                raise RuntimeError("YouTube 音频下载未生成可用文件")
            raw_segments, text = await asyncio.to_thread(
                lambda: asr_service.transcribe_long_audio(audio_path, cancel_check=_cancelled)
            )
        finally:
            # 音频缓存是给 ASR 用的临时产物：转写完就删，避免磁盘被视频音频吃满。
            try:
                audio_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("YouTube 音频缓存暂未清理: %s", exc)
        if not text or not text.strip():
            raise RuntimeError("YouTube 音频未识别出实质正文（已拒绝仅标题入库）")
        logger.info("YouTube 正文来源 [%s]：audio_asr", request.remote_item_id)
        segments = tuple(
            TranscriptSegment(
                start=segment.start_ms / 1000, end=segment.end_ms / 1000, text=segment.text
            )
            for segment in raw_segments
        )
        return self._with_header(text, request.title, SOURCE_AUDIO_ASR), segments


def _pick_ext(entries: Any, source: str, lang: str) -> _Track | None:
    """在同一语言的多份容器里选一个可解析的。"""
    if not isinstance(entries, list):
        return None
    by_ext = {str(entry.get("ext") or ""): entry for entry in entries if isinstance(entry, dict)}
    for ext in _PREFERRED_EXTS:
        entry = by_ext.get(ext)
        url = str(entry.get("url") or "") if entry else ""
        if url:
            return _Track(url=url, ext=ext, source=source, lang=lang)
    return None
