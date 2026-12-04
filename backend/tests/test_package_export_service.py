"""YT-15 知识库包导出（``.akasha``）的离线测试。

全部离线：临时 SQLite（``Base.metadata.create_all``）+ 假的向量库
（``SimpleNamespace.export_vectors``），不碰真实 ChromaDB、不联网、不读用户数据。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import zipfile
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app._version import __version__
from app.core.config import settings
from app.db.base import Base
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
    MediaAsset,
)
from app.services.llm_service import EMBEDDING_DIMENSION
from app.services.package_export_service import (
    EMPTY_TRANSCRIPT_PLACEHOLDER,
    SCHEMA_VERSION,
    PackageExportError,
    build_package,
)

FIXED_NOW = datetime.datetime(2026, 12, 3, 0, 0, 0, tzinfo=datetime.timezone.utc)
EXPORTED_AT_ISO = "2026-12-03T00:00:00+00:00"

#: 假向量库的数据。条数固定，用来断言 manifest.counts.chunks。
FAKE_VECTORS: dict[str, list[dict]] = {
    "douyin": [
        {
            "id": f"douyin:1001:1:{index}",
            "metadata": {"platform": "douyin", "item": "1001", "chunk": index},
            "document": f"抖音片段 {index}",
            "embedding": [0.1 * (index + 1), 0.2, 0.3],
        }
        for index in range(3)
    ],
    "bilibili": [
        {
            "id": f"bilibili:2002:1:{index}",
            "metadata": {"platform": "bilibili", "item": "2002", "chunk": index},
            "document": f"B站片段 {index}",
            "embedding": [0.5, 0.6 + index],
        }
        for index in range(2)
    ],
}


def _fake_chroma() -> SimpleNamespace:
    """只实现 export_vectors(platform) 的最小替身；未登记平台返回空列表。"""
    return SimpleNamespace(
        export_vectors=lambda platform: [dict(record) for record in FAKE_VECTORS.get(platform, [])]
    )


@pytest.fixture()
def db_factory(tmp_path):
    """临时 SQLite 库：与仓库别处的注入方式一致（session_factory）。"""
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'export.db').as_posix()}",
        future=True,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, class_=Session, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _seed_core(factory) -> dict[str, int]:
    """两条活跃内容 + 一条已停用内容 + 两条活跃收藏夹 + 一条停用收藏夹。"""
    with factory() as db:
        col_douyin = FavoriteCollection(
            platform="douyin", remote_collection_id="col-dy", title="抖音收藏", is_active=True
        )
        col_bilibili = FavoriteCollection(
            platform="bilibili", remote_collection_id="col-bili", title="B站收藏", is_active=True
        )
        col_hidden = FavoriteCollection(
            platform="douyin", remote_collection_id="col-hidden", title="已隐藏", is_active=False
        )
        db.add_all([col_douyin, col_bilibili, col_hidden])
        db.flush()

        item_video = ContentItem(
            platform="douyin",
            remote_item_id="1001",
            title="抖音视频标题",
            author="抖音作者",
            duration=120,
            content_kind="video",
            canonical_url="https://www.douyin.com/video/1001",
            cover_url="https://example.test/cover-1001.jpg",
            part_count=2,
            is_active=True,
        )
        item_note = ContentItem(
            platform="bilibili",
            remote_item_id="2002",
            title="B站视频标题",
            author="B站作者",
            duration=0,
            content_kind="note",
            canonical_url="https://www.bilibili.com/video/2002",
            cover_url="",
            part_count=1,
            is_active=True,
        )
        item_inactive = ContentItem(
            platform="douyin",
            remote_item_id="1003",
            title="已停用条目",
            author="某人",
            duration=30,
            content_kind="video",
            is_active=False,
        )
        db.add_all([item_video, item_note, item_inactive])
        db.flush()

        db.add_all(
            [
                CollectionItemRelation(
                    collection_id=col_douyin.id, content_item_id=item_video.id, is_active=True
                ),
                CollectionItemRelation(
                    collection_id=col_bilibili.id, content_item_id=item_note.id, is_active=True
                ),
                # 停用收藏夹的关联不该出现在 collections 里
                CollectionItemRelation(
                    collection_id=col_hidden.id, content_item_id=item_video.id, is_active=True
                ),
                CollectionItemRelation(
                    collection_id=col_douyin.id, content_item_id=item_inactive.id, is_active=True
                ),
            ]
        )

        db.add_all(
            [
                ContentPart(
                    content_item_id=item_video.id,
                    remote_part_id="p1",
                    part_index=1,
                    part_title="第一集",
                    duration=60,
                    transcript_source="audio_asr",
                ),
                ContentPart(
                    content_item_id=item_video.id,
                    remote_part_id="p2",
                    part_index=2,
                    part_title="第二集",
                    duration=60,
                    transcript_source="subtitle",
                ),
                IngestionItem(
                    content_item_id=item_video.id,
                    status="completed",
                    transcript_text="抖音正文全文",
                    error_code=None,
                    error_message="",
                    has_substantive_content=True,
                ),
                # 正文为空：导出仍要写 transcripts 文件（写占位符）
                IngestionItem(
                    content_item_id=item_note.id,
                    status="completed",
                    transcript_text="",
                    error_code=None,
                    error_message="",
                    has_substantive_content=False,
                ),
            ]
        )
        db.commit()
        return {
            "col_douyin": col_douyin.id,
            "col_bilibili": col_bilibili.id,
            "item_video": item_video.id,
            "item_note": item_note.id,
            "item_inactive": item_inactive.id,
        }


def _read_manifest(package_path) -> dict:
    with zipfile.ZipFile(package_path) as archive:
        return json.loads(archive.read("manifest.json").decode("utf-8"))


def _read_jsonl(package_path, name: str) -> list[dict]:
    with zipfile.ZipFile(package_path) as archive:
        raw = archive.read(name).decode("utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _entry_names(package_path) -> list[str]:
    with zipfile.ZipFile(package_path) as archive:
        return archive.namelist()


def _build(tmp_path, factory, name: str = "export.akasha", **kwargs):
    return build_package(
        target=tmp_path / name,
        session_factory=factory,
        chroma=kwargs.pop("chroma", _fake_chroma()),
        now=kwargs.pop("now", FIXED_NOW),
        **kwargs,
    )


# ----------------------------------------------------------------------
# 1. manifest 字段与 counts
# ----------------------------------------------------------------------
def test_manifest_has_all_required_fields_and_real_counts(tmp_path, db_factory):
    _seed_core(db_factory)
    package = _build(tmp_path, db_factory)
    assert package.is_file()

    manifest = _read_manifest(package)
    assert manifest["schema_version"] == SCHEMA_VERSION == 1
    assert manifest["app_version"] == __version__
    assert manifest["exported_at"] == EXPORTED_AT_ISO
    assert manifest["platforms"] == ["bilibili", "douyin"]
    assert manifest["embedding_model"] == settings.embedding_model
    assert manifest["embedding_dim"] == EMBEDDING_DIMENSION == 1024

    # 与数据库真实行数一致：2 条活跃内容、2 条活跃收藏夹、2 个分P、
    # 向量 3+2=5 条（停用内容与停用收藏夹都不计）。
    assert manifest["counts"] == {
        "content_items": 2,
        "collections": 2,
        "parts": 2,
        "chunks": 5,
    }
    assert manifest["warnings"] == []
    assert manifest["options"] == {"include_vectors": True, "include_media": False}

    # files 恰好覆盖除 manifest.json 之外的全部条目
    names = set(_entry_names(package))
    assert "manifest.json" in names
    assert set(manifest["files"]) == names - {"manifest.json"}
    assert "db/items.jsonl" in manifest["files"]
    assert "transcripts/douyin/1001.md" in manifest["files"]
    assert "vectors/douyin.jsonl" in manifest["files"]
    assert not any(name.startswith("media/") for name in names)


# ----------------------------------------------------------------------
# 2. 每个 sha256 都对得上
# ----------------------------------------------------------------------
def test_every_declared_sha256_matches_zip_contents(tmp_path, db_factory):
    _seed_core(db_factory)
    package = _build(tmp_path, db_factory)
    manifest = _read_manifest(package)

    with zipfile.ZipFile(package) as archive:
        for name, expected in manifest["files"].items():
            digest = hashlib.sha256(archive.read(name)).hexdigest()
            assert digest == expected, f"哈希不匹配：{name}"
        # 每个 hex 都是 64 位小写十六进制
        assert all(len(value) == 64 and value.islower() for value in manifest["files"].values())


# ----------------------------------------------------------------------
# 3. items.jsonl 行内容
# ----------------------------------------------------------------------
def test_items_jsonl_only_contains_active_items_with_all_sections(tmp_path, db_factory):
    ids = _seed_core(db_factory)
    package = _build(tmp_path, db_factory)

    rows = _read_jsonl(package, "db/items.jsonl")
    assert len(rows) == 2
    remote_ids = {row["remote_item_id"] for row in rows}
    assert remote_ids == {"1001", "2002"}
    assert "1003" not in remote_ids  # is_active=False 的内容项不导出

    by_remote = {row["remote_item_id"]: row for row in rows}
    douyin = by_remote["1001"]
    assert douyin["platform"] == "douyin"
    assert douyin["title"] == "抖音视频标题"
    assert douyin["author"] == "抖音作者"
    assert douyin["duration"] == 120
    assert douyin["content_kind"] == "video"
    assert douyin["canonical_url"] == "https://www.douyin.com/video/1001"
    assert douyin["cover_url"] == "https://example.test/cover-1001.jpg"
    assert douyin["part_count"] == 2
    # 停用收藏夹（col-hidden）的关联不导出
    assert douyin["collections"] == ["col-dy"]
    assert [part["remote_part_id"] for part in douyin["parts"]] == ["p1", "p2"]
    assert douyin["parts"][0] == {
        "remote_part_id": "p1",
        "part_index": 1,
        "part_title": "第一集",
        "duration": 60,
        "transcript_source": "audio_asr",
    }
    assert douyin["ingestion"] == {
        "status": "completed",
        "transcript_text": "抖音正文全文",
        "error_code": None,
        "error_message": "",
        "has_substantive_content": True,
    }

    bilibili = by_remote["2002"]
    assert bilibili["collections"] == ["col-bili"]
    assert bilibili["parts"] == []
    assert bilibili["ingestion"]["transcript_text"] == ""
    assert bilibili["ingestion"]["has_substantive_content"] is False
    assert ids["item_video"] and ids["item_note"]  # 种子确实建好了两行

    # 可复现的序列化：每行都是 sort_keys 的紧凑 JSON
    with zipfile.ZipFile(package) as archive:
        first_line = archive.read("db/items.jsonl").decode("utf-8").splitlines()[0]
    reparsed = json.loads(first_line)
    assert json.dumps(reparsed, ensure_ascii=False, sort_keys=True) == first_line
    assert "\\u" not in first_line  # ensure_ascii=False


# ----------------------------------------------------------------------
# 4. transcripts 文件（含空正文）
# ----------------------------------------------------------------------
def test_transcript_files_include_full_text_and_empty_body_placeholder(tmp_path, db_factory):
    _seed_core(db_factory)
    package = _build(tmp_path, db_factory)

    with zipfile.ZipFile(package) as archive:
        douyin_md = archive.read("transcripts/douyin/1001.md").decode("utf-8")
        bilibili_md = archive.read("transcripts/bilibili/2002.md").decode("utf-8")

    assert "抖音视频标题" in douyin_md
    assert "douyin" in douyin_md
    assert "抖音作者" in douyin_md
    assert "https://www.douyin.com/video/1001" in douyin_md
    assert "抖音正文全文" in douyin_md
    # 正文是文件最后的内容，且与 transcript_text 完全一致
    assert douyin_md.rstrip("\n").endswith("抖音正文全文")

    # 正文为空：文件仍然存在，写占位符而不是跳过
    assert bilibili_md.rstrip("\n").endswith(EMPTY_TRANSCRIPT_PLACEHOLDER)
    assert EMPTY_TRANSCRIPT_PLACEHOLDER == "（无正文）"
    assert "B站视频标题" in bilibili_md


# ----------------------------------------------------------------------
# 5. include_vectors=False
# ----------------------------------------------------------------------
def test_include_vectors_false_omits_vectors_directory(tmp_path, db_factory):
    _seed_core(db_factory)
    package = _build(tmp_path, db_factory, name="no-vectors.akasha", include_vectors=False)

    names = _entry_names(package)
    assert not any(name.startswith("vectors/") for name in names)
    manifest = _read_manifest(package)
    assert manifest["counts"]["chunks"] == 0
    assert manifest["options"]["include_vectors"] is False
    # 其它内容照旧
    assert "db/items.jsonl" in names
    assert "transcripts/douyin/1001.md" in names
    assert set(manifest["files"]) == set(names) - {"manifest.json"}


# ----------------------------------------------------------------------
# 6. 同一份数据导两次 → 数据逐字节一致
# ----------------------------------------------------------------------
def test_two_exports_of_same_data_are_byte_identical(tmp_path, db_factory):
    _seed_core(db_factory)
    first = _build(tmp_path, db_factory, name="first.akasha")
    second = _build(tmp_path, db_factory, name="second.akasha")

    with zipfile.ZipFile(first) as left, zipfile.ZipFile(second) as right:
        assert left.read("db/items.jsonl") == right.read("db/items.jsonl")
        left_manifest = json.loads(left.read("manifest.json").decode("utf-8"))
        right_manifest = json.loads(right.read("manifest.json").decode("utf-8"))
        assert left_manifest["files"] == right_manifest["files"]
        assert left_manifest["counts"] == right_manifest["counts"]
        assert left_manifest["exported_at"] == right_manifest["exported_at"]
        # 条目顺序也稳定
        assert left.namelist() == right.namelist()

    # 固定时间戳下整个 zip 逐字节一致（exported_at 也相同）
    assert first.read_bytes() == second.read_bytes()


# ----------------------------------------------------------------------
# 7. include_media=True 且有文件缺失
# ----------------------------------------------------------------------
def test_missing_media_is_recorded_as_warning_without_failing(tmp_path, db_factory, monkeypatch):
    ids = _seed_core(db_factory)
    archive_root = tmp_path / "media_archive"
    (archive_root / "douyin").mkdir(parents=True)
    (archive_root / "douyin" / "1001.mp4").write_bytes(b"fake-video-bytes")
    monkeypatch.setattr(settings, "media_archive_dir", str(archive_root))

    with db_factory() as db:
        db.add_all(
            [
                MediaAsset(
                    content_item_id=ids["item_video"],
                    kind="video",
                    path="douyin/1001.mp4",
                    bytes=16,
                    status="ready",
                ),
                # 数据库说就绪，但磁盘上这个文件不存在
                MediaAsset(
                    content_item_id=ids["item_note"],
                    kind="video",
                    path="bilibili/2002.mp4",
                    bytes=999,
                    status="ready",
                ),
            ]
        )
        db.commit()

    package = _build(tmp_path, db_factory, name="with-media.akasha", include_media=True)
    assert package.is_file()

    manifest = _read_manifest(package)
    assert any("bilibili/2002.mp4" in warning for warning in manifest["warnings"])

    with zipfile.ZipFile(package) as archive:
        names = archive.namelist()
        assert "media/douyin/1001.mp4" in names
        assert "media/bilibili/2002.mp4" not in names
        assert archive.read("media/douyin/1001.mp4") == b"fake-video-bytes"
        for name, expected in manifest["files"].items():
            assert hashlib.sha256(archive.read(name)).hexdigest() == expected
        assert set(manifest["files"]) == set(names) - {"manifest.json"}


# ----------------------------------------------------------------------
# 8. 条目名安全
# ----------------------------------------------------------------------
def test_entry_names_never_escape_or_include_dotdot(tmp_path, db_factory):
    ids = _seed_core(db_factory)
    with db_factory() as db:
        # 恶意/脏数据：收藏夹标题与远端 id 都带路径穿越写法
        evil_collection = FavoriteCollection(
            platform="douyin", remote_collection_id="col-evil", title="../../etc/passwd", is_active=True
        )
        evil_item = ContentItem(
            platform="douyin",
            remote_item_id="../evil",
            title="穿越标题",
            author="某人",
            duration=10,
            content_kind="video",
            is_active=True,
        )
        db.add_all([evil_collection, evil_item])
        db.flush()
        db.add(
            CollectionItemRelation(
                collection_id=evil_collection.id, content_item_id=evil_item.id, is_active=True
            )
        )
        db.add(
            IngestionItem(
                content_item_id=evil_item.id,
                status="completed",
                transcript_text="穿越正文",
                has_substantive_content=True,
            )
        )
        db.commit()

    package = _build(tmp_path, db_factory, name="hostile.akasha")
    names = _entry_names(package)

    for name in names:
        assert not name.startswith("/")
        assert not name.startswith("\\")
        assert ".." not in name
        assert "\\" not in name
        assert "etc/passwd" not in name

    # 转写文件用（清洗后的）item_id 命名，标题不进文件名
    evil_entries = [name for name in names if name.startswith("transcripts/douyin/") and "evil" in name]
    assert evil_entries == ["transcripts/douyin/_evil.md"]
    assert not any("穿越标题" in name for name in names)

    # 收藏夹标题只出现在 db/items.jsonl 的数据里，不进任何条目名
    rows = _read_jsonl(package, "db/items.jsonl")
    evil_row = next(row for row in rows if row["remote_item_id"] == "../evil")
    assert evil_row["collections"] == ["col-evil"]

    manifest = _read_manifest(package)
    assert set(manifest["files"]) == set(names) - {"manifest.json"}
    assert ids["item_video"]


# ----------------------------------------------------------------------
# 附加：清洗后重名的两个作品 id —— 只跳过 Markdown，条目本身不能丢
# ----------------------------------------------------------------------
def test_sanitised_name_collision_keeps_items_and_warns(tmp_path, db_factory):
    _seed_core(db_factory)
    with db_factory() as db:
        # "a/b" 与 "a_b" 清洗后都是 "a_b"
        first = ContentItem(platform="douyin", remote_item_id="a/b", title="斜杠",
                            duration=5, content_kind="video", is_active=True)
        second = ContentItem(platform="douyin", remote_item_id="a_b", title="下划线",
                             duration=5, content_kind="video", is_active=True)
        db.add_all([first, second])
        db.flush()
        db.add_all(
            [
                IngestionItem(content_item_id=first.id, status="completed",
                              transcript_text="斜杠正文", has_substantive_content=True),
                IngestionItem(content_item_id=second.id, status="completed",
                              transcript_text="下划线正文", has_substantive_content=True),
            ]
        )
        db.commit()

    package = _build(tmp_path, db_factory, name="collision.akasha", include_vectors=False)
    manifest = _read_manifest(package)
    names = _entry_names(package)

    # 两条内容都在 items.jsonl 里（正文不丢）
    rows = _read_jsonl(package, "db/items.jsonl")
    assert {"a/b", "a_b"} <= {row["remote_item_id"] for row in rows}
    assert manifest["counts"]["content_items"] == len(rows) == 4

    # 只有一条 Markdown（"a/b" 先排序，先占位），并留下 warning
    assert names.count("transcripts/douyin/a_b.md") == 1
    assert any("重名" in warning for warning in manifest["warnings"])
    assert set(manifest["files"]) == set(names) - {"manifest.json"}


# ----------------------------------------------------------------------
# 附加：未登记平台直接拒绝（不产出指向错误平台的包）
# ----------------------------------------------------------------------
def test_unknown_platform_is_rejected(tmp_path, db_factory):
    _seed_core(db_factory)
    with pytest.raises(PackageExportError):
        _build(tmp_path, db_factory, platforms=["douyin", "not-a-platform"])

# ----------------------------------------------------------------------
# 11. include_media 下条目顺序也必须稳定（否则两次导出字节不同）
# ----------------------------------------------------------------------
def test_media_entries_are_written_in_a_stable_order(tmp_path, db_factory, monkeypatch):
    """媒体条目必须按**名字**排序写入，而不是按数据库返回顺序。

    注意：只断言"两次导出字节相同"是**抓不住**缺失排序的——同一份未排序代码
    跑两次结果当然一样。所以这里刻意让数据库顺序（按 kind：audio < video）与
    名字顺序（a-… < z-…）**相反**，再断言 zip 里的顺序是名字顺序。
    """
    ids = _seed_core(db_factory)
    archive_root = tmp_path / "media_archive"
    (archive_root / "douyin").mkdir(parents=True)
    for name in ("z-audio.mp3", "a-video.mp4"):
        (archive_root / "douyin" / name).write_bytes(b"x" * 64)
    monkeypatch.setattr(settings, "media_archive_dir", str(archive_root))

    with db_factory() as db:
        db.add_all([
            # kind 排序：audio 在前，video 在后 → 与文件名排序相反
            MediaAsset(content_item_id=ids["item_video"], kind="audio",
                       path="douyin/z-audio.mp3", bytes=64, sha256="0" * 64,
                       container="mp3", status="ready"),
            MediaAsset(content_item_id=ids["item_video"], kind="video",
                       path="douyin/a-video.mp4", bytes=64, sha256="0" * 64,
                       container="mp4", height=720, status="ready"),
        ])
        db.commit()

    fixed = datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc)
    first = build_package(target=tmp_path / "a.akasha", include_media=True,
                          session_factory=db_factory, chroma=_fake_chroma(), now=fixed)
    second = build_package(target=tmp_path / "b.akasha", include_media=True,
                           session_factory=db_factory, chroma=_fake_chroma(), now=fixed)
    assert first.read_bytes() == second.read_bytes(), "媒体条目顺序不稳定会让整包不可复现"

    with zipfile.ZipFile(first) as archive:
        media_names = [name for name in archive.namelist() if name.startswith("media/")]
    assert media_names == sorted(media_names), f"媒体条目未按名字排序：{media_names}"
