"""YouTube 正文提取器（YT-10/YT-11）的回归测试。

锁定的优先级与归因：

* 人工字幕 → ``subtitle_manual``；自动字幕 → ``subtitle_auto``；无字幕 → ``audio_asr``；
* **有字幕时绝不下载音频**（A9：这是"字幕优先"唯一能防止的浪费）；
* 字幕取不到时降级到 ASR，但**必须留下日志**（不能悄悄变贵）；
* 直播、无分P、ASR 空结果都大声失败。
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from app.core.config import settings
from app.services.adapters.transcript import (
    SOURCE_AUDIO_ASR,
    SOURCE_SUBTITLE_AUTO,
    SOURCE_SUBTITLE_MANUAL,
    TranscriptPart,
    TranscriptRequest,
)
from app.services.youtube.transcript import YoutubeTranscriptProvider

VTT_PAYLOAD = """WEBVTT

00:00:00.000 --> 00:00:05.000
这是第一句人工字幕。

00:00:05.000 --> 00:00:09.000
这是第二句人工字幕。
"""


def _request(parts: int = 1) -> TranscriptRequest:
    return TranscriptRequest(
        platform="youtube",
        remote_item_id="dQw4w9WgXcQ",
        title="测试视频",
        parts=tuple(
            TranscriptPart(content_part_id=index + 1, remote_part_id="default", part_index=1)
            for index in range(parts)
        ),
    )


@pytest.fixture
def provider(monkeypatch):
    # 语言偏好固定，避免受本机 .env 影响
    monkeypatch.setattr(settings, "youtube_subtitle_languages", "zh-Hans,en")
    monkeypatch.setattr(settings, "youtube_prefer_subtitles", True)
    return YoutubeTranscriptProvider()


def _stub_metadata(provider, monkeypatch, *, manual=None, auto=None, live=False):
    monkeypatch.setattr(
        YoutubeTranscriptProvider, "_probe_metadata",
        lambda self, video_id: {"is_live": live, "subtitles": manual or {},
                                "automatic_captions": auto or {}},
    )


def _stub_track(provider, monkeypatch, payload=VTT_PAYLOAD, fail=False):
    def download(self, probe, track):
        if fail:
            raise RuntimeError("subtitle 403")
        return payload

    monkeypatch.setattr(YoutubeTranscriptProvider, "_download_track", download)


MANUAL = {"zh-Hans": [{"ext": "vtt", "url": "https://example.invalid/manual.vtt"}]}
AUTO = {"en": [{"ext": "vtt", "url": "https://example.invalid/auto.vtt"}]}


# --------------------------------------------------------------------------
# 1. 字幕优先
# --------------------------------------------------------------------------
async def test_manual_subtitles_win_and_are_labelled(provider, monkeypatch):
    _stub_metadata(provider, monkeypatch, manual=MANUAL, auto=AUTO)
    _stub_track(provider, monkeypatch)
    downloads = Mock(side_effect=AssertionError("有字幕时不应下载音频"))
    monkeypatch.setattr("app.services.media_service.download_audio", downloads)

    result = await provider.fetch(_request())

    assert result.source == SOURCE_SUBTITLE_MANUAL
    assert result.parts[0].source == SOURCE_SUBTITLE_MANUAL
    assert "这是第一句人工字幕" in result.text
    assert downloads.call_count == 0, "A9：字幕可用时绝不能下载音频"


async def test_automatic_captions_are_labelled_separately(provider, monkeypatch):
    _stub_metadata(provider, monkeypatch, manual={}, auto=AUTO)
    _stub_track(provider, monkeypatch)
    monkeypatch.setattr("app.services.media_service.download_audio",
                        Mock(side_effect=AssertionError("不应下载")))

    result = await provider.fetch(_request())
    assert result.source == SOURCE_SUBTITLE_AUTO
    assert result.parts[0].source == SOURCE_SUBTITLE_AUTO


async def test_language_preference_prefers_configured_order(provider, monkeypatch):
    monkeypatch.setattr(settings, "youtube_subtitle_languages", "en,zh-Hans")
    _stub_metadata(provider, monkeypatch, manual={
        "zh-Hans": [{"ext": "vtt", "url": "https://example.invalid/zh.vtt"}],
        "en": [{"ext": "vtt", "url": "https://example.invalid/en.vtt"}],
    })
    seen = {}

    def download(self, probe, track):
        seen["lang"] = track.lang
        return VTT_PAYLOAD

    monkeypatch.setattr(YoutubeTranscriptProvider, "_download_track", download)
    await provider.fetch(_request())
    assert seen["lang"] == "en"


# --------------------------------------------------------------------------
# 2. 降级
# --------------------------------------------------------------------------
def _stub_asr(monkeypatch, tmp_path, text="这是音频转写出来的正文，长度足够通过实质性门禁。"):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake mp3")
    created = []

    def fake_download(url, item_id, *, platform="", cancel_check=None):
        assert platform == "youtube"
        created.append(item_id)
        return audio

    monkeypatch.setattr("app.services.media_service.download_audio", fake_download)
    monkeypatch.setattr(
        "app.services.asr_service.asr_service.transcribe_long_audio",
        lambda path, **_: ([], text),
    )
    return created


async def test_no_subtitles_falls_back_to_audio_asr(provider, monkeypatch, tmp_path):
    _stub_metadata(provider, monkeypatch, manual={}, auto={})
    created = _stub_asr(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: None)

    result = await provider.fetch(_request())
    assert result.source == SOURCE_AUDIO_ASR
    assert created == ["dQw4w9WgXcQ"], "应当按视频 id 下载并转写"
    assert "视频语音转写" in result.text


async def test_subtitle_download_failure_degrades_loudly(provider, monkeypatch, tmp_path, caplog):
    _stub_metadata(provider, monkeypatch, manual=MANUAL)
    _stub_track(provider, monkeypatch, fail=True)
    _stub_asr(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: None)

    with caplog.at_level("WARNING"):
        result = await provider.fetch(_request())
    assert result.source == SOURCE_AUDIO_ASR
    assert any("字幕获取失败" in record.message for record in caplog.records), \
        "降级必须留下日志，否则用户永远不知道自己在为 ASR 付费"


async def test_subtitles_can_be_disabled(provider, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "youtube_prefer_subtitles", False)
    _stub_metadata(provider, monkeypatch, manual=MANUAL)
    _stub_asr(monkeypatch, tmp_path)
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: None)

    result = await provider.fetch(_request())
    assert result.source == SOURCE_AUDIO_ASR


# --------------------------------------------------------------------------
# 3. 大声失败
# --------------------------------------------------------------------------
async def test_live_video_is_rejected(provider, monkeypatch):
    _stub_metadata(provider, monkeypatch, manual=MANUAL, live=True)
    with pytest.raises(RuntimeError, match="直播"):
        await provider.fetch(_request())


async def test_missing_parts_is_rejected(provider, monkeypatch):
    _stub_metadata(provider, monkeypatch, manual=MANUAL)
    with pytest.raises(RuntimeError, match="分P"):
        await provider.fetch(_request(parts=0))


async def test_empty_asr_result_is_rejected(provider, monkeypatch, tmp_path):
    _stub_metadata(provider, monkeypatch, manual={}, auto={})
    _stub_asr(monkeypatch, tmp_path, text="   ")
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: None)
    with pytest.raises(RuntimeError, match="实质正文"):
        await provider.fetch(_request())


# --------------------------------------------------------------------------
# 4. 端到端：流水线真的会通过派发表找到这个提取器
# --------------------------------------------------------------------------
def test_pipeline_dispatches_to_youtube_provider_and_records_real_source(tmp_path, monkeypatch):
    """A9 + A4 的组合验证：注册表派发 → 提取器 → 真来源落库。

    这里**不** patch ``knowledge_service.get_transcript_provider``：走的是真实的
    ``transcript_registry``，只把网络的三个出口（元数据、字幕、ASR）替换掉。
    """
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from types import SimpleNamespace

    from app.db import session as session_module
    from app.db.base import Base
    from app.models.entities import ContentItem, ContentPart, IngestionItem
    from app.services import knowledge_service as knowledge_module
    from app.services.worker import Worker

    engine = create_engine(f"sqlite:///{(tmp_path / 'yt_pipe.db').as_posix()}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    monkeypatch.setattr(knowledge_module, "worker", Worker())
    monkeypatch.setattr("app.services.media_service.clean_audio_cache", lambda *a, **k: {})
    chroma = SimpleNamespace(upsert_video_chunks=Mock())
    monkeypatch.setattr(knowledge_module, "get_chroma_service", lambda: chroma)
    monkeypatch.setattr(knowledge_module.embedding_client, "embed_texts",
                        Mock(side_effect=lambda chunks: [[0.1, 0.2] for _ in chunks]))
    monkeypatch.setattr(settings, "youtube_subtitle_languages", "zh-Hans,en")

    _stub_metadata(None, monkeypatch, manual=MANUAL)
    # 长字幕：确保切出多块，才能真正验证"非首块带正数起始秒"
    long_vtt = "WEBVTT\n\n" + "\n\n".join(
        f"00:00:{index:02d}.000 --> 00:00:{index + 1:02d}.000\n第 {index} 段字幕。" + "内容" * 60
        for index in range(20)
    )
    _stub_track(None, monkeypatch, payload=long_vtt)

    with factory() as db:
        item = ContentItem(
            platform="youtube", remote_item_id="dQw4w9WgXcQ", title="测试视频",
            duration=300, canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        db.add(item)
        db.flush()
        db.add(ContentPart(content_item_id=item.id, remote_part_id="default",
                           part_index=1, part_title="测试视频", duration=300))
        db.add(IngestionItem(content_item_id=item.id, status="pending"))
        db.commit()
        item_id = item.id

    knowledge_module.KnowledgeService()._run_sync([item_id])

    with factory() as db:
        part = db.scalar(select(ContentPart))
        ingestion = db.scalar(select(IngestionItem))
    assert part.transcript_source == SOURCE_SUBTITLE_MANUAL
    assert ingestion.status == "done"
    assert chroma.upsert_video_chunks.call_count == 1

    # YT-13：字幕段落的时间轴必须传到向量层，且与切块数量严格一致。
    kwargs = chroma.upsert_video_chunks.call_args.kwargs
    start_seconds = kwargs["start_seconds"]
    assert start_seconds is not None
    assert len(start_seconds) == len(kwargs["chunks"])
    assert start_seconds[0] == 0.0, "头部块的占位时间点"
    assert any(value > 0 for value in start_seconds), "第二段字幕应该带正数起始秒"
    engine.dispose()
