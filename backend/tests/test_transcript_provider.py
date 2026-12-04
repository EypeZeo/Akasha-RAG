"""正文提取契约（``TranscriptProvider`` / ``TranscriptResult``）的契约测试。

被它锁定的四件事：

1. 流水线里**不再出现平台名分支**（``elif item_platform == "bilibili"`` 移除后不许回来）；
2. 提取器派发与注册表不漂移：有提取器的平台必须已登记且声明了 subtitle 能力；
3. 分P 的来源按**提取器自己声称的值**逐条落库，而不是一律 UNKNOWN；
4. 取消是 pending 回退，不是 failed。
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import session as session_module
from app.db.base import Base
from app.models.entities import (
    ContentItem,
    ContentPart,
    IngestionItem,
    TRANSCRIPT_SOURCE_UNSET,
)
from app.services import knowledge_service as knowledge_module
from app.services import media_service as media_module
from app.services.adapters import transcript_registry
from app.services.adapters.transcript import (
    SOURCE_SUBTITLE_MANUAL,
    PartTranscript,
    TranscriptProvider,
    TranscriptResult,
)
from app.services.platform_registry import (
    CAPABILITY_SUBTITLE,
    platform_supports,
    supported_platforms,
)
from app.services.worker import Worker

APP_ROOT = Path(__file__).resolve().parents[1] / "app"


# --------------------------------------------------------------------------
# 1. 派发表与注册表的一致性
# --------------------------------------------------------------------------

def test_every_provider_platform_is_registered_and_declares_subtitles():
    for platform in transcript_registry.registered_transcript_platforms():
        assert platform in supported_platforms()
        provider = transcript_registry.get_transcript_provider(platform)
        assert provider is not None
        assert provider.platform == platform
        assert platform_supports(platform, CAPABILITY_SUBTITLE) is True


def test_subtitle_platforms_are_either_implemented_or_an_explicit_gap():
    """缺口必须写在 ``AWAITING_PROVIDER`` 里，不能靠注释或"以后再补"。

    这条断言的方向是：声明了字幕能力的平台，要么有提取器，要么在显式缺口名单里。
    加了 youtube 提取器却忘了从缺口名单移除 → 这里两边都对不上 → 变红。
    """
    implemented = set(transcript_registry.registered_transcript_platforms())
    gap = set(transcript_registry.AWAITING_PROVIDER)
    subtitle_platforms = {p for p in supported_platforms() if platform_supports(p, CAPABILITY_SUBTITLE)}
    assert implemented | gap == subtitle_platforms
    assert implemented & gap == set()


def test_platforms_without_subtitles_get_no_provider():
    """没有字幕能力的平台返回 None——由流水线决定走图集 OCR / 文章 / 音频 ASR。"""
    for platform in ("douyin", "zhihu", "xiaohongshu", "", None):
        assert transcript_registry.get_transcript_provider(platform) is None


def test_provider_lookup_is_case_insensitive():
    assert transcript_registry.get_transcript_provider("  BiliBili ") is not None


# --------------------------------------------------------------------------
# 2. 流水线里不许再有平台名分支（源码守卫）
# --------------------------------------------------------------------------

def test_pipeline_has_no_platform_name_branch():
    source = (APP_ROOT / "services/knowledge_service.py").read_text(encoding="utf-8")
    offenders = [
        line.strip()
        for line in source.splitlines()
        if re.search(r'item_platform\s*==\s*["\']', line) or re.search(r'platform\s*==\s*"bilibili"', line)
    ]
    assert offenders == [], "流水线又出现平台名硬编码分支：\n" + "\n".join(offenders)


# --------------------------------------------------------------------------
# 3. 行为：按提取器声称的来源逐条落库
# --------------------------------------------------------------------------

PART_TEXT = "这是一段足够长的分P正文，用来验证来源归因按提取器声称的值逐条写入。" * 3


class _FakeProvider(TranscriptProvider):
    type_tag = "B站视频"

    def __init__(self, result: TranscriptResult) -> None:
        self._result = result
        self.requests = []

    @property
    def platform(self) -> str:
        return "bilibili"

    async def fetch(self, request):  # noqa: D401 - 替身
        self.requests.append(request)
        return self._result


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'provider.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    monkeypatch.setattr(knowledge_module, "worker", Worker())
    monkeypatch.setattr(media_module, "clean_audio_cache", Mock())
    chroma = SimpleNamespace(upsert_video_chunks=Mock())
    monkeypatch.setattr(knowledge_module, "get_chroma_service", lambda: chroma)
    monkeypatch.setattr(
        knowledge_module.embedding_client, "embed_texts",
        Mock(side_effect=lambda chunks: [[0.1, 0.2] for _ in chunks]),
    )

    with factory() as db:
        item = ContentItem(
            platform="bilibili", remote_item_id="BV_provider", title="测试视频", duration=100,
            canonical_url="https://www.bilibili.com/video/BV_provider",
        )
        db.add(item)
        db.flush()
        part = ContentPart(
            content_item_id=item.id, remote_part_id="100", part_index=1, part_title="P1", duration=100,
        )
        db.add(part)
        db.add(IngestionItem(content_item_id=item.id, status="pending"))
        db.commit()
        item_id, part_id = item.id, part.id

    return SimpleNamespace(
        service=knowledge_module.KnowledgeService(), factory=factory, item_id=item_id,
        part_id=part_id, chroma=chroma, monkeypatch=monkeypatch,
    )


def test_part_sources_are_written_from_the_provider_claim(pipeline):
    """B 站当前只能声称 UNKNOWN，但**结构**必须能承载真实来源。

    这里让替身声称 subtitle_manual：如果流水线又把来源写死成 UNKNOWN，
    这条断言就会失败——这正是"归因能力"与"归因现状"的区别。
    """
    provider = _FakeProvider(TranscriptResult(
        text=PART_TEXT, source=SOURCE_SUBTITLE_MANUAL,
        parts=(PartTranscript(content_part_id=pipeline.part_id, text=PART_TEXT,
                              source=SOURCE_SUBTITLE_MANUAL),),
    ))
    pipeline.monkeypatch.setattr(knowledge_module, "get_transcript_provider", lambda _p: provider)

    pipeline.service._run_sync([pipeline.item_id])

    with pipeline.factory() as db:
        part = db.scalar(select(ContentPart))
        ingestion = db.scalar(select(IngestionItem))
    assert part.transcript_source == SOURCE_SUBTITLE_MANUAL
    assert ingestion.status == "done"
    assert pipeline.chroma.upsert_video_chunks.call_count == 1
    # 请求里带上了分P 元数据，而不是让提取器自己去查库
    request = provider.requests[0]
    assert request.platform == "bilibili"
    assert request.remote_item_id == "BV_provider"
    assert [p.remote_part_id for p in request.parts] == ["100"]


def test_provider_cancellation_is_never_recorded_as_failure(pipeline):
    """取消的语义：不进 failed、不进 done、不写向量。

    真实取消时 ``bail_if_cancelled`` 会把已认领的行退回 ``pending``（由 worker 的
    取消标志驱动，见 ``test_bilibili_cancellation.py``）；这里验证的是**提取器
    主动声称 cancelled 时流水线不会把它当成失败**——这正是历史实现里那段
    "catch TranscriptionCancelled 再 bail" 的核心语义。
    """
    provider = _FakeProvider(TranscriptResult(text="", cancelled=True))
    pipeline.monkeypatch.setattr(knowledge_module, "get_transcript_provider", lambda _p: provider)

    pipeline.service._run_sync([pipeline.item_id])

    with pipeline.factory() as db:
        ingestion = db.scalar(select(IngestionItem))
        part = db.scalar(select(ContentPart))
    assert ingestion.status not in {"failed", "done"}
    assert ingestion.error_message != "已取消入库" or ingestion.status == "pending"
    assert part.transcript_source == TRANSCRIPT_SOURCE_UNSET, "取消时不得声称任何来源"
    assert pipeline.chroma.upsert_video_chunks.call_count == 0
