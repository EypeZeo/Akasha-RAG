"""YT-14 视频归档服务回归测试（全离线：yt-dlp 与 ffmpeg 都是替身）。

锁定的行为：

* 开关关闭 → 直接拒绝，不建目录、不落文件；
* 作品 ID 白名单（``../x``、含斜杠、空串）→ 拒绝且**一个文件都不产生**；
* 成功归档 → 文件落盘 + ``media_assets`` 行 ``ready``，``bytes``/``sha256`` 与真实
  文件一致（测试自己用 ``hashlib`` 复算，不复用被测代码的摘要）；
* 超过单文件上限 → 失败，且临时目录被清空、归档目录没有半截视频；
* 同一作品重复归档 → 只有一行（唯一约束不炸），哈希被更新；
* LRU 清理 → 最旧的先删，行转 ``missing``，统计随之下降；
* 删除归档 → 文件与行都消失；文件本就不存在时行同样能删；
* 发布阶段写出坏文件（替身）→ 校验失败记 ``failed``，坏文件被删掉，绝不 ``ready``。
"""
from __future__ import annotations

import datetime
import hashlib
from pathlib import Path
from typing import ClassVar

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as session_module
from app.db.base import Base
from app.models.entities import ContentItem, MediaAsset
from app.services import media_archive_service as archive_module
from app.services.media_archive_service import (
    MediaArchiveError,
    archive_stats,
    archive_video,
    asset_relative_path,
    delete_asset,
    evict_lru,
)
from app.services.media_service import MediaDownloadCancelled

ITEM_ID = "dQw4w9WgXcQ"
PATTERN = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------
class FakeYDL:
    """yt-dlp 替身：只在临时目录里写一个文件，绝不触网、绝不启动 ffmpeg。

    ``report_hooks`` 用来区分两种上半截失败：真实的 yt-dlp 会在 progress hook 里
    报出体积（下载中就停），而"不报体积的坏下载器"只能靠落盘后再量一次。
    """

    payload = b"fake-video-payload"
    height = 1080
    report_hooks = True
    seen_options: ClassVar[list[dict]] = []

    def __init__(self, options):
        self.options = options
        FakeYDL.seen_options.append(options)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, download=True):
        hooks = self.options.get("progress_hooks") or []
        size = len(FakeYDL.payload)
        if FakeYDL.report_hooks:
            for hook in hooks:
                hook({"status": "downloading", "downloaded_bytes": size, "total_bytes": size})
        target = Path(str(self.options["outtmpl"]).replace("%(ext)s", "mp4"))
        target.write_bytes(FakeYDL.payload)
        if FakeYDL.report_hooks:
            for hook in hooks:
                hook({"status": "finished", "downloaded_bytes": size, "filename": str(target)})
        return {
            "filepath": str(target),
            "height": FakeYDL.height,
            "requested_downloads": [{"height": FakeYDL.height}],
        }


@pytest.fixture(autouse=True)
def reset_fake_ydl():
    FakeYDL.payload = b"fake-video-payload"
    FakeYDL.height = 1080
    FakeYDL.report_hooks = True
    FakeYDL.seen_options = []
    yield
    FakeYDL.payload = b"fake-video-payload"
    FakeYDL.report_hooks = True


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'archive.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    yield factory
    engine.dispose()


@pytest.fixture
def archive_root(tmp_path, monkeypatch, db_factory, reset_fake_ydl):
    root = tmp_path / "media_archive"
    root.mkdir()
    monkeypatch.setattr(settings, "media_archive_enabled", True)
    monkeypatch.setattr(settings, "media_archive_dir", str(root))
    monkeypatch.setattr(settings, "media_archive_max_height", 720)
    monkeypatch.setattr(settings, "media_archive_max_bytes", 4096)
    monkeypatch.setattr(settings, "media_archive_quota_gb", 1.0)
    monkeypatch.setattr(archive_module, "_resolve_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(archive_module, "YoutubeDL", FakeYDL)
    return root


@pytest.fixture
def work_dirs(monkeypatch):
    """记录每次创建的下载临时目录，用来断言"失败后临时文件被清空"。"""
    created: list[Path] = []
    original = archive_module._new_work_dir

    def factory():
        path = original()
        created.append(path)
        return path

    monkeypatch.setattr(archive_module, "_new_work_dir", factory)
    return created


def make_item(factory, remote_id: str = "item-1", platform: str = "youtube") -> int:
    with factory() as db:
        item = ContentItem(
            platform=platform,
            remote_item_id=remote_id,
            canonical_url=f"https://example.invalid/{remote_id}",
            title=remote_id,
        )
        db.add(item)
        db.commit()
        return int(item.id)


def asset_rows(factory) -> list[MediaAsset]:
    with factory() as db:
        return list(db.execute(select(MediaAsset).order_by(MediaAsset.id)).scalars())


def archive_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file() and path.suffix == ".mp4"]


# ---------------------------------------------------------------------------
# 1. 开关
# ---------------------------------------------------------------------------
def test_archive_rejected_when_disabled(archive_root, db_factory, monkeypatch):
    monkeypatch.setattr(settings, "media_archive_enabled", False)
    item_id = make_item(db_factory)

    with pytest.raises(MediaArchiveError, match="未启用"):
        archive_video(item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID)

    assert archive_files(archive_root) == []
    assert asset_rows(db_factory) == []


# ---------------------------------------------------------------------------
# 2. 非法作品 ID / 平台 → 写入前就被拒
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_id",
    ["../x", "a/b", "", "a b", "x" * 65, "..", "a\\b", "item.mp4"],
)
def test_archive_rejects_unsafe_item_ids(archive_root, db_factory, bad_id):
    item_id = make_item(db_factory)

    with pytest.raises(MediaArchiveError):
        archive_video(item_id, PATTERN, platform="youtube", platform_item_id=bad_id)

    assert archive_files(archive_root) == []
    assert asset_rows(db_factory) == []
    # 穿越目标绝不能出现
    assert not (archive_root.parent / "x").exists()


def test_relative_path_rejects_traversal(archive_root):
    assert asset_relative_path("youtube", ITEM_ID) == f"youtube/{ITEM_ID}.mp4"
    assert asset_relative_path("youtube", ITEM_ID, "webm") == f"youtube/{ITEM_ID}.webm"
    for bad_id in ("../x", "a/b", ""):
        with pytest.raises(MediaArchiveError):
            asset_relative_path("youtube", bad_id)
    with pytest.raises(MediaArchiveError):
        asset_relative_path("../youtube", ITEM_ID)


# ---------------------------------------------------------------------------
# 3. 成功归档
# ---------------------------------------------------------------------------
def test_archive_ready_row_matches_real_file(archive_root, db_factory):
    item_id = make_item(db_factory)
    FakeYDL.payload = b"real-video-bytes-0123456789"

    result = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )

    expected = hashlib.sha256(FakeYDL.payload).hexdigest()
    target = archive_root / "youtube" / f"{ITEM_ID}.mp4"
    assert result == {
        "status": "ready",
        "path": f"youtube/{ITEM_ID}.mp4",
        "bytes": len(FakeYDL.payload),
        "height": 1080,
        "error": "",
    }
    assert target.is_file()
    assert target.read_bytes() == FakeYDL.payload
    assert hashlib.sha256(target.read_bytes()).hexdigest() == expected

    rows = asset_rows(db_factory)
    assert len(rows) == 1
    row = rows[0]
    assert (row.content_item_id, row.kind, row.status) == (item_id, "video", "ready")
    assert row.path == f"youtube/{ITEM_ID}.mp4"
    assert row.bytes == len(FakeYDL.payload)
    assert row.sha256 == expected
    assert row.container == "mp4"
    assert row.height == 1080
    assert row.last_access_at is not None

    # 提交给 yt-dlp 的选项必须真的带上了画质上限、mp4 合并与体积预算。
    options = FakeYDL.seen_options[-1]
    assert options["merge_output_format"] == "mp4"
    assert "height<=720" in options["format"]
    assert options["max_filesize"] == 4096
    assert options["noplaylist"] is True
    assert options["cachedir"] is False
    assert options["ffmpeg_location"] == "ffmpeg"
    assert options["outtmpl"].endswith("archive.%(ext)s")
    assert options["progress_hooks"]


# ---------------------------------------------------------------------------
# 4. 超限：钩子里拦下 / 落盘后拦下，两条路径都不许留残骸
# ---------------------------------------------------------------------------
def test_oversize_reported_by_hook_leaves_no_file(archive_root, db_factory, work_dirs):
    item_id = make_item(db_factory)
    FakeYDL.payload = b"x" * 8192  # > media_archive_max_bytes(4096)

    result = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )

    assert result["status"] == "failed"
    assert "上限" in result["error"]
    assert result["bytes"] == 0
    assert archive_files(archive_root) == []
    assert work_dirs and all(not path.exists() for path in work_dirs)
    rows = asset_rows(db_factory)
    assert [(row.status, row.bytes, row.sha256) for row in rows] == [("failed", 0, "")]


def test_oversize_silent_downloader_leaves_no_partial_file(
    archive_root, db_factory, work_dirs
):
    """下载器不上报体积时，落盘后仍必须被体积检查拦下并清空临时目录。"""
    item_id = make_item(db_factory)
    FakeYDL.payload = b"y" * 8192
    FakeYDL.report_hooks = False

    result = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )

    assert result["status"] == "failed"
    assert "上限" in result["error"]
    assert archive_files(archive_root) == []
    assert work_dirs and all(not path.exists() for path in work_dirs)
    assert [row.status for row in asset_rows(db_factory)] == ["failed"]


# ---------------------------------------------------------------------------
# 5. 重复归档：一行 + 新哈希
# ---------------------------------------------------------------------------
def test_repeat_archive_updates_single_row(archive_root, db_factory):
    item_id = make_item(db_factory)
    FakeYDL.payload = b"first-version"
    first = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )
    FakeYDL.payload = b"second-version-longer"
    second = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )

    assert first["status"] == second["status"] == "ready"
    rows = asset_rows(db_factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.bytes == len(b"second-version-longer")
    assert row.sha256 == hashlib.sha256(b"second-version-longer").hexdigest()
    assert row.status == "ready"
    assert (archive_root / "youtube" / f"{ITEM_ID}.mp4").read_bytes() == b"second-version-longer"
    with db_factory() as db:
        count = db.execute(select(func.count()).select_from(MediaAsset)).scalar_one()
    assert count == 1


# ---------------------------------------------------------------------------
# 6. LRU 清理
# ---------------------------------------------------------------------------
def test_evict_lru_deletes_oldest_rows_until_under_quota(archive_root, db_factory):
    now = datetime.datetime.now()
    payload = b"z" * 400
    rows: list[tuple[str, datetime.datetime]] = [
        ("old", now - datetime.timedelta(days=3)),
        ("middle", now - datetime.timedelta(days=2)),
        ("new", now - datetime.timedelta(hours=1)),
    ]
    item_ids = []
    for name, accessed in rows:
        item_id = make_item(db_factory, remote_id=name)
        item_ids.append(item_id)
        path = archive_root / "youtube" / f"{name}.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        with db_factory() as db:
            db.add(
                MediaAsset(
                    content_item_id=item_id,
                    kind="video",
                    path=f"youtube/{name}.mp4",
                    bytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    container="mp4",
                    height=720,
                    status="ready",
                    last_access_at=accessed,
                )
            )
            db.commit()

    result = evict_lru(target_bytes=500)  # 三条共 1200B，只留得下一条

    assert result == {"deleted": 2, "freed_bytes": 800}
    assert not (archive_root / "youtube" / "old.mp4").exists()
    assert not (archive_root / "youtube" / "middle.mp4").exists()
    assert (archive_root / "youtube" / "new.mp4").exists()

    statuses = {row.content_item_id: row.status for row in asset_rows(db_factory)}
    assert statuses == {item_ids[0]: "missing", item_ids[1]: "missing", item_ids[2]: "ready"}

    stats = archive_stats()
    assert stats["asset_count"] == 1
    assert stats["total_bytes"] == len(payload)
    assert stats["by_kind"] == {"video": {"count": 1, "bytes": len(payload)}}
    assert stats["quota_bytes"] == 1024**3
    assert stats["over_quota"] is False


def test_evict_lru_default_target_uses_quota_setting(
    archive_root, db_factory, monkeypatch
):
    item_id = make_item(db_factory)
    path = archive_root / "youtube" / "big.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"q" * 64)
    with db_factory() as db:
        db.add(
            MediaAsset(
                content_item_id=item_id,
                kind="video",
                path="youtube/big.mp4",
                bytes=64,
                sha256="0" * 64,
                container="mp4",
                status="ready",
                last_access_at=datetime.datetime.now(),
            )
        )
        db.commit()
    monkeypatch.setattr(settings, "media_archive_quota_gb", 1.0)

    assert evict_lru()["deleted"] == 0  # 64B 远低于 1GiB，什么都不该删
    assert path.exists()

    monkeypatch.setattr(settings, "media_archive_quota_gb", 1.0)
    assert archive_stats()["quota_bytes"] == 1024**3


# ---------------------------------------------------------------------------
# 7. delete_asset
# ---------------------------------------------------------------------------
def test_delete_asset_removes_file_and_row(archive_root, db_factory):
    item_id = make_item(db_factory)
    archive_video(item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID)
    target = archive_root / "youtube" / f"{ITEM_ID}.mp4"
    assert target.exists()

    assert delete_asset(item_id) is True
    assert not target.exists()
    assert asset_rows(db_factory) == []
    assert delete_asset(item_id) is False


def test_delete_asset_removes_row_when_file_is_already_gone(archive_root, db_factory):
    item_id = make_item(db_factory)
    with db_factory() as db:
        db.add(
            MediaAsset(
                content_item_id=item_id,
                kind="video",
                path="youtube/ghost.mp4",
                bytes=10,
                sha256="1" * 64,
                container="mp4",
                status="ready",
                last_access_at=datetime.datetime.now(),
            )
        )
        db.commit()
    assert not (archive_root / "youtube" / "ghost.mp4").exists()

    assert delete_asset(item_id) is True
    assert asset_rows(db_factory) == []


# ---------------------------------------------------------------------------
# 8. 发布阶段写出坏文件 → failed，绝不 ready
# ---------------------------------------------------------------------------
def test_corrupted_publish_is_marked_failed(archive_root, db_factory, monkeypatch):
    item_id = make_item(db_factory)
    FakeYDL.payload = b"good-download-bytes"

    def broken_publish(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"truncated")  # 长度与内容都对不上

    monkeypatch.setattr(archive_module, "_publish", broken_publish)

    result = archive_video(
        item_id, PATTERN, platform="youtube", platform_item_id=ITEM_ID
    )

    assert result["status"] == "failed"
    assert "校验" in result["error"]
    target = archive_root / "youtube" / f"{ITEM_ID}.mp4"
    assert not target.exists()  # 坏文件必须被删掉
    rows = asset_rows(db_factory)
    assert len(rows) == 1
    assert rows[0].status == "failed"
    assert rows[0].sha256 == ""
    assert rows[0].bytes == 0


# ---------------------------------------------------------------------------
# 9. 取消
# ---------------------------------------------------------------------------
def test_cancel_raises_and_cleans_temp_files(archive_root, db_factory):
    item_id = make_item(db_factory)
    calls = {"n": 0}

    def cancel_check() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # 第一次通过（进锁），下载阶段取消

    with pytest.raises(MediaDownloadCancelled):
        archive_video(
            item_id,
            PATTERN,
            platform="youtube",
            platform_item_id=ITEM_ID,
            cancel_check=cancel_check,
        )

    assert archive_files(archive_root) == []
    assert asset_rows(db_factory) == []
    assert not (archive_root / ".tmp").exists() or not any(
        (archive_root / ".tmp").iterdir()
    )


# ---------------------------------------------------------------------------
# 10. 统计口径
# ---------------------------------------------------------------------------
def test_archive_stats_counts_only_ready_assets(archive_root, db_factory):
    ready_id = make_item(db_factory, remote_id="ready")
    failed_id = make_item(db_factory, remote_id="failed")
    path = archive_root / "youtube" / "ready.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"r" * 128)
    with db_factory() as db:
        db.add(
            MediaAsset(
                content_item_id=ready_id,
                kind="video",
                path="youtube/ready.mp4",
                bytes=128,
                sha256="a" * 64,
                container="mp4",
                status="ready",
                last_access_at=datetime.datetime.now(),
            )
        )
        db.add(
            MediaAsset(
                content_item_id=failed_id,
                kind="video",
                path="youtube/failed.mp4",
                bytes=0,
                sha256="",
                container="mp4",
                status="failed",
                last_access_at=datetime.datetime.now(),
            )
        )
        db.commit()

    stats = archive_stats()

    assert stats["asset_count"] == 1
    assert stats["total_bytes"] == 128
    assert stats["by_kind"] == {"video": {"count": 1, "bytes": 128}}
    assert stats["over_quota"] is False
