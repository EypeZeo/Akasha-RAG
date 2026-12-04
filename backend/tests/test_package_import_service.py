"""知识库包导入（YT-16）的契约测试：安全边界、幂等、向量兼容性。

导入包被视为**不可信输入**，所以这里的断言重点是"坏包不会造成任何写入/越界"，
而不是"好包能被读进来"。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as session_module
from app.db.base import Base
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
)
from app.services.package_import_service import (
    SCHEMA_VERSION,
    PackageImportError,
    import_package,
    inspect_package,
    safe_entry_name,
)


# --------------------------------------------------------------------------
# 包构造工具
# --------------------------------------------------------------------------
def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_package(
    tmp_path: Path,
    *,
    items: list[dict],
    vectors: dict[str, list[dict]] | None = None,
    manifest_extra: dict | None = None,
    files_override: dict[str, str] | None = None,
    extra_entries: dict[str, bytes] | None = None,
    skip_manifest: bool = False,
) -> Path:
    entries: dict[str, bytes] = {}
    entries["db/items.jsonl"] = (
        "\n".join(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in items) + "\n"
    ).encode("utf-8")
    for platform, records in (vectors or {}).items():
        entries[f"vectors/{platform}.jsonl"] = (
            "\n".join(json.dumps(row, ensure_ascii=False) for row in records) + "\n"
        ).encode("utf-8")
    for name, payload in (extra_entries or {}).items():
        entries[name] = payload

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "app_version": "1.3.1",
        "exported_at": "2026-12-03T00:00:00+00:00",
        "platforms": sorted({row.get("platform") for row in items}),
        "embedding_model": settings.embedding_model,
        "embedding_dim": 1024,
        "counts": {"content_items": len(items)},
        "files": files_override if files_override is not None else {
            name: _sha(payload) for name, payload in entries.items()
        },
    }
    manifest.update(manifest_extra or {})

    target = tmp_path / "test.akasha"
    with zipfile.ZipFile(target, "w") as archive:
        if not skip_manifest:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return target


def _item_row(**overrides) -> dict:
    row = {
        "platform": "youtube",
        "remote_item_id": "dQw4w9WgXcQ",
        "title": "测试视频",
        "author": "频道",
        "duration": 300,
        "content_kind": "video",
        "canonical_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "cover_url": "",
        "part_count": 1,
        "collections": ["WL"],
        "parts": [
            {"remote_part_id": "default", "part_index": 1, "part_title": "测试视频",
             "duration": 300, "transcript_source": "subtitle_manual"},
        ],
        "ingestion": {
            "status": "done", "transcript_text": "这是一段正文。",
            "error_code": None, "error_message": "", "has_substantive_content": True,
        },
    }
    row.update(overrides)
    return row


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'import.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    yield factory
    engine.dispose()


class FakeChroma:
    def __init__(self) -> None:
        self.imported: dict[str, list[dict]] = {}

    def import_vectors(self, platform: str, records: list[dict]) -> int:
        self.imported.setdefault(platform, []).extend(records)
        return len(records)


# --------------------------------------------------------------------------
# 1. 条目名安全（zip-slip 的四种写法）
# --------------------------------------------------------------------------
@pytest.mark.parametrize("name", [
    "/etc/passwd",
    "../evil.txt",
    "a/../../b",
    "a\\..\\b",
    "./db/items.jsonl",
    "",
])
def test_safe_entry_name_rejects_escapes(name):
    if name == "./db/items.jsonl":
        # 反例：这是合法的相对路径，只是需要被规范化
        assert safe_entry_name(name) == "db/items.jsonl"
        return
    assert safe_entry_name(name) is None


def test_safe_entry_name_normalises_backslashes():
    assert safe_entry_name("transcripts\\douyin\\1.md") == "transcripts/douyin/1.md"


# --------------------------------------------------------------------------
# 2. 只读校验
# --------------------------------------------------------------------------
def test_missing_manifest_is_rejected(tmp_path):
    path = build_package(tmp_path, items=[_item_row()], skip_manifest=True)
    with pytest.raises(PackageImportError, match="manifest"):
        inspect_package(path)


def test_schema_version_mismatch_is_reported(tmp_path):
    path = build_package(tmp_path, items=[_item_row()], manifest_extra={"schema_version": 99})
    inspection = inspect_package(path)
    assert inspection.ok is False
    assert any("版本" in error for error in inspection.errors)


def test_tampered_payload_fails_hash_check(tmp_path):
    good = build_package(tmp_path, items=[_item_row()])
    with zipfile.ZipFile(good) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    # manifest 声明的是原始内容的哈希，但写入的是被改过的内容
    tampered = tmp_path / "tampered.akasha"
    with zipfile.ZipFile(tampered, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("db/items.jsonl", b'{"platform":"youtube"}\n')
    inspection = inspect_package(tampered)
    assert inspection.ok is False
    assert any("校验失败" in error for error in inspection.errors)


def test_clean_package_reports_reuse_mode(tmp_path):
    path = build_package(
        tmp_path, items=[_item_row()],
        vectors={"youtube": [{"id": "youtube:dQw4w9WgXcQ:0:0", "metadata": {}, "document": "x", "embedding": [0.1]}]},
    )
    inspection = inspect_package(path)
    assert inspection.ok is True, inspection.errors
    assert inspection.vector_mode == "reuse"
    assert inspection.platforms == ["youtube"]


def test_embedding_model_mismatch_switches_to_rebuild(tmp_path):
    path = build_package(tmp_path, items=[_item_row()], manifest_extra={"embedding_model": "old-model"})
    inspection = inspect_package(path, current_embedding_model="new-model")
    assert inspection.ok is True
    assert inspection.vector_mode == "rebuild"
    assert any("Embedding 模型" in warning for warning in inspection.warnings)


def test_oversize_package_is_rejected(tmp_path):
    path = build_package(tmp_path, items=[_item_row()], extra_entries={"transcripts/x.md": b"x" * 5000})
    inspection = inspect_package(path, max_total_bytes=100)
    assert inspection.ok is False
    assert any("体积" in error for error in inspection.errors)


# --------------------------------------------------------------------------
# 3. 落库
# --------------------------------------------------------------------------
def test_import_creates_items_collections_parts_and_state(tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row()])
    report = import_package(path, chroma=FakeChroma())

    assert report["content_items"] == 1
    assert report["collections"] == 1
    assert report["parts"] == 1

    with db_factory() as db:
        item = db.scalar(select(ContentItem))
        collection = db.scalar(select(FavoriteCollection))
        part = db.scalar(select(ContentPart))
        ingestion = db.scalar(select(IngestionItem))
        link = db.scalar(select(CollectionItemRelation))
    assert item.platform == "youtube" and item.remote_item_id == "dQw4w9WgXcQ"
    assert item.content_kind == "video"
    assert collection.remote_collection_id == "WL"
    assert part.transcript_source == "subtitle_manual"
    # 这个包**没有**带向量（include_vectors=False 导出），因此状态必须压回 pending：
    # 向量库是空的，标成 done 会让用户以为已经可检索。
    assert ingestion.status == "pending"
    assert ingestion.transcript_text == "这是一段正文。"
    assert ingestion.has_substantive_content is True
    assert link.is_active is True


def test_content_kind_is_recomputed_not_trusted(tmp_path, db_factory):
    """包里声称 video，但 duration=0 —— 必须按本仓库唯一判据重算成 note。"""
    path = build_package(tmp_path, items=[_item_row(duration=0, content_kind="video")])
    import_package(path, chroma=FakeChroma())
    with db_factory() as db:
        assert db.scalar(select(ContentItem)).content_kind == "note"


def test_content_kind_is_recomputed_on_update_too(tmp_path, db_factory):
    """第二次导入（更新分支）同样不能信任包里的 content_kind。"""
    first = build_package(tmp_path, items=[_item_row(title="第一版")])
    import_package(first, chroma=FakeChroma())

    # 同一个 id，时长改成 0，但仍声称 video
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = build_package(second_dir, items=[_item_row(duration=0, content_kind="video")])
    import_package(second, chroma=FakeChroma())

    with db_factory() as db:
        item = db.scalar(select(ContentItem))
    assert item.duration == 0
    assert item.content_kind == "note"


def test_import_is_idempotent(tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row()])
    import_package(path, chroma=FakeChroma())
    import_package(path, chroma=FakeChroma())

    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(ContentItem)) == 1
        assert db.scalar(select(func.count()).select_from(FavoriteCollection)) == 1
        assert db.scalar(select(func.count()).select_from(ContentPart)) == 1
        assert db.scalar(select(func.count()).select_from(IngestionItem)) == 1
        assert db.scalar(select(func.count()).select_from(CollectionItemRelation)) == 1


def test_rebuild_mode_marks_pending_and_skips_vectors(tmp_path, db_factory):
    path = build_package(
        tmp_path, items=[_item_row()],
        vectors={"youtube": [{"id": "youtube:dQw4w9WgXcQ:0:0", "metadata": {}, "document": "x", "embedding": [0.1]}]},
        manifest_extra={"embedding_model": "old-model"},
    )
    chroma = FakeChroma()
    report = import_package(path, chroma=chroma)

    assert report["vector_mode"] == "rebuild"
    assert chroma.imported == {}
    with db_factory() as db:
        ingestion = db.scalar(select(IngestionItem))
    assert ingestion.status == "pending", "没有向量就必须让用户重建索引，而不是标成 done"
    assert ingestion.transcript_text == "这是一段正文。", "文本仍要导入，别丢"


def test_reuse_mode_imports_vectors(tmp_path, db_factory):
    records = [{"id": "youtube:dQw4w9WgXcQ:0:0", "metadata": {}, "document": "x", "embedding": [0.1, 0.2]}]
    path = build_package(tmp_path, items=[_item_row()], vectors={"youtube": records})
    chroma = FakeChroma()
    report = import_package(path, chroma=chroma)
    assert report["vectors_imported"] == 1
    assert chroma.imported["youtube"] == records


def test_unregistered_platform_rows_are_skipped_with_warning(tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row(platform="myspace")])
    report = import_package(path, chroma=FakeChroma())
    assert report["content_items"] == 0
    assert report["skipped_items"] == 1
    assert any("myspace" in warning for warning in report["warnings"])
    with db_factory() as db:
        assert db.scalars(select(ContentItem)).all() == []


def test_bad_package_raises_before_touching_database(tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row()], manifest_extra={"schema_version": 99})
    with pytest.raises(PackageImportError):
        import_package(path, chroma=FakeChroma())
    with db_factory() as db:
        assert db.scalars(select(ContentItem)).all() == []
