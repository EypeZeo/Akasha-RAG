"""
知识库入库服务模块

编排视频入库流水线：
1. 从 VideoCache 获取 pending 状态的视频
2. 下载音频 → ASR 转写 → 文本切块 → Embedding → 存入 ChromaDB
3. 更新 VideoCache 状态
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import case, desc, func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    IngestionItem,
    TRANSCRIPT_SOURCE_ARTICLE_TEXT,
)
from app.services.adapters.transcript import TranscriptPart, TranscriptRequest
from app.services.adapters.transcript_registry import get_transcript_provider
from app.services.asr_service import asr_service
from app.services.chroma_service import get_chroma_service
from app.services.collection_scope import resolve_collection
from app.services.content_kind import content_kind_for, note_predicate, video_predicate
from app.services.llm_service import embedding_client
from app.services.media_service import MediaDownloadCancelled, download_audio
from app.services.platform_registry import (
    CAPABILITY_AUDIO_ASR,
    CAPABILITY_ARTICLE_TEXT,
    build_canonical_url,
    extraction_capabilities,
    needs_note_extraction,
    platform_capability_precheck,
    platform_supports,
)
from app.services import substantive
from app.services.text_processing import (
    RawSegment,
    build_chunks_from_segments,
    build_fixed_chunks,
    clean_title_for_index,
)
from app.services.worker import worker

logger = logging.getLogger(__name__)


def _chunk_part(part_text: str, segments: tuple) -> tuple[list[str], list[float] | None]:
    """把一个分P切块；有分段（字幕/ASR 时间轴）时同时给出每块的起始秒。

    没有分段就走原来的固定切块，``start_seconds`` 返回 ``None``——向量 metadata
    里就不会出现 ``start_sec``，与历史数据保持一致（读侧按"无时间点"处理）。
    """
    if segments:
        raw = [
            RawSegment(
                text=segment.text,
                start_ms=int(max(0.0, float(segment.start)) * 1000),
                end_ms=int(max(0.0, float(segment.end)) * 1000),
                lang="",
            )
            for segment in segments
        ]
        results = [(item.text, item.start_ms / 1000) for item in build_chunks_from_segments(raw) if item.text.strip()]
        if results:
            return [text for text, _ in results], [start for _, start in results]
    return build_fixed_chunks(part_text), None

#: 入库失败原因写入 ``ingestion_items.error_code`` 的取值：平台不受支持。
#: 该列此前从未在实时流水线里被写过（只有抓取诊断写它），平台能力拒绝是第一个
#: 需要机器可读原因的失败类型。
ERROR_CODE_UNSUPPORTED_PLATFORM = "unsupported_platform"


class KnowledgeService:
    """
    知识库入库服务

    负责：
    1. 触发入库任务
    2. 逐视频执行入库流水线
    3. 提供知识库统计
    """

    _STATS_TTL_SECONDS = 3.0

    def __init__(self) -> None:
        self._stats_lock = threading.Lock()
        self._stats_cache: tuple[float, dict] | None = None
        self._stats_refreshing = False

    def start_sync(
        self,
        db: Session,
        scope: str = "all",
        collection_id: str | None = None,
        content_type: str = "all",
        selected_ids: list[str] | None = None,
        platform: str | None = None,
    ) -> dict:
        """
        启动入库任务（支持范围模式与指定 ID 模式）

        - 当 scope == 'selected' 时：仅入库用户显式勾选的 selected_ids；
        - 当 scope == 'all' 时：直接在数据库层原子提取当前收藏夹或全部待入库项，无需前端回传海量 ID。

        :param db: 数据库会话
        :param scope: 'all' | 'selected'
        :param collection_id: 可选，限定特定收藏夹
        :param content_type: 可选，all | video | note
        :param selected_ids: 可选，限定入库的内容 ID 列表
        :param platform: 可选，限定平台 (douyin | bilibili | all)
        :return: {"task_id": ..., "pending_count": ...}
        """
        if scope == "selected" and not selected_ids:
            return {"task_id": None, "pending_count": 0, "message": "未选择待入库内容"}

        eligible_statuses = ("pending", "failed")
        query = (
            select(ContentItem.id)
            .join(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
            .where(
                IngestionItem.status.in_(eligible_statuses),
                ContentItem.is_active.is_(True),
            )
        )

        if platform and platform != "all":
            query = query.where(ContentItem.platform == platform)

        blocked = worker.blocked_platforms()
        if blocked:
            query = query.where(ContentItem.platform.not_in(blocked))

        pending_ids: list[int] = []
        if scope == "selected" and selected_ids:
            # Selected IDs are stable local content IDs.  This removes the
            # ambiguity of same remote IDs across providers.
            selected_content_ids = [int(value) for value in selected_ids if str(value).isdigit()]
            query = query.where(ContentItem.id.in_(selected_content_ids))
            # Compatibility for an already-open pre-v0.7 browser tab.  New UI
            # sends local IDs; this fallback is platform-scoped when possible.
            if selected_content_ids and not db.scalar(select(func.count()).select_from(ContentItem).where(ContentItem.id.in_(selected_content_ids))):
                query = query.where(False)
                legacy_query = select(ContentItem.id).join(IngestionItem).where(
                    ContentItem.remote_item_id.in_(selected_ids),
                    IngestionItem.status.in_(eligible_statuses),
                    ContentItem.is_active.is_(True),
                )
                if platform and platform != "all":
                    legacy_query = legacy_query.where(ContentItem.platform == platform)
                if blocked:
                    legacy_query = legacy_query.where(ContentItem.platform.not_in(blocked))
                pending_ids = list(db.execute(legacy_query).scalars().all())
        else:
            # scope == "all": 按 collection_id 与 content_type 在数据库中全量提取
            if collection_id and collection_id != "all":
                collection = resolve_collection(db, collection_id, platform)
                coll = collection.id if collection else None
                if coll:
                    query = query.join(
                        CollectionItemRelation,
                        CollectionItemRelation.content_item_id == ContentItem.id,
                    ).where(
                        CollectionItemRelation.collection_id == coll,
                        CollectionItemRelation.is_active.is_(True),
                    )
                else:
                    return {
                        "task_id": None,
                        "pending_count": 0,
                        "message": "指定的收藏夹不存在",
                    }

            if content_type == "video":
                query = query.where(video_predicate(ContentItem.duration))
            elif content_type == "note":
                query = query.where(note_predicate(ContentItem.duration))
            query = query.distinct()

        if not pending_ids:
            pending_ids = list(db.execute(query).scalars().all())

        type_label = "短视频" if content_type == "video" else ("图文笔记" if content_type == "note" else "内容")

        if not pending_ids:
            return {
                "task_id": None,
                "pending_count": 0,
                "message": f"没有待入库的{type_label}，请先同步收藏夹",
            }

        # The worker only claims pending rows. Failed rows are included in the
        # selection above so a retry can be scoped the same way as a first run;
        # reset only the rows selected by this request.
        if pending_ids:
            db.execute(
                update(IngestionItem)
                .where(IngestionItem.content_item_id.in_(pending_ids), IngestionItem.status == "failed")
                .values(
                    status="pending",
                    attempt_count=0,
                    error_code=None,
                    error_message="",
                    processed_at=None,
                    next_retry_at=None,
                    lease_owner=None,
                    lease_expires_at=None,
                )
            )
            db.commit()
            self.invalidate_stats_cache()

        task_id = str(uuid.uuid4())[:8]
        worker.submit(
            task_id,
            self._run_sync,
            pending_ids,
            progress_total=len(pending_ids),
            progress_message=f"正在初始化{type_label}入库流水线 (共 {len(pending_ids)} 个)...",
        )

        return {
            "task_id": task_id,
            "pending_count": len(pending_ids),
            "message": f"已提交入库任务，共 {len(pending_ids)} 个{type_label}",
        }

    def _run_sync(
        self,
        content_refs: list[int | str],
        task_id: str = "",
    ) -> None:
        """使用三个工作线程处理入库；数据库事务不跨越网络调用。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from app.db.session import session_factory
        from app.services.media_service import audio_cache_key, audio_cache_lease, clean_audio_cache
        from app.services.vision_service import vision_service

        # 重复排队和重复 ID 不能再次覆盖已完成的正文、向量或失败原因。
        item_ids = iter(dict.fromkeys(content_refs))
        total = len(set(content_refs))
        if not total:
            return

        chroma = get_chroma_service()
        completed_count = 0
        failed_count = 0
        progress_lock = threading.Lock()

        def report(message: str) -> None:
            with progress_lock:
                worker.update_progress(task_id, completed_count, total, message)

        def save_state(content_ref: int | str, **values) -> None:
            # 转写正文一旦变更，之前缓存的 AI 整理（summary）随即失效，一并清空。
            if "transcript_text" in values and "summary" not in values:
                values["summary"] = ""
            with session_factory() as db:
                if isinstance(content_ref, int):
                    cid = content_ref
                else:  # compatibility for pre-v0.7 queued in-memory tasks
                    cid = db.scalar(select(ContentItem.id).where(ContentItem.remote_item_id == str(content_ref)))
                if cid:
                    # has_substantive_content 的唯一写入点，取值规则只有一条
                    # （substantive.has_indexable_text），True/False 两个状态都写：
                    # - 写正文时：按这次提交的正文算；
                    # - 写"完成"时：按库里当前正文重算——续传路径（checkpoint 已存在
                    #   时直接向量化）不会再写一次正文，而遗留迁移按 >= 50 口径回填
                    #   的 10..49 字符行会带着陈旧的 False 进入完成态。不重算就会
                    #   再次出现"正文在向量库里、标志却是 False"的谎言。
                    if "transcript_text" in values:
                        values["has_substantive_content"] = substantive.has_indexable_text(
                            values["transcript_text"]
                        )
                    elif values.get("status") == "done":
                        values["has_substantive_content"] = substantive.has_indexable_text(
                            db.scalar(
                                select(IngestionItem.transcript_text).where(
                                    IngestionItem.content_item_id == cid
                                )
                            )
                        )
                    db.execute(
                        update(IngestionItem)
                        .where(IngestionItem.content_item_id == cid)
                        .values(**values)
                    )
                    db.commit()
                    self.invalidate_stats_cache()

        def bail_if_cancelled(
            content_ref: int | str,
            claimed: bool,
            item_platform: str | None = None,
        ) -> bool:
            """在昂贵/收费节点前检查取消：已认领的项回退到 pending，返回 True 表示应中止。"""
            if not worker.is_cancelled(task_id) and not worker.is_platform_blocked(item_platform):
                return False
            if claimed:
                try:
                    save_state(content_ref, status="pending", error_message="已取消入库")
                except Exception:
                    pass
            return True

        def process_one_video(content_ref: int | str) -> None:
            nonlocal completed_count, failed_count
            from app.services.bilibili.content_fetcher import TranscriptionCancelled

            claimed = False
            unsupported_reason = ""
            try:
                if bail_if_cancelled(content_ref, False):
                    return
                with session_factory() as db:
                    item = db.execute(
                        select(
                            ContentItem.platform,
                            ContentItem.remote_item_id,
                            ContentItem.title,
                            ContentItem.canonical_url,
                            IngestionItem.transcript_text,
                            ContentItem.id.label("content_item_id"),
                            ContentItem.duration,
                            ContentItem.author,
                            ContentItem.cover_url,
                            IngestionItem.id.label("ingestion_id"),
                        )
                        .select_from(ContentItem)
                        .join(
                            IngestionItem,
                            IngestionItem.content_item_id == ContentItem.id,
                        )
                        .where(ContentItem.id == content_ref if isinstance(content_ref, int) else ContentItem.remote_item_id == str(content_ref))
                    ).first()
                    if item is None:
                        logger.warning("ContentItem / IngestionItem 记录不存在: %s", content_ref)
                        return
                    # 不把缺失平台"洗"成抖音：`ContentItem.platform` 是 NOT NULL 但
                    # 没有 CHECK 约束，脏数据里的 "" 会让预检看到一个已登记平台，
                    # 于是整条付费流水线照跑，并伪造出一个抖音链接。原样交给预检，
                    # 让 "" 按"未登记平台"被拒绝。
                    item_platform = item.platform
                    platform_item_id = item.remote_item_id
                    title = item.title or ""
                    author = item.author or ""
                    cover_url = item.cover_url
                    canonical_url = item.canonical_url or ""
                    # 形态判据唯一入口（content_kind.py）；图文抽取分支目前只有抖音
                    # 实现，所以这里同时要求平台具备抽取能力 —— 与旧行为逐位一致，
                    # 但判据不再手写在流水线里。分支结构本身不属于本次改动。
                    is_note = needs_note_extraction(item_platform, item.duration)
                    is_article_text = platform_supports(item_platform, CAPABILITY_ARTICLE_TEXT)
                    transcript_text = item.transcript_text or ""
                    has_checkpoint = substantive.has_indexable_text(transcript_text)
                    # 平台能力预检必须在这里——下载音频（付费带宽）、DashScope ASR
                    # （付费转写）、Embedding（付费调用）之前。历史行为是等到
                    # chroma.upsert_video_chunks 才因平台不受支持抛错：每条内容
                    # 烧掉一整轮付费配额，最后只拿到一句裸 ValueError。
                    # 这里不认领（不写 downloading/transcribing），直接把该行标成
                    # failed 并写入机器可读的 error_code，失败原因在列表页可见。
                    capability_error = platform_capability_precheck(item_platform)
                    if capability_error:
                        db.execute(
                            update(IngestionItem)
                            .where(IngestionItem.id == item.ingestion_id)
                            .values(
                                status="failed",
                                error_code=ERROR_CODE_UNSUPPORTED_PLATFORM,
                                error_message=capability_error,
                            )
                        )
                        db.commit()
                        self.invalidate_stats_cache()
                        unsupported_reason = capability_error
                    # 比较并更新必须处于同一条 SQL，旧队列跳过已处理/被占用项。
                    result = db.execute(
                        update(IngestionItem)
                        .where(
                            IngestionItem.id == item.ingestion_id,
                            IngestionItem.status == "pending",
                        )
                        .values(
                            status="transcribing" if is_note or has_checkpoint else "downloading",
                            error_message="",
                        )
                    )
                    db.commit()
                    claimed = result.rowcount == 1
                    if claimed:
                        self.invalidate_stats_cache()
                if unsupported_reason:
                    logger.warning(
                        "平台能力预检拒绝入库（未消耗下载/ASR/Embedding）: %s %s",
                        item_platform, platform_item_id,
                    )
                    with progress_lock:
                        failed_count += 1
                    return
                if not claimed:
                    return

                transcript_provider = get_transcript_provider(item_platform)
                type_tag = (
                    "图文" if is_note
                    else "知乎正文" if is_article_text
                    else transcript_provider.type_tag if transcript_provider is not None
                    else "视频"
                )
                part_transcripts: list[tuple[ContentPart, str, tuple]] = []
                if bail_if_cancelled(content_ref, claimed, item_platform):
                    return
                if is_article_text and has_checkpoint:
                    with session_factory() as article_db:
                        article_db.execute(
                            update(ContentPart)
                            .where(
                                ContentPart.content_item_id == item.content_item_id,
                                ContentPart.remote_part_id == "default",
                            )
                            .values(transcript_source=TRANSCRIPT_SOURCE_ARTICLE_TEXT)
                        )
                        article_db.commit()
                if has_checkpoint:
                    report(f"继续向量化 ({type_tag}): {title[:22]}...")
                elif is_note:
                    report(f"🖼️ 抓取图集: {title[:22]}...")
                    img_urls = vision_service.fetch_note_image_urls(platform_item_id, cover_url)
                    extracted_text = ""
                    if img_urls:
                        report(f"🖼️ Qwen-VL解析({len(img_urls)}图): {title[:18]}...")
                        extracted_text = vision_service.extract_text_from_images(img_urls, title)
                    clean_title = clean_title_for_index(title)
                    if extracted_text and substantive.has_indexable_text(extracted_text):
                        transcript_text = f"【图文笔记全文】标题与文案：{clean_title}\n\n{extracted_text}"
                    elif substantive.title_fallback_is_usable(clean_title):
                        transcript_text = f"【图文笔记全文】标题与正文：\n{clean_title}"
                    else:
                        transcript_text = ""
                elif is_article_text:
                    # Zhihu's collector has already fetched and sanitized the
                    # article/answer body into the durable ingestion checkpoint.
                    # Never route this platform through audio ASR just because
                    # its duration is zero.
                    if not substantive.has_indexable_text(transcript_text):
                        raise RuntimeError("知乎正文不足以入库（已拒绝仅标题入库）")
                    with session_factory() as article_db:
                        article_db.execute(
                            update(ContentPart)
                            .where(
                                ContentPart.content_item_id == item.content_item_id,
                                ContentPart.remote_part_id == "default",
                            )
                            .values(transcript_source=TRANSCRIPT_SOURCE_ARTICLE_TEXT)
                        )
                        article_db.commit()
                elif transcript_provider is not None:
                    # 平台名不在这里出现：谁能提供正文、按什么顺序取，由提取器契约
                    # （adapters/transcript.py）与它的注册表决定。B 站的字幕优先、
                    # 分P 顺序、取消语义、aclose 全部在 BilibiliTranscriptProvider 里，
                    # 与新平台走同一条路。
                    report(f"📺 提取 {type_tag} 正文 (字幕/语音): {title[:22]}...")
                    save_state(content_ref, status="downloading")
                    with session_factory() as part_db:
                        parts = part_db.scalars(select(ContentPart).where(
                            ContentPart.content_item_id == item.content_item_id
                        ).order_by(ContentPart.part_index)).all()
                    if not parts:
                        raise RuntimeError(f"{type_tag}缺少分P元数据，请先重新同步收藏夹")

                    part_request = TranscriptRequest(
                        platform=item_platform,
                        remote_item_id=platform_item_id,
                        title=title,
                        parts=tuple(
                            TranscriptPart(
                                content_part_id=part.id,
                                remote_part_id=part.remote_part_id,
                                part_index=part.part_index,
                                part_title=part.part_title or "",
                                duration=part.duration or 0,
                            )
                            for part in parts
                        ),
                        cancel_check=lambda: (
                            worker.is_cancelled(task_id)
                            or worker.is_platform_blocked(item_platform)
                        ),
                        checkpoint_text=transcript_text,
                    )
                    # 一次 asyncio.run 跑完整个平台提取（保持"每个内容一个事件循环"，
                    # 避免 AsyncClient 绑定到已销毁的循环上——BUG-04 的成因）。
                    transcript_result = asyncio.run(transcript_provider.fetch(part_request))
                    if transcript_result.cancelled:
                        # 取消是 pending 回退，不是失败；语义与旧实现逐位一致。
                        bail_if_cancelled(content_ref, claimed, item_platform)
                        return
                    rows_by_id = {part.id: part for part in parts}
                    part_transcripts.extend(
                        (rows_by_id[result.content_part_id], result.text, result.segments)
                        for result in transcript_result.parts
                        if result.content_part_id in rows_by_id
                    )
                    transcript_text = transcript_result.text
                    if bail_if_cancelled(content_ref, claimed, item_platform):
                        return
                    if transcript_result.parts:
                        # 来源归因按"每个分P自己声称的来源"分组写入，而不是一律写
                        # UNKNOWN。当前 B 站提取器只声称 unknown（抓取器不暴露字幕
                        # 与 ASR 之分），但结构上已经能承载真实值。
                        sources: dict[str, list[int]] = {}
                        for result in transcript_result.parts:
                            sources.setdefault(result.source, []).append(result.content_part_id)
                        with session_factory() as part_db:
                            for source, part_ids in sources.items():
                                part_db.execute(
                                    update(ContentPart)
                                    .where(ContentPart.id.in_(part_ids))
                                    .values(transcript_source=source)
                                )
                            part_db.commit()
                    save_state(content_ref, transcript_text=transcript_text, status="transcribing")
                else:
                    # 这是抖音视频的「下载音频 → ASR」路径。它必须是**显式**的提取
                    # 策略，而不是"剩下的都归这里"的兜底：
                    # 历史实现直接手写 https://www.douyin.com/video/{id}，于是任何新
                    # 登记平台的条目都会在这里拿一个伪造的抖音地址去下音频。
                    # 用注册表的提取策略门禁，新平台若没声明 audio_asr 就立刻大声失败。
                    if not platform_supports(item_platform, CAPABILITY_AUDIO_ASR):
                        raise RuntimeError(
                            f"平台 '{item_platform}' 未声明音频 ASR 提取能力"
                            f"（当前能力: {sorted(extraction_capabilities(item_platform)) or '无'}）；"
                            "拒绝回退到抖音地址"
                        )
                    # 视频封面不能替代音频正文；下载异常直接保留原始原因。
                    report(f"📹 下载音频: {title[:22]}...")
                    # Prefer the registry-owned URL over a mutable/stale database
                    # value. The stored URL is only a compatibility fallback for
                    # platforms whose item-specific URL cannot be reconstructed
                    # from the registry.
                    audio_url = build_canonical_url(item_platform, platform_item_id) or canonical_url
                    if not audio_url:
                        # 已登记平台却没有规范链接模板 = 注册表漏了字段，
                        # 不能靠拼抖音地址掩盖。
                        raise RuntimeError(
                            f"平台 '{item_platform}' 缺少 canonical_url_template，无法构造音频来源地址"
                        )
                    def _cancel_check() -> bool:
                        return worker.is_cancelled(task_id) or worker.is_platform_blocked(item_platform)

                    with audio_cache_lease(audio_cache_key(item_platform, platform_item_id)):
                        try:
                            audio_path = download_audio(
                                audio_url, platform_item_id,
                                platform=item_platform, cancel_check=_cancel_check,
                            )
                        except MediaDownloadCancelled as exc:
                            raise TranscriptionCancelled(str(exc)) from exc
                        if not audio_path or not audio_path.is_file():
                            raise RuntimeError("音频下载未生成可用文件")
                        if bail_if_cancelled(content_ref, claimed, item_platform):
                            return
                        save_state(content_ref, status="transcribing")
                        report(f"📹 语音转写: {title[:22]}...")

                        try:
                            # transcribe_to_text 内部会为超长音频自动分段；
                            # 短音频仍是一次调用，行为不变。
                            transcript_text = asr_service.transcribe_to_text(
                                audio_path,
                                cancel_check=_cancel_check,
                            )
                        except RuntimeError as exc:
                            # 同一套不猜异常消息文本的原则：ASR 抛出的裸
                            # RuntimeError 是否代表取消，靠再确认一次
                            # cancel_check() 判定，不靠字符串匹配。
                            if _cancel_check():
                                raise TranscriptionCancelled(str(exc)) from exc
                            raise
                        if not substantive.has_indexable_text(transcript_text):
                            raise RuntimeError("ASR 未能提取到实质音频正文（已拒绝仅标题入库）")
                        # 在收费 ASR 完成后先提交检查点，Embedding 失败可以直接续传。
                        save_state(content_ref, transcript_text=transcript_text)
                        try:
                            audio_path.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning("已保存转写，音频缓存暂未清理 [%s]: %s", platform_item_id, exc)

                if not substantive.has_indexable_text(transcript_text):
                    raise RuntimeError(f"未能提取到{type_tag}正文内容（已拒绝仅标题入库）")
                if is_note and not has_checkpoint:
                    save_state(content_ref, transcript_text=transcript_text)

                if part_transcripts:
                    # Each Bilibili page has independent vector IDs/metadata,
                    # preserving P-specific provenance and avoiding P1-only RAG.
                    for part, part_text, part_segments in part_transcripts:
                        if bail_if_cancelled(content_ref, claimed, item_platform):
                            return
                        chunks, start_seconds = _chunk_part(part_text, part_segments)
                        if not chunks:
                            raise RuntimeError(f"P{part.part_index} 正文切块为空")
                        header = f"{type_tag}标题：{clean_title_for_index(title)}\n分P：{part.part_title}"
                        if author:
                            header += f"\n作者：{author}"
                        if header not in chunks:
                            chunks = [header] + chunks
                            # 头部块没有时间轴，用 0 占位以保持与切块一一对应。
                            if start_seconds is not None:
                                start_seconds = [0.0] + start_seconds
                        embeddings = embedding_client.embed_texts(chunks)
                        if bail_if_cancelled(content_ref, claimed, item_platform):
                            return
                        if len(embeddings) != len(chunks) or any(not vector for vector in embeddings):
                            raise RuntimeError("Embedding 返回的向量数量或内容与正文切块不匹配")
                        chroma.upsert_video_chunks(
                            platform_item_id=platform_item_id, title=title, chunks=chunks, embeddings=embeddings,
                            platform=item_platform, content_item_id=item.content_item_id,
                            canonical_url=canonical_url, part_id=int(part.id), part_index=part.part_index,
                            start_seconds=start_seconds,
                        )
                    if bail_if_cancelled(content_ref, claimed, item_platform):
                        return
                    save_state(content_ref, status="done", error_message="", processed_at=datetime.now(timezone.utc))
                    logger.info("入库成功 (%s多P): %s (%d parts)", type_tag, platform_item_id, len(part_transcripts))
                    return

                chunks = build_fixed_chunks(transcript_text)
                if not chunks:
                    raise RuntimeError("正文文本切块为空")
                meta_chunk = f"{type_tag}标题：{clean_title_for_index(title)}"
                if author:
                    meta_chunk += f"\n作者：{author}"
                if meta_chunk not in chunks:
                    chunks = [meta_chunk] + chunks

                if bail_if_cancelled(content_ref, claimed, item_platform):
                    return
                report(f"✨ 向量化入库 ({type_tag}): {title[:20]}...")
                embeddings = embedding_client.embed_texts(chunks)
                if bail_if_cancelled(content_ref, claimed, item_platform):
                    return
                if len(embeddings) != len(chunks) or any(not vector for vector in embeddings):
                    raise RuntimeError("Embedding 返回的向量数量或内容与正文切块不匹配")
                chroma.upsert_video_chunks(
                    platform_item_id=platform_item_id,
                    title=title,
                    chunks=chunks,
                    embeddings=embeddings,
                    platform=item_platform,
                    content_item_id=item.content_item_id,
                    canonical_url=canonical_url,
                )
                if bail_if_cancelled(content_ref, claimed, item_platform):
                    return
                save_state(
                    content_ref,
                    status="done",
                    error_message="",
                    processed_at=datetime.now(timezone.utc),
                )
                logger.info("入库成功 (%s): %s (%d chunks)", type_tag, platform_item_id, len(chunks))
            except TranscriptionCancelled:
                # 取消要落到 bail_if_cancelled 现有的 pending 回退语义，
                # 不能像真实失败一样被写成 failed。
                bail_if_cancelled(content_ref, claimed, item_platform)
            except Exception as exc:
                logger.exception("入库失败: %s", content_ref)
                with progress_lock:
                    failed_count += 1
                if claimed:
                    try:
                        save_state(content_ref, status="failed", error_message=str(exc)[:1000])
                    except Exception:
                        logger.exception("无法保存入库失败状态: %s", content_ref)
            finally:
                with progress_lock:
                    completed_count += 1
                    worker.update_progress(
                        task_id, completed_count, total,
                        f"已处理 {completed_count}/{total} 个内容，失败 {failed_count} 个",
                    )

        def consume_items() -> None:
            from app.services.douyin_media_resolver import close_thread_local_browser
            try:
                while True:
                    if worker.is_cancelled(task_id):
                        return
                    with progress_lock:
                        content_ref = next(item_ids, None)
                    if content_ref is None:
                        return
                    process_one_video(content_ref)
            finally:
                # 确定性回收本工作线程复用的 headless Chromium，杜绝僵尸进程
                close_thread_local_browser()

        max_workers = min(3, total)
        logger.info("启动知识库入库流水线: 共 %d 个内容，工作线程数: %d", total, max_workers)
        report(f"正在启动入库流水线 (共 {total} 个内容)...")
        from concurrent.futures import ALL_COMPLETED
        from concurrent.futures import wait as _wait_futures

        executor = ThreadPoolExecutor(max_workers=max_workers)
        futures = [executor.submit(consume_items) for _ in range(max_workers)]
        try:
            # 固定三个消费者，避免为上万作品一次性创建上万个 Future。
            # 取消后仍保持任务活跃，直到所有消费者实际退出。否则维护接口会
            # 在子线程尚有写入能力时误判为空闲，清空后的向量可能被迟到结果复活。
            pending = set(futures)
            while pending:
                done, pending = _wait_futures(pending, timeout=3, return_when=ALL_COMPLETED)
                for fut in done:
                    exc = fut.exception()
                    if exc and not worker.is_cancelled(task_id):
                        raise exc
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
            if worker.is_cancelled(task_id):
                # 把本批残留的「下载中/转写中」回退为待入库
                try:
                    with session_factory() as db:
                        cids = db.scalars(
                            select(ContentItem.id).where(ContentItem.id.in_([r for r in content_refs if isinstance(r, int)]))
                        ).all()
                        if cids:
                            db.execute(
                                update(IngestionItem)
                                .where(
                                    IngestionItem.content_item_id.in_(cids),
                                    IngestionItem.status.in_(("downloading", "transcribing")),
                                )
                                .values(
                                    status="pending",
                                    error_message="已取消入库",
                                    next_retry_at=None,
                                    lease_owner=None,
                                    lease_expires_at=None,
                                )
                            )
                            db.commit()
                            self.invalidate_stats_cache()
                except Exception as exc:
                    logger.warning("取消后回退残留状态异常: %s", exc)
            try:
                clean_audio_cache()
            except Exception as exc:
                logger.warning("任务结束后清理音频缓存异常: %s", exc)
        if worker.is_cancelled(task_id):
            logger.info("知识库入库流水线已取消: 已处理 %d/%d", completed_count, total)
            return
        if failed_count:
            raise RuntimeError(f"入库处理结束：{failed_count}/{total} 个内容失败，请查看作品失败原因后重试")
        logger.info("知识库入库流水线全部执行完毕: 共 %d 个内容", total)

    def invalidate_stats_cache(self) -> None:
        """使统计缓存立即失效，促使下次查询重新计算最新统计。"""
        with self._stats_lock:
            self._stats_cache = None

    def get_stats(self, db: Session) -> dict:
        """Return a short-lived stale value while one request refreshes it."""
        now = time.monotonic()
        with self._stats_lock:
            cached = self._stats_cache
            if cached and now - cached[0] < self._STATS_TTL_SECONDS:
                return dict(cached[1])
            if cached and self._stats_refreshing:
                return dict(cached[1])
            self._stats_refreshing = True
        try:
            value = self._compute_stats(db)
        except Exception:
            with self._stats_lock:
                self._stats_refreshing = False
            raise
        with self._stats_lock:
            self._stats_refreshing = False
            self._stats_cache = (time.monotonic(), value)
        return dict(value)

    def _compute_stats(self, db: Session) -> dict:
        """
        获取知识库统计信息

        :param db: 数据库会话
        :return: 统计数据
        """
        # 各状态视频/内容数量（必须过滤 ContentItem.is_active 以保证与明细和收藏夹一致）
        base_ingestion = (
            select(IngestionItem.status, func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(ContentItem.is_active.is_(True))
            .group_by(IngestionItem.status)
        )
        status_map = dict(db.execute(base_ingestion).all())
        pending = status_map.get("pending", 0)
        done = status_map.get("done", 0)
        failed = status_map.get("failed", 0)
        downloading = status_map.get("downloading", 0)
        transcribing = status_map.get("transcribing", 0)

        # 细分统计视频与图文数量
        total_video = db.scalar(
            select(func.count(ContentItem.id)).where(
                ContentItem.is_active.is_(True), video_predicate(ContentItem.duration)
            )
        ) or 0
        total_note = db.scalar(
            select(func.count(ContentItem.id)).where(
                ContentItem.is_active.is_(True),
                note_predicate(ContentItem.duration),
            )
        ) or 0

        # 细分统计：视频与图文各状态 (通过 join ContentItem)
        v_pending = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(ContentItem.is_active.is_(True), IngestionItem.status == "pending", video_predicate(ContentItem.duration))
        ) or 0
        v_done = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(ContentItem.is_active.is_(True), IngestionItem.status == "done", video_predicate(ContentItem.duration))
        ) or 0
        v_failed = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(ContentItem.is_active.is_(True), IngestionItem.status == "failed", video_predicate(ContentItem.duration))
        ) or 0

        n_pending = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(
                ContentItem.is_active.is_(True),
                IngestionItem.status == "pending",
                note_predicate(ContentItem.duration),
            )
        ) or 0
        n_done = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(
                ContentItem.is_active.is_(True),
                IngestionItem.status == "done",
                note_predicate(ContentItem.duration),
            )
        ) or 0
        n_failed = db.scalar(
            select(func.count(IngestionItem.id))
            .join(ContentItem, ContentItem.id == IngestionItem.content_item_id)
            .where(
                ContentItem.is_active.is_(True),
                IngestionItem.status == "failed",
                note_predicate(ContentItem.duration),
            )
        ) or 0

        # ChromaDB 统计
        chroma = get_chroma_service()
        chroma_chunks = chroma.count()
        # Reading all Chroma metadata just to count distinct videos becomes an
        # O(N) memory spike at desktop-scale collections.  A completed durable
        # ingestion row is the authoritative count for this UI statistic.
        chroma_videos = int(done)

        return {
            "video_cache": {
                "pending": int(pending),
                "downloading": int(downloading),
                "transcribing": int(transcribing),
                "done": int(done),
                "failed": int(failed),
                "total_video": int(total_video),
                "total_note": int(total_note),
            },
            "detail": {
                "video": {
                    "total": int(total_video),
                    "done": int(v_done),
                    "pending": int(v_pending),
                    "failed": int(v_failed),
                },
                "note": {
                    "total": int(total_note),
                    "done": int(n_done),
                    "pending": int(n_pending),
                    "failed": int(n_failed),
                },
            },
            "content_types": {
                "total_video": int(total_video),
                "total_note": int(total_note),
            },
            "chromadb": {
                "total_chunks": chroma_chunks,
                "total_videos": chroma_videos,
            },
        }

    def get_progress(self, task_id: str) -> dict | None:
        """
        查询入库任务进度

        :param task_id: 任务 ID
        :return: 进度信息
        """
        return worker.get_progress(task_id)

    def cancel_sync(self, task_id: str) -> bool:
        """请求取消一个入库任务；正在处理的项目会结束当前步骤后停止。"""
        return worker.cancel(task_id)

    def list_pending_items(
        self,
        db: Session,
        collection_id: str | None = None,
        content_type: str = "all",
        page: int = 1,
        page_size: int = 50,
        platform: str | None = None,
    ) -> dict:
        """
        分批获取待入库的内容列表（支持海量数据按需分页与全局计数分离）

        :param db: 数据库会话
        :param collection_id: 可选，限定特定收藏夹（'all' 或 None 表示全部）
        :param content_type: 可选，'all' | 'video' | 'note'
        :param page: 页码（从 1 开始）
        :param page_size: 每页大小（默认 50，最大 100）
        :param platform: 可选，限定平台 (douyin | bilibili | all)
        :return: 包含 items, total, video_count, note_count, page, page_size, has_more 的字典
        """
        page = max(1, page)
        page_size = max(1, min(100, page_size))

        base_query = (
            select(
                ContentItem.id.label("content_item_id"),
                ContentItem.remote_item_id.label("platform_item_id"),
                ContentItem.platform,
                ContentItem.title,
                IngestionItem.status,
                ContentItem.author,
                ContentItem.duration,
                ContentItem.cover_url,
                ContentItem.updated_at.label("latest_updated"),
            )
            .join(
                IngestionItem,
                IngestionItem.content_item_id == ContentItem.id,
            )
            .where(
                IngestionItem.status.in_(("pending", "failed")),
                ContentItem.is_active.is_(True),
            )
        )

        if platform and platform != "all":
            base_query = base_query.where(ContentItem.platform == platform)

        if collection_id and collection_id != "all":
            collection = resolve_collection(db, collection_id, platform)
            coll = collection.id if collection else None
            if coll:
                base_query = base_query.join(
                    CollectionItemRelation,
                    CollectionItemRelation.content_item_id == ContentItem.id,
                ).where(
                    CollectionItemRelation.collection_id == coll,
                    CollectionItemRelation.is_active.is_(True),
                )
            else:
                return {
                    "items": [],
                    "total": 0,
                    "video_count": 0,
                    "note_count": 0,
                    "page": page,
                    "page_size": page_size,
                    "has_more": False,
                }

        base_grouped = base_query.group_by(ContentItem.id)
        subq = base_grouped.subquery()

        # 计算全局各分类总数（在当前 collection 作用域内）
        count_stats = db.execute(
            select(
                func.count().label("total"),
                func.sum(case((video_predicate(subq.c.duration), 1), else_=0)).label("video_count"),
                func.sum(case((note_predicate(subq.c.duration), 1), else_=0)).label("note_count"),
            )
        ).one()

        total_all = count_stats.total or 0
        total_video = int(count_stats.video_count or 0)
        total_note = int(count_stats.note_count or 0)

        # 根据 content_type 确定当前列表的分页总数与过滤
        items_query = select(subq)
        if content_type == "video":
            items_query = items_query.where(video_predicate(subq.c.duration))
            current_total = total_video
        elif content_type == "note":
            items_query = items_query.where(note_predicate(subq.c.duration))
            current_total = total_note
        else:
            current_total = total_all

        # 排序与分页切片
        offset = (page - 1) * page_size
        items_query = (
            items_query
            .order_by(desc(subq.c.latest_updated), desc(subq.c.platform_item_id))
            .offset(offset)
            .limit(page_size)
        )

        rows = db.execute(items_query).all()

        items = []
        for r in rows:
            item_platform = getattr(r, "platform", "douyin")
            items.append({
                "id": r.content_item_id,
                "platform_item_id": r.platform_item_id,
                "platform": item_platform,
                "title": r.title,
                "author": r.author,
                "duration": r.duration or 0,
                "item_type": content_kind_for(item_platform, r.duration),
                "cover_url": r.cover_url or "",
                "status": r.status or "pending",
            })

        has_more = (offset + len(items)) < current_total

        return {
            "items": items,
            "total": current_total,
            "video_count": total_video,
            "note_count": total_note,
            "page": page,
            "page_size": page_size,
            "has_more": has_more,
        }

    def delete_video(self, db: Session, platform_item_id: str, platform: str | None = None) -> dict:
        """
        删除已入库内容

        清理 ChromaDB 向量、重置 IngestionItem 状态、删除音频缓存。

        :param db: 数据库会话
        :param platform_item_id: 平台内容 ID
        :return: 删除结果
        :raises ValueError: 内容不存在或正在入库中
        """
        item_query = (
            select(ContentItem, IngestionItem)
            .join(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
            .where(ContentItem.remote_item_id == platform_item_id)
        )
        if platform and platform != "all":
            item_query = item_query.where(ContentItem.platform == platform)
        matches = db.execute(item_query).all()
        if len(matches) > 1:
            raise ValueError("内容 ID 在多个平台存在，请指定平台后重试")
        item = matches[0] if matches else None

        if item is None:
            raise ValueError(f"内容 {platform_item_id} 不存在")
        content_item, ingestion = item
        if ingestion.status in ("downloading", "transcribing"):
            raise ValueError("内容正在入库中，无法删除")

        # 1. 删除 ChromaDB 向量
        chroma = get_chroma_service()
        chroma.delete_by_video(platform_item_id, platform=content_item.platform, content_item_id=content_item.id)

        # 2. 重置 IngestionItem
        ingestion.status = "pending"
        ingestion.attempt_count = 0
        ingestion.transcript_text = ""
        ingestion.summary = ""
        ingestion.transcript_checkpoint = ""
        ingestion.index_manifest = ""
        ingestion.error_code = None
        ingestion.error_message = ""
        # 重置：正文同时被清空，与 substantive.has_indexable_text("") 一致。
        ingestion.has_substantive_content = False
        ingestion.processed_at = None
        ingestion.next_retry_at = None
        ingestion.lease_owner = None
        ingestion.lease_expires_at = None

        # 3. 清理音频缓存
        audio_dir = Path(settings.audio_cache_dir)
        for ext in (".mp3", ".wav", ".m4a", ".webm", ".opus"):
            audio_file = audio_dir / f"{platform_item_id}{ext}"
            if audio_file.exists():
                audio_file.unlink(missing_ok=True)

        db.commit()
        self.invalidate_stats_cache()
        logger.info("内容已重置为待入库: %s", platform_item_id)
        return {"platform_item_id": platform_item_id, "platform": content_item.platform, "status": "pending"}


# 全局单例
knowledge_service = KnowledgeService()
