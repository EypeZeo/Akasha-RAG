"""
收藏夹同步服务模块 (v0.7.0 Multi-Platform)

负责将从各平台抓取的快照数据与本地数据库进行差异对齐：
- 支持平台隔离与快照完整性门禁 (Partial Sync Protection)
- 新增/更新收藏夹与作品实体 (ContentItem)
- 管理多对多成员关系 (CollectionItemRelation)
- 同步持久化 IngestionItem 与 ContentPart
- 提供高性能 SQL Keyset/Offset 分页接口，杜绝内存泄漏
"""
from __future__ import annotations

import base64
import json
import logging
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import case, desc, func, select
from sqlalchemy import update as sql_update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
)
from app.services.chroma_service import get_chroma_service
from app.services.collection_scope import resolve_collection
from app.services.content_kind import content_kind_for, is_note, note_predicate, video_predicate
from app.services.douyin_collector import (
    FavoriteScrapedCollection,
    FavoriteScrapedVideo,
    FavoriteScrapeSnapshot,
    collector,
)
from app.services.platform_registry import build_canonical_url
from app.services.zhihu_collector import zhihu_collector

logger = logging.getLogger(__name__)

ALL_COLLECTION_ID = "all"
ALL_COLLECTION_TITLE = "全部收藏"


def _utcnow() -> datetime:
    """Naive UTC datetime, matching how `func.now()` stores SQLite timestamps
    elsewhere in this schema (`datetime.utcnow()` itself is deprecated in 3.12+)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ensure_content_item_enrichment_column(engine: Engine) -> None:
    """Idempotently extend existing SQLite installations with `last_enriched_at`.

    Same pattern as account_state.py::ensure_source_account_profile_columns --
    a plain ALTER TABLE, not a full migration.py table rebuild.
    """
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as connection:
        columns = {
            row[1] for row in connection.exec_driver_sql("PRAGMA table_info(content_items)")
        }
        if "last_enriched_at" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE content_items ADD COLUMN last_enriched_at DATETIME"
            )


class FavoritesService:
    """
    多平台收藏夹同步与查询服务
    """

    def save_snapshot_to_db(self, db: Session, snapshot: FavoriteScrapeSnapshot) -> dict:
        """Publish a snapshot only while ingestion cannot claim or write rows."""
        from app.services.worker import worker

        with worker.submission_guard():
            if worker.has_active_tasks():
                raise RuntimeError("入库任务仍在执行或排队，请等待任务结束后同步收藏夹")
            return self._save_snapshot_to_db(db, snapshot)

    def _save_snapshot_to_db(self, db: Session, snapshot: FavoriteScrapeSnapshot) -> dict:
        """
        将抓取的收藏夹快照持久化到本地数据库中并完成差异对齐

        :param db: 数据库会话
        :param snapshot: 抓取快照
        :return: 同步统计
        """
        platform = getattr(snapshot, "platform", "douyin")
        collections_by_platform = self._sync_collections(db, snapshot)
        added_v, removed_v, added_n, removed_n = self._sync_videos_and_cache(
            db, snapshot, collections_by_platform
        )
        db.commit()
        # The status panel uses a short-lived cache, so a successful sync must
        # publish its new pending/done counts immediately.
        from app.services.knowledge_service import knowledge_service
        knowledge_service.invalidate_stats_cache()

        total_collections = (
            db.scalar(
                select(func.count()).select_from(FavoriteCollection).where(
                    FavoriteCollection.platform == platform,
                    FavoriteCollection.is_active.is_(True),
                )
            )
            or 0
        )
        total_videos = (
            db.scalar(
                select(func.count(ContentItem.id)).where(
                    ContentItem.platform == platform,
                    ContentItem.is_active.is_(True),
                )
            )
            or 0
        )

        active_videos = (
            db.scalar(
                select(func.count(ContentItem.id)).where(
                    ContentItem.platform == platform,
                    ContentItem.is_active.is_(True),
                    video_predicate(ContentItem.duration),
                )
            )
            or 0
        )
        active_notes = (
            db.scalar(
                select(func.count(ContentItem.id)).where(
                    ContentItem.platform == platform,
                    ContentItem.is_active.is_(True),
                    note_predicate(ContentItem.duration),
                )
            )
            or 0
        )
        invalid_count = getattr(snapshot, "invalid_count", 0)

        return {
            "platform": platform,
            "collections_total": int(total_collections),
            "videos_total": int(total_videos),
            "videos_count": int(active_videos),
            "notes_count": int(active_notes),
            "invalid_count": int(invalid_count),
            "added_videos": added_v,
            "removed_videos": removed_v,
            "added_notes": added_n,
            "removed_notes": removed_n,
            "added_total": added_v + added_n,
            "removed_total": removed_v + removed_n,
        }

    async def sync_from_douyin(self, db: Session, force: bool = True) -> dict:
        """
        从抖音同步收藏夹数据
        """
        snapshot = await collector.fetch_snapshot(
            max_collections=100, max_videos_per_collection=500, force=force
        )
        if getattr(snapshot, "is_cached", False):
            raise RuntimeError("Live Douyin sync failed. Local favorites were kept.")
        result = await asyncio.to_thread(self.save_snapshot_to_db, db, snapshot)
        result["snapshot_complete"] = getattr(snapshot, "is_complete", True)
        result["observed_works"] = len(snapshot.videos)
        return result

    async def sync_from_bilibili(self, db: Session) -> dict:
        """
        从 Bilibili 同步收藏夹数据（剔除失效、私密、下架视频）
        """
        import asyncio
        from app.services.bilibili.client import bilibili_client

        if not bilibili_client.is_logged_in:
            raise RuntimeError("Bilibili 账号未登录，请先在设置中扫码登录 B站")

        folders = await bilibili_client.get_user_favorites()
        collections_data: list[FavoriteScrapedCollection] = []
        videos_by_id: dict[str, FavoriteScrapedVideo] = {}

        total_folder_reported = 0
        total_fetched = 0
        invalid_items_count = 0

        for f in folders:
            folder_id = str(f.get("id"))
            title = f.get("title", "")
            media_count = int(f.get("media_count") or 0)
            total_folder_reported += media_count
            collections_data.append(
                FavoriteScrapedCollection(
                    platform_collection_id=folder_id,
                    title=title,
                    video_count=media_count,
                    cover_url=f.get("cover") or "",
                )
            )

            # 分页拉取该收藏夹下的全部视频
            pn = 1
            fetched = 0
            while True:
                resp = await bilibili_client.get_favorite_content(folder_id, pn=pn, ps=20)
                medias = resp.get("medias") or []
                fetched += len(medias)
                for m in medias:
                    bvid = m.get("bvid")
                    # 剔除失效/不可见/异常稿件
                    is_invalid = (
                        not bvid
                        or m.get("attr", 0) != 0
                        or "失效" in m.get("title", "")
                        or m.get("type") == 0
                    )
                    if is_invalid:
                        invalid_items_count += 1
                        continue

                    if bvid not in videos_by_id:
                        upper = m.get("upper") or {}
                        author_name = upper.get("name") if isinstance(upper, dict) else ""
                        videos_by_id[bvid] = FavoriteScrapedVideo(
                            platform_item_id=bvid,
                            url=f"https://www.bilibili.com/video/{bvid}",
                            title=m.get("title", ""),
                            author=author_name or "",
                            duration=int(m.get("duration") or 0),
                            collection_ids={folder_id},
                        )
                    else:
                        videos_by_id[bvid].collection_ids.add(folder_id)

                if not resp.get("has_more"):
                    break
                pn += 1
                if not medias or pn > max(1, (media_count + 19) // 20) + 2:
                    break
                await asyncio.sleep(0.05)
            total_fetched += fetched
            logger.info("B站收藏夹 [%s] 拉取完毕: 有效内容 %d 条 (元数据统计 %d 条)", title, fetched, media_count)

        # 针对视频分P探测，剔除下架/不可见稿件
        invalid_video_ids = set()

        # BUG-10/NET-04: 预读已存在的 last_enriched_at / ContentPart 快照，
        # 判断哪些视频真的需要重新调用 get_video_info。P1-3：这一步必须用
        # 独立的短生命周期只读 session，不能占着传入的 db 跨网络 await
        # 持有 SQLite 连接/事务。
        from app.db.session import session_factory

        remote_ids = list(videos_by_id.keys())
        existing_snapshot: dict[str, dict] = {}
        if remote_ids:
            with session_factory() as read_db:
                rows = read_db.execute(
                    select(ContentItem.id, ContentItem.remote_item_id, ContentItem.last_enriched_at)
                    .where(ContentItem.platform == "bilibili", ContentItem.remote_item_id.in_(remote_ids))
                ).all()
                item_ids = [r.id for r in rows]
                parts_by_item: dict[int, list[dict]] = {}
                if item_ids:
                    part_rows = read_db.execute(
                        select(ContentPart.content_item_id, ContentPart.remote_part_id,
                               ContentPart.part_index, ContentPart.part_title, ContentPart.duration)
                        .where(ContentPart.content_item_id.in_(item_ids))
                    ).all()
                    for pr in part_rows:
                        parts_by_item.setdefault(pr.content_item_id, []).append({
                            "remote_part_id": pr.remote_part_id,
                            "part_index": pr.part_index,
                            "part_title": pr.part_title,
                            "duration": pr.duration,
                        })
                for r in rows:
                    existing_snapshot[r.remote_item_id] = {
                        "last_enriched_at": r.last_enriched_at,
                        "parts": parts_by_item.get(r.id, []),
                    }
            # read_db closed here -- everything below is either in-memory or
            # the real network calls; the short-lived session never overlaps
            # with them.

        ttl = timedelta(hours=settings.bilibili_enrichment_ttl_hours)
        now = _utcnow()
        to_enrich: list[FavoriteScrapedVideo] = []
        for v in videos_by_id.values():
            snap = existing_snapshot.get(v.platform_item_id)
            is_only_placeholder = (
                snap is not None
                and len(snap["parts"]) == 1
                and snap["parts"][0]["remote_part_id"] == "default"
            )
            if (
                snap is None
                or not snap["parts"]
                or is_only_placeholder
                or snap["last_enriched_at"] is None
                or now - snap["last_enriched_at"] > ttl
            ):
                to_enrich.append(v)
            else:
                # TTL 内，已经有真实分 P 数据——复用，不重新请求。
                v.parts = [dict(p) for p in snap["parts"]]

        async def _enrich_video(v: FavoriteScrapedVideo) -> None:
            try:
                info = await bilibili_client.get_video_info(v.platform_item_id)
                pages = info.get("pages") or []
                v.parts = [
                    {
                        "remote_part_id": str(page["cid"]),
                        "part_index": int(page.get("page") or index),
                        "part_title": str(page.get("part") or f"P{index}"),
                        "duration": int(page.get("duration") or 0),
                    }
                    for index, page in enumerate(pages, start=1)
                    if page.get("cid")
                ]
                # 只有这里——get_video_info 真的成功——才允许 last_enriched_at
                # 推进；_sync_videos_and_cache 还会再要求这次持久化本身也
                # 成功才真的写这个时间戳。
                v.freshly_enriched = True
            except Exception as exc:
                err_str = str(exc)
                if "不可见" in err_str or "不存在" in err_str or "404" in err_str or "删除" in err_str:
                    logger.warning("B站视频已失效/不可见 [%s]: %s，已从同步清单排除", v.platform_item_id, exc)
                    invalid_video_ids.add(v.platform_item_id)
                else:
                    logger.warning("获取视频详情失败 [%s]: %s (降级保留基本条目)", v.platform_item_id, exc)
                    # 网络/API 失败：不能把 v.parts 清空——如果这个视频之前
                    # 已经有真实分 P 数据，清空会让下游把它当成"从来没有过
                    # 真实分 P"，插入一个多余的 default 占位行、和已有的真实
                    # parts 同时残留。失败时复用上一次已知的数据，不清空。
                    previous = existing_snapshot.get(v.platform_item_id)
                    v.parts = [dict(p) for p in previous["parts"]] if previous else []

        # 分批执行，避免冷同步（大量视频都需要富化）一次性创建成百上千个
        # 等待同一信号量的协程/任务；这限定的是这一次 sync_from_bilibili()
        # 调用自己的并发，bilibili_max_concurrency 信号量本身仍然是按事件
        # 循环存储、范围不变。
        batch_size = max(1, settings.bilibili_max_concurrency * 4)
        for start in range(0, len(to_enrich), batch_size):
            batch = to_enrich[start : start + batch_size]
            await asyncio.gather(*[_enrich_video(v) for v in batch])

        for bad_id in invalid_video_ids:
            videos_by_id.pop(bad_id, None)

        missing_diff = max(0, total_folder_reported - total_fetched)
        total_invalid_count = invalid_items_count + len(invalid_video_ids) + missing_diff

        snapshot = FavoriteScrapeSnapshot(
            collections=collections_data,
            videos=list(videos_by_id.values()),
            platform="bilibili",
            is_complete=True,
            invalid_count=total_invalid_count,
        )
        return await asyncio.to_thread(self.save_snapshot_to_db, db, snapshot)

    async def sync_from_zhihu(self, db: Session) -> dict:
        """Read the single local Zhihu session and persist its article snapshot."""
        snapshot = await asyncio.to_thread(zhihu_collector.sync_favorites_sync)
        return await asyncio.to_thread(self.save_snapshot_to_db, db, snapshot)

    async def sync_from_youtube(self, db: Session) -> dict:
        """同步 YouTube 收藏：WL / LL 解析页面，自建播放列表走 yt-dlp flat。

        WL 和 LL 通过服务端渲染的页面读取。LL 条目缺失的时长从作品元数据补全，
        并按配置的有效期缓存。直播不会进入知识库入库流程。

        单个收藏夹失败不影响其它收藏夹；全部失败才算失败。
        """
        import asyncio

        from app.services.youtube.client import (
            YoutubeClientError,
            default_client_factory,
        )

        client = default_client_factory()
        if not client.is_logged_in:
            raise RuntimeError("YouTube 账号未登录，请先在设置中完成登录")

        collections: list[FavoriteScrapedCollection] = []
        videos_by_id: dict[str, FavoriteScrapedVideo] = {}
        errors: dict[str, str] = {}
        skipped_live = 0
        unresolved_videos: list[str] = []

        def merge(items, collection_id: str) -> int:
            """把一批条目并入快照；直播在这里被丢弃。"""
            nonlocal skipped_live
            accepted = 0
            for item in items:
                if item.is_live:
                    skipped_live += 1
                    continue
                existing = videos_by_id.get(item.video_id)
                if existing is None:
                    videos_by_id[item.video_id] = FavoriteScrapedVideo(
                        platform_item_id=item.video_id,
                        url=build_canonical_url("youtube", item.video_id),
                        title=item.title,
                        author=item.author,
                        duration=item.duration,
                        collection_ids={collection_id},
                    )
                else:
                    existing.collection_ids.add(collection_id)
                    if existing.duration is None and item.duration is not None:
                        existing.duration = item.duration
                accepted += 1
            return accepted

        # 1) 系统收藏夹：稍后观看 / 喜欢的视频
        for playlist_id, title, fetch in (
            ("WL", "稍后观看", client.fetch_watch_later),
            ("LL", "赞过的视频", client.fetch_liked),
        ):
            try:
                page = await fetch()
            except YoutubeClientError as exc:
                errors[playlist_id] = str(exc)
                logger.warning("YouTube 收藏夹 %s 读取失败: %s", playlist_id, exc)
                continue
            collections.append(
                FavoriteScrapedCollection(
                    platform_collection_id=playlist_id, title=title, video_count=len(page.items)
                )
            )
            merge(page.items, playlist_id)

        # 2) 自建播放列表：先枚举，再用 yt-dlp flat 取条目（时长齐全）
        try:
            playlists = await client.list_playlists()
        except YoutubeClientError as exc:
            errors["playlists"] = str(exc)
            playlists = []
        for meta in playlists:
            try:
                items = await asyncio.to_thread(
                    client.fetch_playlist_videos_flat, meta.playlist_id
                )
            except YoutubeClientError as exc:
                errors[meta.playlist_id] = str(exc)
                logger.warning("YouTube 播放列表 %s 读取失败: %s", meta.playlist_id, exc)
                continue
            collections.append(
                FavoriteScrapedCollection(
                    platform_collection_id=meta.playlist_id,
                    title=meta.title or meta.playlist_id,
                    video_count=len(items),
                )
            )
            merge(items, meta.playlist_id)

        if not videos_by_id and not collections:
            detail = "；".join(f"{key}: {value}" for key, value in errors.items()) or "无内容"
            raise RuntimeError(f"YouTube 同步失败（{detail}）")

        # 3) 时长补全：只处理"不知道时长"的条目（当前就是 LL），带 TTL
        def drop(video_id: str) -> None:
            """从快照里摘掉一条内容，并把所属收藏夹的计数同步减一。

            计数必须跟着减：否则列表页显示"N 个"，点进去少一条，用户会以为
            同步坏了。这不是显示问题，而是两个数字互相打架。
            """
            video = videos_by_id.pop(video_id, None)
            if video is None:
                return
            for collection in collections:
                if collection.platform_collection_id in video.collection_ids:
                    collection.video_count = max(0, collection.video_count - 1)

        pending = [v for v in videos_by_id.values() if v.duration is None]
        enriched_count = 0
        if pending:
            enriched_count, live_ids = await self._enrich_youtube_durations(client, db, pending)
            for video_id in live_ids:
                # 补全时才发现是直播：同样丢弃，不写进快照。
                if video_id in videos_by_id:
                    skipped_live += 1
                drop(video_id)

        for video in list(videos_by_id.values()):
            if video.duration is None:
                unresolved_videos.append(video.platform_item_id)
                drop(video.platform_item_id)

        snapshot = FavoriteScrapeSnapshot(
            collections=collections,
            videos=list(videos_by_id.values()),
            platform="youtube",
            is_complete=not errors and not unresolved_videos,
            invalid_count=skipped_live + len(unresolved_videos),
        )
        result = await asyncio.to_thread(self.save_snapshot_to_db, db, snapshot)
        result.update({
            "partial": bool(errors),
            "is_complete": snapshot.is_complete,
            "errors": errors,
            "skipped_live": skipped_live,
            # 时长补不上就不入库：duration=0 会被判成"图文"，然后进抖音图集分支。
            # 宁可显式跳过并计数，也不写一条注定走错分支的记录。
            "unresolved_duration": unresolved_videos[:50],
            "unresolved_duration_count": len(unresolved_videos),
            "enriched": enriched_count,
            "summary_message": (
                f"已同步 {result.get('videos_total', 0)} 个 YouTube 内容"
                + (f"，跳过直播 {skipped_live} 个" if skipped_live else "")
                + (f"，{len(unresolved_videos)} 个无法获取时长已跳过" if unresolved_videos else "")
                + ("，部分收藏夹读取失败" if errors else "，同步已完成。")
            ),
        })
        return result

    async def _enrich_youtube_durations(self, client, db: Session, videos: list):
        """补全缺失时长（YT-08）：TTL 内不重复请求，限并发、带间隔。

        返回 ``(补全成功的条数, 补全时才发现是直播的 video_id 列表)``。
        用 ``ContentItem.last_enriched_at`` 作为 TTL 依据（与 B 站同一列、同一语义），
        所以"同一批视频反复同步"不会反复打 YouTube；补全成功的条目带
        ``freshly_enriched``，由 ``_sync_videos_and_cache`` 写回时间戳。
        """
        from app.db.session import session_factory
        from app.services.youtube.client import YoutubeClientError

        ids = [video.platform_item_id for video in videos]
        ttl_seconds = settings.youtube_enrichment_ttl_hours * 3600
        now = _utcnow()
        fresh_ids: set[str] = set()
        with session_factory() as read_db:
            rows = read_db.execute(
                select(ContentItem.remote_item_id, ContentItem.last_enriched_at)
                .where(ContentItem.platform == "youtube", ContentItem.remote_item_id.in_(ids))
            ).all()
            for remote_id, last_enriched in rows:
                if last_enriched and (now - last_enriched).total_seconds() < ttl_seconds:
                    fresh_ids.add(remote_id)

        semaphore = asyncio.Semaphore(max(1, settings.youtube_enrichment_concurrency))
        enriched = 0
        live_ids: list[str] = []

        async def enrich_one(video) -> None:
            nonlocal enriched
            if video.platform_item_id in fresh_ids:
                # TTL 内：不重复请求，但仍然标记为"已富化"，避免下次又试。
                video.freshly_enriched = True
                enriched += 1
                return
            async with semaphore:
                try:
                    meta = await asyncio.to_thread(client.probe_video, video.platform_item_id)
                except YoutubeClientError as exc:
                    logger.info("YouTube 时长补全失败 [%s]: %s", video.platform_item_id, exc)
                    return
                await asyncio.sleep(settings.youtube_enrichment_interval_seconds)
            if meta.get("is_live"):
                live_ids.append(video.platform_item_id)
                return
            duration = meta.get("duration")
            if isinstance(duration, int) and duration > 0:
                video.duration = duration
                video.freshly_enriched = True
                enriched += 1

        await asyncio.gather(*(enrich_one(video) for video in videos))
        return enriched, live_ids
    def _sync_collections(
        self,
        db: Session,
        snapshot: FavoriteScrapeSnapshot,
    ) -> dict[str, FavoriteCollection]:
        """
        同步收藏夹表（严格隔离平台作用域）
        """
        platform = getattr(snapshot, "platform", "douyin")
        is_complete = getattr(snapshot, "is_complete", True)

        existing = (
            db.execute(
                select(FavoriteCollection).where(FavoriteCollection.platform == platform)
            )
            .scalars()
            .all()
        )
        existing_map = {row.remote_collection_id: row for row in existing}

        seen: set[str] = set()
        for col in snapshot.collections:
            remote_col_id = getattr(col, "remote_collection_id", None) or getattr(col, "platform_collection_id")
            seen.add(remote_col_id)
            row = existing_map.get(remote_col_id)

            if row is None:
                row = FavoriteCollection(
                    platform=platform,
                    remote_collection_id=remote_col_id,
                    title=col.title,
                    video_count=col.video_count,
                    is_active=True,
                )
                db.add(row)
                existing_map[remote_col_id] = row
            else:
                row.title = col.title
                row.video_count = col.video_count
                row.is_active = True

        # 安全门禁：仅当快照为完整抓取时，才允许将快照中未见到的收藏夹标记为失效
        if is_complete and seen:
            for row in existing:
                if row.remote_collection_id not in seen:
                    row.is_active = False

        db.flush()
        return existing_map

    def _sync_videos_and_cache(
        self,
        db: Session,
        snapshot: FavoriteScrapeSnapshot,
        collections_by_platform: dict[str, FavoriteCollection],
    ) -> tuple[int, int, int, int]:
        """
        同步内容资产表 (ContentItem)、关联表 (CollectionItemRelation) 与入库表 (IngestionItem)
        """
        platform = getattr(snapshot, "platform", "douyin")
        is_complete = getattr(snapshot, "is_complete", True)

        desired_pairs: dict[tuple[int, str], dict] = {}
        desired_video_payload: dict[str, dict] = {}

        for video in snapshot.videos:
            remote_id = video.platform_item_id
            payload = {
                "url": video.url,
                "title": video.title,
                "author": video.author,
                "duration": video.duration,
                "parts": video.parts,
                "freshly_enriched": getattr(video, "freshly_enriched", False),
                "text_content": getattr(video, "text_content", "") or "",
            }
            desired_video_payload[remote_id] = payload

            for collection_platform_id in video.collection_ids:
                collection = collections_by_platform.get(collection_platform_id)
                if collection is None:
                    continue
                desired_pairs[(collection.id, remote_id)] = {
                    "collection_id": collection.id,
                    "remote_item_id": remote_id,
                    **payload,
                }

        # 1. 查找并同步本平台现有的 ContentItem
        existing_items = (
            db.execute(select(ContentItem).where(ContentItem.platform == platform))
            .scalars()
            .all()
        )
        existing_item_map = {item.remote_item_id: item for item in existing_items}
        previous_active_durations = {
            item.remote_item_id: item.duration or 0 for item in existing_items if item.is_active
        }
        desired_video_ids = set(desired_video_payload)

        # 2. 新增或更新 ContentItem
        for remote_id, payload in desired_video_payload.items():
            item = existing_item_map.get(remote_id)
            duration_val = payload["duration"] or 0
            kind = content_kind_for(platform, duration_val)
            canonical = build_canonical_url(platform, remote_id, fallback_url=payload["url"])
            if item is None:
                item = ContentItem(
                    platform=platform,
                    remote_item_id=remote_id,
                    canonical_url=canonical,
                    title=payload["title"],
                    author=payload["author"],
                    duration=duration_val,
                    video_url=payload["url"],
                    content_kind=kind,
                    part_count=max(1, len(payload.get("parts") or [])),
                    is_active=True,
                )
                db.add(item)
                existing_item_map[remote_id] = item
            else:
                item.title = payload["title"]
                item.author = payload["author"]
                item.duration = duration_val
                item.video_url = payload["url"]
                item.canonical_url = canonical
                # Keep the denormalized kind in lockstep with duration. A
                # provider can correct metadata between syncs; leaving the old
                # value here creates two classifications for one row.
                item.content_kind = kind
                item.part_count = max(1, len(payload.get("parts") or []))
                item.is_active = True

        db.flush()

        # Synchronize provider pages. Two distinct cases (BUG-10/NET-04):
        #
        # 1. No real provider part data this round (Douyin never has any;
        #    Bilibili falls back here before/between successful enrichment).
        #    Keep this cheap and non-destructive: add the single "default"
        #    placeholder row if missing, otherwise just refresh its
        #    title/duration in place. This must NOT fall into case 2 below --
        #    an unrelated Douyin title edit would otherwise wipe every
        #    existing video's transcript and vectors on every sync.
        #
        # 2. Real provider parts are present (freshly fetched, or reused from
        #    cache because the enrichment TTL hasn't expired). Diff against
        #    what's actually stored using (remote_part_id, part_index,
        #    title, duration); any difference -- added/removed/renamed/
        #    re-timed parts, or upgrading from a "default" placeholder to
        #    real parts -- means the previously generated transcript/vectors
        #    no longer match today's part layout, so it must be rebuilt from
        #    scratch, not silently left stale alongside new part rows.
        existing_parts = (
            db.execute(
                select(ContentPart).where(
                    ContentPart.content_item_id.in_([it.id for it in existing_item_map.values()])
                )
            )
            .scalars()
            .all()
        )
        existing_parts_by_item: dict[int, list[ContentPart]] = {}
        for p in existing_parts:
            existing_parts_by_item.setdefault(p.content_item_id, []).append(p)

        for remote_id, item in existing_item_map.items():
            payload = desired_video_payload.get(remote_id, {})
            real_parts = payload.get("parts") or []
            existing_for_item = existing_parts_by_item.get(item.id, [])

            if not real_parts:
                default_row = next((p for p in existing_for_item if p.remote_part_id == "default"), None)
                if default_row is None:
                    # 创建 ContentPart 是"计划"，不是"正文"：此处不写
                    # transcript_source（列默认 TRANSCRIPT_SOURCE_UNSET），
                    # 正文来源只在正文真的产生处写入。
                    db.add(ContentPart(content_item_id=item.id, remote_part_id="default", part_index=1,
                        part_title=item.title, duration=item.duration,
                        transcript_version="1", time_range=f"0-{item.duration}"))
                else:
                    default_row.part_title = item.title
                    default_row.duration = item.duration
                    default_row.time_range = f"0-{item.duration}"
                if payload.get("freshly_enriched"):
                    # 无分P 的平台（抖音 / YouTube）走的就是这条 "default" 行。
                    # 这里不写 last_enriched_at，那些平台的富化 TTL 就永远不会生效
                    # ——表现为每次同步都把整批视频重新打一遍上游。
                    item.last_enriched_at = _utcnow()
                continue

            desired_keys = {
                (str(p["remote_part_id"]), int(p["part_index"]), str(p["part_title"]), int(p["duration"]))
                for p in real_parts
            }
            existing_keys = {
                (p.remote_part_id, p.part_index, p.part_title, p.duration) for p in existing_for_item
            }

            if existing_keys == desired_keys:
                if payload.get("freshly_enriched"):
                    item.last_enriched_at = _utcnow()
                continue

            if existing_for_item:
                # A previously-known item's parts genuinely changed (added/
                # removed/renamed/re-timed, or upgrading from a "default"
                # placeholder to real parts) -- the previously generated
                # transcript/vectors no longer match today's part layout.
                # Chroma and SQLite have no shared transaction (same
                # ordering as BUG-02's clear-all): clear the vectors first,
                # so a retry after a later SQLite failure just re-clears an
                # already-empty collection instead of leaving stale vectors
                # while the DB still claims they don't exist. Flush the
                # deletes before inserting the new rows -- they can share a
                # (content_item_id, remote_part_id) key, and the unique
                # constraint would otherwise fire against the not-yet-
                # executed deletes.
                get_chroma_service().delete_by_video(remote_id, platform=platform, content_item_id=item.id)
                for stale in existing_for_item:
                    db.delete(stale)
                db.execute(
                    sql_update(IngestionItem)
                    .where(IngestionItem.content_item_id == item.id)
                    .values(
                        status="pending",
                        attempt_count=0,
                        transcript_text="",
                        summary="",
                        transcript_checkpoint="",
                        index_manifest="",
                        error_code=None,
                        error_message="",
                        # 重置：正文同时被清空，与 substantive.has_indexable_text("")
                        # 一致。该标志的取值定义在 app/services/substantive.py，
                        # 流水线写入点在 KnowledgeService.save_state。
                        has_substantive_content=False,
                        processed_at=None,
                        next_retry_at=None,
                        lease_owner=None,
                        lease_expires_at=None,
                    )
                )
                db.flush()
            # else: brand new item, nothing existed before -- just add its
            # parts, no vectors to clear and no IngestionItem yet to revert.

            for part in real_parts:
                # 同上：分 P 行是计划；真实来源见 knowledge_service 的分 P 归因。
                db.add(ContentPart(content_item_id=item.id, remote_part_id=str(part["remote_part_id"]),
                    part_index=int(part["part_index"]), part_title=str(part["part_title"]),
                    duration=int(part["duration"]), transcript_version="1",
                    time_range=f"0-{int(part['duration'])}"))
            if payload.get("freshly_enriched"):
                item.last_enriched_at = _utcnow()

        # 3. 同步收藏夹成员关联 (CollectionItemRelation)
        active_collection_ids = [
            c.id for c in collections_by_platform.values() if c.is_active
        ]
        existing_relations = []
        if active_collection_ids:
            existing_relations = (
                db.execute(
                    select(CollectionItemRelation).where(
                        CollectionItemRelation.collection_id.in_(active_collection_ids)
                    )
                )
                .scalars()
                .all()
            )

        rel_map = {(r.collection_id, r.content_item_id): r for r in existing_relations}
        desired_rel_keys = set()

        for (col_id, remote_id) in desired_pairs.keys():
            item = existing_item_map.get(remote_id)
            if item is None:
                continue
            pair_key = (col_id, item.id)
            desired_rel_keys.add(pair_key)
            rel = rel_map.get(pair_key)
            if rel is None:
                db.add(
                    CollectionItemRelation(
                        collection_id=col_id,
                        content_item_id=item.id,
                        is_active=True,
                    )
                )
            else:
                rel.is_active = True

        # 安全防空与完整性门禁：仅在快照完整且包含有效关联时，才允许删除不再存在的成员关系
        if is_complete:
            for pair_key, rel in rel_map.items():
                if pair_key not in desired_rel_keys:
                    rel.is_active = False

        # A content item remains active while it is in at least one active
        # collection; removing the final membership must hide it from RAG.
        db.flush()
        item_ids = [item.id for item in existing_item_map.values()]
        active_link_counts: dict[int, int] = {}
        if item_ids:
            active_link_counts = dict(
                db.execute(
                    select(
                        CollectionItemRelation.content_item_id,
                        func.count(),
                    )
                    .where(
                        CollectionItemRelation.content_item_id.in_(item_ids),
                        CollectionItemRelation.is_active.is_(True),
                    )
                    .group_by(CollectionItemRelation.content_item_id)
                ).all()
            )
        for remote_id, item in existing_item_map.items():
            if is_complete or remote_id in desired_video_ids:
                item.is_active = active_link_counts.get(item.id, 0) > 0

        # 4. 同步 IngestionItem 表
        existing_ingestions = (
            db.execute(
                select(IngestionItem).where(
                    IngestionItem.content_item_id.in_([it.id for it in existing_item_map.values()])
                )
            )
            .scalars()
            .all()
        )
        ingestion_map = {ing.content_item_id: ing for ing in existing_ingestions}

        for remote_id in desired_video_ids:
            item = existing_item_map.get(remote_id)
            if item and item.id not in ingestion_map:
                ingestion = IngestionItem(
                    content_item_id=item.id,
                    pipeline_version="v0.7.0",
                    status="pending",
                    transcript_text=desired_video_payload[remote_id].get("text_content", ""),
                )
                db.add(ingestion)
                continue

            ingestion = ingestion_map.get(item.id) if item else None
            text_content = desired_video_payload[remote_id].get("text_content", "")
            if ingestion is None or not text_content or text_content == ingestion.transcript_text:
                continue

            # Provider-native article text is a durable checkpoint. When it
            # changes after indexing, remove stale vectors before exposing the
            # new text to the worker; an embedding must never describe an older
            # version of the same answer/article.
            if ingestion.status == "done" or ingestion.has_substantive_content:
                get_chroma_service().delete_by_video(
                    remote_id,
                    platform=platform,
                    content_item_id=item.id,
                )
            ingestion.status = "pending"
            ingestion.attempt_count = 0
            ingestion.transcript_text = text_content
            ingestion.summary = ""
            ingestion.transcript_checkpoint = ""
            ingestion.index_manifest = ""
            ingestion.error_code = None
            ingestion.error_message = ""
            ingestion.has_substantive_content = False
            ingestion.processed_at = None
            ingestion.next_retry_at = None
            ingestion.lease_owner = None
            ingestion.lease_expires_at = None

        db.flush()
        active_durations = {
            remote_id: item.duration or 0 for remote_id, item in existing_item_map.items() if item.is_active
        }
        added_ids = active_durations.keys() - previous_active_durations.keys()
        removed_ids = previous_active_durations.keys() - active_durations.keys()
        added_notes = sum(is_note(platform, active_durations[remote_id]) for remote_id in added_ids)
        removed_notes = sum(is_note(platform, previous_active_durations[remote_id]) for remote_id in removed_ids)
        return len(added_ids) - added_notes, len(removed_ids) - removed_notes, added_notes, removed_notes

    def list_collections(self, db: Session, platform: Optional[str] = None) -> list[dict]:
        """
        获取收藏夹列表
        """
        col_query = select(FavoriteCollection).where(FavoriteCollection.is_active.is_(True))
        if platform and platform != "all":
            col_query = col_query.where(FavoriteCollection.platform == platform)

        rows = (
            db.execute(
                col_query.order_by(
                    desc(FavoriteCollection.video_count),
                    desc(FavoriteCollection.updated_at),
                )
            )
            .scalars()
            .all()
        )

        col_ids = [r.id for r in rows]
        counts_by_collection: dict[int, int] = {}
        if col_ids:
            counts_by_collection = dict(
                db.execute(
                    select(
                        CollectionItemRelation.collection_id,
                        func.count(func.distinct(CollectionItemRelation.content_item_id)),
                    )
                    .where(
                        CollectionItemRelation.collection_id.in_(col_ids),
                        CollectionItemRelation.is_active.is_(True),
                    )
                    .group_by(CollectionItemRelation.collection_id)
                ).all()
            )

        total_query = select(func.count(ContentItem.id)).where(ContentItem.is_active.is_(True))
        if platform and platform != "all":
            total_query = total_query.where(ContentItem.platform == platform)
        total = db.scalar(total_query) or 0

        result = [
            {
                "id": 0,
                "collection_id": ALL_COLLECTION_ID,
                "title": ALL_COLLECTION_TITLE,
                "video_count": int(total),
                "is_active": True,
                "platform": platform or "all",
            }
        ]
        for row in rows:
            actual_count = counts_by_collection.get(row.id, 0)
            result.append(
                {
                    "id": row.id,
                    "collection_id": row.remote_collection_id,
                    "title": row.title,
                    "cover_url": row.cover_url,
                    "video_count": actual_count,
                    "is_active": row.is_active,
                    "platform": row.platform,
                    "snapshot_revision": row.snapshot_revision,
                }
            )
        return result

    def list_videos(
        self,
        db: Session,
        collection_id: str = ALL_COLLECTION_ID,
        page: int = 1,
        size: int = 30,
        platform: Optional[str] = None,
        cursor: Optional[str] = None,
        status: Optional[str] = None,
        include_status_counts: bool = False,
    ) -> tuple[list[dict], int, str | None, bool] | tuple[list[dict], int, str | None, bool, dict[str, int]]:
        """
        分页获取视频列表（基于数据库直接分页，杜绝内存泄漏）
        """
        offset = (page - 1) * size
        cursor_key = self._decode_list_cursor(cursor)

        def page_rows(stmt):
            if cursor_key is not None:
                stmt = stmt.where(ContentItem.id < cursor_key)
            else:
                stmt = stmt.offset(offset)
            rows = db.execute(
                stmt.order_by(desc(ContentItem.id)).limit(size + 1)
            ).all()
            has_more = len(rows) > size
            rows = rows[:size]
            next_cursor = None
            if has_more and rows:
                next_cursor = self._encode_list_cursor(rows[-1][0].id)
            return rows, next_cursor, has_more

        allowed_statuses = {"pending", "done", "failed", "downloading", "transcribing"}
        if status and status != "all" and status not in allowed_statuses:
            raise ValueError("不支持的入库状态")

        if collection_id == ALL_COLLECTION_ID:
            base_stmt = (
                select(ContentItem, IngestionItem.status, IngestionItem.error_message)
                .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
                .where(ContentItem.is_active.is_(True))
            )
            count_stmt = select(func.count(ContentItem.id)).where(ContentItem.is_active.is_(True))

            if platform and platform != "all":
                base_stmt = base_stmt.where(ContentItem.platform == platform)
                count_stmt = count_stmt.where(ContentItem.platform == platform)

            if status and status != "all":
                base_stmt = base_stmt.where(IngestionItem.status == status)
                count_stmt = count_stmt.outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
                count_stmt = count_stmt.where(IngestionItem.status == status)

            total = db.scalar(count_stmt) or 0
            rows, next_cursor, has_more = page_rows(base_stmt)

            status_count_stmt = (
                select(IngestionItem.status, func.count(ContentItem.id))
                .select_from(ContentItem)
                .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
                .where(ContentItem.is_active.is_(True))
            )
            if platform and platform != "all":
                status_count_stmt = status_count_stmt.where(ContentItem.platform == platform)
            status_rows = db.execute(status_count_stmt.group_by(IngestionItem.status)).all()

            result = (
                [
                    self._to_video_dict(row, status or "pending", ALL_COLLECTION_ID, err_msg or "")
                    for row, status, err_msg in rows
                ],
                int(total),
                next_cursor,
                has_more,
            )
            if include_status_counts:
                return (*result, {str(row[0] or "pending"): int(row[1]) for row in status_rows})
            return result

        # 指定收藏夹
        collection = resolve_collection(db, collection_id, platform)
        if collection is None:
            empty_result = ([], 0, None, False)
            return (*empty_result, {}) if include_status_counts else empty_result

        base_stmt = (
            select(ContentItem, IngestionItem.status, IngestionItem.error_message)
            .join(CollectionItemRelation, CollectionItemRelation.content_item_id == ContentItem.id)
            .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
            .where(
                CollectionItemRelation.collection_id == collection.id,
                CollectionItemRelation.is_active.is_(True),
                ContentItem.is_active.is_(True),
            )
        )
        count_stmt = (
            select(func.count(ContentItem.id))
            .join(CollectionItemRelation, CollectionItemRelation.content_item_id == ContentItem.id)
            .where(
                CollectionItemRelation.collection_id == collection.id,
                CollectionItemRelation.is_active.is_(True),
                ContentItem.is_active.is_(True),
            )
        )
        total = db.scalar(count_stmt) or 0
        if status and status != "all":
            base_stmt = base_stmt.where(IngestionItem.status == status)
            count_stmt = count_stmt.outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
            count_stmt = count_stmt.where(IngestionItem.status == status)
            total = db.scalar(count_stmt) or 0
        rows, next_cursor, has_more = page_rows(base_stmt)

        status_count_stmt = (
            select(IngestionItem.status, func.count(ContentItem.id))
            .select_from(ContentItem)
            .join(CollectionItemRelation, CollectionItemRelation.content_item_id == ContentItem.id)
            .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
            .where(
                CollectionItemRelation.collection_id == collection.id,
                CollectionItemRelation.is_active.is_(True),
                ContentItem.is_active.is_(True),
            )
        )
        if platform and platform != "all":
            status_count_stmt = status_count_stmt.where(ContentItem.platform == platform)
        status_rows = db.execute(status_count_stmt.group_by(IngestionItem.status)).all()

        result = (
            [
                self._to_video_dict(row, status or "pending", collection_id, err_msg or "")
                for row, status, err_msg in rows
            ],
            int(total),
            next_cursor,
            has_more,
        )
        if include_status_counts:
            return (*result, {str(row[0] or "pending"): int(row[1]) for row in status_rows})
        return result

    def count_videos_by_kind(
        self,
        db: Session,
        collection_id: str = ALL_COLLECTION_ID,
        platform: Optional[str] = None,
        status: Optional[str] = None,
    ) -> tuple[int, int]:
        """
        统计某收藏夹范围内的 视频 / 图文 数量（整栏口径，不受分页影响）。

        判据只有一处：``app/services/content_kind.py``（duration > 0 为视频，
        duration <= 0 / NULL 为图文，与平台无关——零时长的 B 站条目同样计入图文）。
        返回 (video_count, note_count)。
        """
        if collection_id == ALL_COLLECTION_ID:
            base = (
                select(ContentItem.id, ContentItem.duration)
                .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
                .where(ContentItem.is_active.is_(True))
            )
            if platform and platform != "all":
                base = base.where(ContentItem.platform == platform)
        else:
            collection = resolve_collection(db, collection_id, platform)
            col_pk = collection.id if collection else None
            if col_pk is None:
                return 0, 0
            base = (
                select(ContentItem.id, ContentItem.duration)
                .join(
                    CollectionItemRelation,
                    CollectionItemRelation.content_item_id == ContentItem.id,
                )
                .outerjoin(IngestionItem, IngestionItem.content_item_id == ContentItem.id)
                .where(
                    CollectionItemRelation.collection_id == col_pk,
                    CollectionItemRelation.is_active.is_(True),
                    ContentItem.is_active.is_(True),
                )
            )

        if status and status != "all":
            base = base.where(IngestionItem.status == status)

        # One conditional-aggregate query instead of two separate COUNTs
        # over the same base filter (same pattern as list_pending_items).
        subq = base.subquery()
        is_note_expr = note_predicate(subq.c.duration)
        row = db.execute(
            select(
                func.sum(case((is_note_expr, 1), else_=0)),
                func.sum(case((~is_note_expr, 1), else_=0)),
            )
        ).one()
        note_count = int(row[0] or 0)
        video_count = int(row[1] or 0)
        return video_count, note_count

    @staticmethod
    def _encode_list_cursor(item_id: int) -> str:
        payload = json.dumps(item_id).encode("utf-8")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_list_cursor(cursor: Optional[str]) -> int | None:
        if not cursor:
            return None
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            raw = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            return int(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("分页游标无效") from exc

    # 路由调用兼容别名
    list_collection_videos = list_videos

    def get_video_count(self, db: Session, platform: Optional[str] = None) -> int:
        """
        获取有效内容资产总数
        """
        stmt = select(func.count(ContentItem.id)).where(ContentItem.is_active.is_(True))
        if platform and platform != "all":
            stmt = stmt.where(ContentItem.platform == platform)
        return int(db.scalar(stmt) or 0)

    @staticmethod
    def _to_video_dict(
        item: ContentItem,
        status: str,
        collection_id: str,
        error_message: str = "",
    ) -> dict:
        """
        将 ContentItem ORM 对象转换为向后兼容字典
        """
        return {
            "id": item.id,
            "collection_id": collection_id,
            "platform_item_id": item.remote_item_id,
            "remote_item_id": item.remote_item_id,
            "platform": item.platform,
            "url": item.video_url,
            "canonical_url": item.canonical_url,
            "title": item.title,
            "author": item.author,
            "duration": item.duration,
            "part_count": item.part_count,
            "item_type": content_kind_for(item.platform, item.duration),
            "status": status,
            "error_message": error_message,
        }


# 全局单例
favorites_service = FavoritesService()
