"""视频归档服务（YT-14）：把原视频下载到本地归档区并登记 ``media_assets``。

和 ASR 音频缓存有意分开，原因有三条：

* **开关默认关闭**（``media_archive_enabled``）：RAG 只需要音频/字幕，视频文件是
  额外价值（离线观看、二次剪辑），单个 4K 文件就能吃掉几个 GB，用户显式打开才归档。
* **只存相对路径**：``media_assets.path`` 相对 ``media_archive_dir``，整个目录可以
  搬迁/导出。``platform`` 与 ``platform_item_id`` 都直接来自远端数据，写入前必须
  确认解析后的父目录就是 ``<root>/<platform>``，否则就是目录穿越。
* **先落临时目录、校验后再发布**：临时文件先算 sha256 与真实字节数，移动到归档
  路径后再复算一次；对不上就删掉目标文件并记 ``failed``——半截文件绝不能以
  ``ready`` 的身份进库，否则后续播放器/剪辑会拿到损坏素材。

并发：归档用**自己的** ``threading.Semaphore(1)`` 串行化。绝不复用
``media_service._download_lock``（那是 ASR 的锁）——共用会让"归档一个大视频"和
"转写另一条音频"互相等待，属于纯粹的自伤。
"""
from __future__ import annotations

import datetime
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import select
from yt_dlp import YoutubeDL

from app.core.config import settings
from app.models.entities import MediaAsset
from app.services import settings_store
from app.services.media_service import MediaDownloadCancelled, _resolve_ffmpeg_path

logger = logging.getLogger(__name__)

#: 归档下载的串行闸门（独立于 media_service._download_lock）。
_archive_semaphore = threading.Semaphore(1)

#: 远端数据直接参与路径拼接，所以这里的字符集必须是白名单而不是黑名单。
_ITEM_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PLATFORM_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}")
_CONTAINER_PATTERN = re.compile(r"[A-Za-z0-9]{1,8}")

VIDEO_KIND = "video"
_READY = "ready"
_FAILED = "failed"
_MISSING = "missing"
_HASH_CHUNK = 1024 * 1024


class MediaArchiveError(RuntimeError):
    """归档流程中可解释的失败（开关关闭、ID 非法、超限、校验不一致）。"""


class _ArchiveLogger:
    """yt-dlp 的日志出口：吞掉所有输出，避免把签名 URL / cookie 写进日志。"""

    def debug(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        # YoutubeDL 会把异常抛回调用方，这里只负责闭嘴。
        pass


# ---------------------------------------------------------------------------
# 路径与校验
# ---------------------------------------------------------------------------
def _archive_root() -> Path:
    """归档根目录的绝对形式。相对配置按进程 CWD 解析（与 audio_cache_dir 同约定）。"""
    return Path(settings.media_archive_dir).expanduser().resolve()


def _target_path(
    platform: str, platform_item_id: str, container: str = "mp4"
) -> tuple[Path, str]:
    """计算归档绝对路径与相对路径，并校验它没有逃出 ``<root>/<platform>``。"""
    if not _PLATFORM_PATTERN.fullmatch(platform or ""):
        raise MediaArchiveError("无效的平台标识，已拒绝归档路径")
    if not _ITEM_ID_PATTERN.fullmatch(platform_item_id or ""):
        raise MediaArchiveError("无效的作品 ID，已拒绝归档路径")
    if not _CONTAINER_PATTERN.fullmatch(container or ""):
        raise MediaArchiveError("无效的容器格式，已拒绝归档路径")

    root = _archive_root()
    platform_dir = (root / platform).resolve()
    target = (root / platform / f"{platform_item_id}.{container}").resolve()
    # resolve() 会把 symlink 也展开：所以平台子目录本身若是指向外部的软链，
    # 第二项检查同样会失败（否则 symlink 就是一个静默的穿越通道）。
    if target.parent != platform_dir or platform_dir.parent != root:
        raise MediaArchiveError("归档路径越界，已拒绝写入")
    return target, f"{platform}/{platform_item_id}.{container}"


def asset_relative_path(
    platform: str, platform_item_id: str, container: str = "mp4"
) -> str:
    """生成相对归档根目录的路径（``<platform>/<item>.<container>``）。

    与 :func:`archive_video` 使用同一套校验：非法 ID / 越界路径一律抛
    :class:`MediaArchiveError`，不会"只生成一个字符串"。
    """
    _, relative = _target_path(platform, platform_item_id, container)
    return relative


def _absolute_from_relative(relative: str) -> Path | None:
    """把数据库里的相对路径还原成绝对路径；越界或非法时返回 ``None``。"""
    if not relative:
        return None
    root = _archive_root()
    try:
        candidate = (root / relative).resolve()
    except OSError:
        return None
    if candidate == root or root not in candidate.parents:
        return None
    return candidate


def _new_work_dir() -> Path:
    """下载临时目录：放在归档根目录内（同卷 → 发布时可用原子替换）。"""
    work_root = _archive_root() / ".tmp"
    work_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="archive_", dir=work_root))


# ---------------------------------------------------------------------------
# 下载与校验
# ---------------------------------------------------------------------------
def _check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise MediaDownloadCancelled("视频归档已取消")


@contextmanager
def _archive_slot(cancel_check: Callable[[], bool] | None):
    """独占归档闸门；等锁期间也响应取消。"""
    while not _archive_semaphore.acquire(timeout=0.2):
        _check_cancel(cancel_check)
    try:
        # 抢到锁后再检查一次：排队期间可能已经被取消。
        _check_cancel(cancel_check)
        yield
    finally:
        _archive_semaphore.release()


def _cleanup_work_dir(work_dir: Path | None) -> None:
    """删掉本次下载的临时目录；父级 ``.tmp`` 空了也一并收走。"""
    if work_dir is None:
        return
    shutil.rmtree(work_dir, ignore_errors=True)
    try:
        work_dir.parent.rmdir()
    except OSError:
        pass


def _digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _publish(source: Path, target: Path) -> None:
    """把校验过的下载结果移动到最终归档路径（同卷原子替换）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, target)


def _info_height(info: object) -> int | None:
    """从 yt-dlp 的 info 里取实际高度；合并输出时高度在 requested_downloads 里。"""
    if not isinstance(info, dict):
        return None
    candidates: list[Any] = [info.get("height")]
    downloads = info.get("requested_downloads")
    if isinstance(downloads, list) and downloads and isinstance(downloads[0], dict):
        candidates.append(downloads[0].get("height"))
    for candidate in candidates:
        try:
            value = int(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _locate_output(work_dir: Path, info: object) -> Path:
    """找到 yt-dlp 真正落盘的那个文件（合并后的 mp4 或兜底的单个流）。"""
    reported = info.get("filepath") if isinstance(info, dict) else None
    if reported:
        candidate = Path(str(reported))
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    for pattern in ("*.mp4", "*.mkv", "*.webm", "*.mov", "*.flv"):
        matches = [
            path
            for path in sorted(work_dir.glob(pattern))
            if path.is_file() and path.stat().st_size > 0
        ]
        if matches:
            return matches[0]
    raise MediaArchiveError("下载结果为空，未找到归档文件")


def _download_video(
    url: str, work_dir: Path, cancel_check: Callable[[], bool] | None
) -> tuple[Path, int | None]:
    """用 yt-dlp 拉取原始视频，返回 (落盘文件, 实际高度)。"""
    # 单文件上限仍只读静态配置（不在运行时设置的可改范围）；画质上限则跟随设置。
    max_bytes = int(settings.media_archive_max_bytes)
    height_cap = int(settings_store.get_archive_preferences().max_height)

    def progress_hook(status: object) -> None:
        # 与 media_service._extract_media 同法：在钩子里直接抛，不依赖下载器自己的
        # max_filesize 判断（它对部分容器/分片拿不到 Content-Length 就形同虚设）。
        _check_cancel(cancel_check)
        if not isinstance(status, dict):
            return
        downloaded = int(status.get("downloaded_bytes") or 0)
        expected = int(
            status.get("total_bytes") or status.get("total_bytes_estimate") or 0
        )
        if downloaded > max_bytes or expected > max_bytes:
            raise MediaArchiveError("视频超过单文件归档上限，已停止下载")

    options: dict[str, Any] = {
        "format": (
            f"bestvideo[height<={height_cap}]+bestaudio/best[height<={height_cap}]/best"
        ),
        "merge_output_format": "mp4",
        "outtmpl": str(work_dir / "archive.%(ext)s"),
        "noplaylist": True,
        "cachedir": False,
        "ffmpeg_location": _resolve_ffmpeg_path(),
        "max_filesize": max_bytes,
        "progress_hooks": [progress_hook],
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "retries": 2,
        "socket_timeout": 20,
    }
    with YoutubeDL({**options, "logger": _ArchiveLogger()}) as ydl:
        info = ydl.extract_info(url, download=True)

    _check_cancel(cancel_check)
    return _locate_output(work_dir, info), _info_height(info)


# ---------------------------------------------------------------------------
# 数据库登记
# ---------------------------------------------------------------------------
def _open_session():
    """延迟导入会话工厂。

    模块级 ``from app.db.session import session_factory`` 会把工厂冻结在导入时刻，
    测试里 monkeypatch ``app.db.session.session_factory`` 就失效了——项目里
    favorites_service / knowledge_service 也是函数内导入，这里保持一致。
    """
    from app.db.session import session_factory

    return session_factory()


def _upsert_asset(
    content_item_id: int,
    kind: str,
    *,
    relative_path: str,
    size: int,
    digest: str,
    container: str,
    height: int | None,
    status: str,
    now: datetime.datetime,
) -> None:
    """INSERT OR REPLACE 语义登记一行：同一 (item, kind) 再次归档只更新，不撞唯一约束。"""
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    values = {
        "content_item_id": int(content_item_id),
        "kind": kind,
        "path": relative_path,
        "bytes": int(size),
        "sha256": digest,
        "container": container,
        "height": height,
        "status": status,
        "last_access_at": now,
    }
    statement = sqlite_insert(MediaAsset).values(**values)
    # 更新列里故意不含 created_at：覆盖同一作品时应保留首次归档时间。
    statement = statement.on_conflict_do_update(
        index_elements=[MediaAsset.content_item_id, MediaAsset.kind],
        set_={
            MediaAsset.path: values["path"],
            MediaAsset.bytes: values["bytes"],
            MediaAsset.sha256: values["sha256"],
            MediaAsset.container: values["container"],
            MediaAsset.height: values["height"],
            MediaAsset.status: values["status"],
            MediaAsset.last_access_at: values["last_access_at"],
        },
    )
    with _open_session() as db:
        db.execute(statement)
        db.commit()


def _record_failed(
    content_item_id: int, kind: str, relative_path: str, now: datetime.datetime
) -> None:
    # 失败行不带体积/哈希：留下 0 比留下"看起来正常"的旧值更诚实。
    #
    # 注意：规则要求"失败即写 failed"，所以同一作品此前归档成功时，这一行会被
    # 降级为 failed，而 <platform>/<item>.mp4 上的旧文件仍留在盘上（不再计入
    # archive_stats / evict_lru 的配额）。这是 YT-14 明确要求的行为，此处不擅自
    # 改成"保留 ready"——若要改成保留旧资产，应由路由层的调用约定来裁决。
    _upsert_asset(
        content_item_id,
        kind,
        relative_path=relative_path,
        size=0,
        digest="",
        container="mp4",
        height=None,
        status=_FAILED,
        now=now,
    )


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------
def archive_video(
    content_item_id: int,
    url: str,
    *,
    platform: str,
    platform_item_id: str,
    cancel_check: Callable[[], bool] | None = None,
) -> dict:
    """下载并归档原视频。

    :returns: ``{"status": "ready"|"missing"|"failed", "path": 相对路径,
        "bytes": int, "height": int|None, "error": str}``
    :raises MediaArchiveError: 归档被关闭，或平台/作品 ID 非法（写文件之前）
    :raises MediaDownloadCancelled: ``cancel_check()`` 为真
    """
    if not settings_store.get_archive_preferences().enabled:
        raise MediaArchiveError("媒体归档未启用，请在设置中开启")

    target, relative_path = _target_path(platform, platform_item_id)
    max_bytes = int(settings.media_archive_max_bytes)
    kind = VIDEO_KIND
    now = datetime.datetime.now()

    work_dir: Path | None = None
    try:
        with _archive_slot(cancel_check):
            _check_cancel(cancel_check)
            work_dir = _new_work_dir()
            source, height = _download_video(url, work_dir, cancel_check)
            _check_cancel(cancel_check)

            size = source.stat().st_size
            if size <= 0:
                raise MediaArchiveError("下载结果为空文件")
            if size > max_bytes:
                raise MediaArchiveError("视频超过单文件归档上限，已放弃归档")
            digest = _digest_file(source)

            _publish(source, target)
            # 发布后再复算一次：移动/写入被中断、磁盘满、替身写坏都会在这里暴露。
            published = target.stat().st_size if target.is_file() else -1
            if published != size or _digest_file(target) != digest:
                target.unlink(missing_ok=True)
                raise MediaArchiveError("归档校验失败，文件与下载结果不一致")

        try:
            _upsert_asset(
                content_item_id,
                kind,
                relative_path=relative_path,
                size=size,
                digest=digest,
                container="mp4",
                height=height,
                status=_READY,
                now=now,
            )
        except Exception as exc:
            # 记录写不进去时不能留下无主的归档文件。
            target.unlink(missing_ok=True)
            raise MediaArchiveError(f"归档记录写入失败：{exc}") from exc
        return {
            "status": _READY,
            "path": relative_path,
            "bytes": size,
            "height": height,
            "error": "",
        }
    except MediaDownloadCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - 失败要落成记录，不能抛给调用方后无痕
        _cleanup_work_dir(work_dir)
        message = str(exc) or exc.__class__.__name__
        logger.warning("作品 %s 归档失败：%s", platform_item_id, message)
        try:
            _record_failed(content_item_id, kind, relative_path, now)
        except Exception as record_exc:  # noqa: BLE001 - 记录失败不能吞掉原始错误
            logger.warning("作品 %s 归档失败状态未入库：%s", platform_item_id, record_exc)
        return {
            "status": _FAILED,
            "path": relative_path,
            "bytes": 0,
            "height": None,
            "error": message,
        }
    finally:
        _cleanup_work_dir(work_dir)


def _quota_bytes() -> int:
    return int(float(settings_store.get_archive_preferences().quota_gb) * 1024**3)


def archive_stats() -> dict:
    """归档用量统计。

    只统计 ``status="ready"`` 的行——``missing``/``failed`` 不占磁盘，把它们算进
    配额会让清理逻辑永远看不到真实占用。
    """
    by_kind: dict[str, dict[str, int]] = {}
    total_bytes = 0
    asset_count = 0
    with _open_session() as db:
        rows = db.execute(
            select(MediaAsset.kind, MediaAsset.bytes).where(MediaAsset.status == _READY)
        ).all()
    for kind, size in rows:
        bucket = by_kind.setdefault(str(kind), {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += int(size or 0)
        total_bytes += int(size or 0)
        asset_count += 1
    quota_bytes = _quota_bytes()
    return {
        "asset_count": asset_count,
        "total_bytes": total_bytes,
        "by_kind": by_kind,
        "quota_bytes": quota_bytes,
        "over_quota": total_bytes > quota_bytes,
    }


def archived_video_path(content_item_id: int) -> Path | None:
    with _open_session() as db:
        relative = db.scalar(select(MediaAsset.path).where(
            MediaAsset.content_item_id == content_item_id,
            MediaAsset.kind == VIDEO_KIND,
            MediaAsset.status == _READY,
        ))
    path = _absolute_from_relative(relative) if relative else None
    return path if path is not None and path.is_file() else None


def touch_asset(content_item_id: int, kind: str = VIDEO_KIND) -> bool:
    """把一条归档标记为"最近访问"，供 LRU 清理使用。

    归档动作本身只写一次 ``last_access_at``，若没有这个入口，``evict_lru`` 实际
    等价于"按归档时间清理"，用户反复观看的老片会被优先删掉。
    """
    now = datetime.datetime.now()
    with _open_session() as db:
        row = db.scalar(
            select(MediaAsset).where(
                MediaAsset.content_item_id == content_item_id,
                MediaAsset.kind == kind,
                MediaAsset.status == _READY,
            )
        )
        if row is None:
            return False
        row.last_access_at = now
        db.commit()
    return True


def evict_lru(target_bytes: int | None = None) -> dict:
    """按 ``last_access_at`` 最旧优先删除归档，直到占用不超过目标值。

    :param target_bytes: 目标占用字节数；省略时用生效的归档配额（本地覆盖 ?? ``media_archive_quota_gb``）。
    :returns: ``{"deleted": 行数, "freed_bytes": 实际释放的磁盘字节数}``
    """
    limit = _quota_bytes() if target_bytes is None else max(0, int(target_bytes))
    deleted = 0
    freed_bytes = 0
    with _open_session() as db:
        rows = (
            db.execute(select(MediaAsset).where(MediaAsset.status == _READY))
            .scalars()
            .all()
        )
        total = sum(max(0, int(row.bytes or 0)) for row in rows)
        ordered = sorted(
            rows,
            key=lambda row: (
                row.last_access_at or datetime.datetime.min,
                row.id,
            ),
        )
        evicted: list[MediaAsset] = []
        for row in ordered:
            if total <= limit:
                break
            path = _absolute_from_relative(row.path)
            if path is not None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                try:
                    path.unlink()
                    freed_bytes += size
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("归档文件删除失败：%s", exc)
                    continue
            total -= max(0, int(row.bytes or 0))
            row.status = _MISSING
            evicted.append(row)
            deleted += 1
        if evicted:
            db.commit()
    return {"deleted": deleted, "freed_bytes": freed_bytes}


def delete_asset(content_item_id: int, kind: str = VIDEO_KIND) -> bool:
    """删除一条归档（文件 + 行）。文件已经不在时同样删行。

    :returns: 是否删到了行。
    """
    with _open_session() as db:
        row = db.execute(
            select(MediaAsset).where(
                MediaAsset.content_item_id == int(content_item_id),
                MediaAsset.kind == kind,
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        path = _absolute_from_relative(row.path)
        if path is not None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("归档文件删除失败：%s", exc)
                return False
        db.delete(row)
        db.commit()
        return True


__all__ = [
    "MediaArchiveError",
    "archive_stats",
    "archive_video",
    "asset_relative_path",
    "delete_asset",
    "evict_lru",
]
