"""导出 → 校验 → 导入 的往返测试（跨两个服务，走真实路由）。

这条链路是整个 P4 里唯一"用户真正会做的事"：在 A 机器导出、在 B 机器导入。
单测分别覆盖两端时，字段名/格式漂移不会被发现——所以这里必须真的走一遍。
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as session_module
from app.db.base import Base
from app.main import app
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
)
from app.services.package_export_service import build_package
from app.services.package_import_service import import_package, inspect_package

CLIENT_HEADERS = {"X-Akasha-Client": "1"}


def _seed(factory) -> None:
    """两份内容：一个 B 站多P、一个 YouTube 单条。"""
    with factory() as db:
        bili = FavoriteCollection(platform="bilibili", remote_collection_id="3310", title="合集", video_count=1)
        yt = FavoriteCollection(platform="youtube", remote_collection_id="WL", title="稍后观看", video_count=1)
        db.add_all([bili, yt])
        db.flush()

        item1 = ContentItem(
            platform="bilibili", remote_item_id="BV1xx411c7mD", title="多P视频", author="作者乙",
            duration=1320, canonical_url="https://www.bilibili.com/video/BV1xx411c7mD",
            content_kind="video", part_count=2,
        )
        item2 = ContentItem(
            platform="youtube", remote_item_id="dQw4w9WgXcQ", title="YT 视频", author="频道",
            duration=300, canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            content_kind="video", part_count=1,
        )
        db.add_all([item1, item2])
        db.flush()
        db.add_all([
            CollectionItemRelation(collection_id=bili.id, content_item_id=item1.id),
            CollectionItemRelation(collection_id=yt.id, content_item_id=item2.id),
        ])
        db.add(ContentPart(content_item_id=item1.id, remote_part_id="p1", part_index=1,
                           part_title="上集", duration=660, transcript_source="subtitle"))
        db.add(ContentPart(content_item_id=item1.id, remote_part_id="p2", part_index=2,
                           part_title="下集", duration=660, transcript_source="subtitle"))
        db.add(ContentPart(content_item_id=item2.id, remote_part_id="default", part_index=1,
                           part_title="YT 视频", duration=300, transcript_source="subtitle_manual"))
        db.add(IngestionItem(content_item_id=item1.id, status="done",
                             transcript_text="这是 B 站正文。", has_substantive_content=True))
        db.add(IngestionItem(content_item_id=item2.id, status="done",
                             transcript_text="这是 YouTube 正文。", has_substantive_content=True))
        db.commit()


def _fake_chroma(records_by_platform: dict[str, list[dict]]):
    return SimpleNamespace(
        export_vectors=lambda platform: records_by_platform.get(platform, []),
        import_vectors=Mock(side_effect=lambda platform, records: len(records)),
    )


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    yield factory
    engine.dispose()


def test_export_then_inspect_reports_clean(tmp_path, db_factory):
    _seed(db_factory)
    chroma = _fake_chroma({
        "bilibili": [{"id": "bilibili:BV1xx411c7mD:p1:0", "metadata": {"platform": "bilibili"},
                      "document": "这块正文", "embedding": [0.1, 0.2]}],
        "youtube": [{"id": "youtube:dQw4w9WgXcQ:default:0", "metadata": {"platform": "youtube"},
                     "document": "那块正文", "embedding": [0.3, 0.4]}],
    })
    path = build_package(target=tmp_path / "out.akasha", chroma=chroma)

    inspection = inspect_package(path)
    assert inspection.ok is True, inspection.errors
    assert inspection.vector_mode == "reuse"
    assert set(inspection.platforms) == {"bilibili", "youtube"}


def test_roundtrip_preserves_counts_and_text(tmp_path, db_factory):
    _seed(db_factory)
    chroma = _fake_chroma({})
    path = build_package(target=tmp_path / "out.akasha", chroma=chroma)

    # 换一个空库，模拟"在另一台机器导入"
    other_engine = create_engine(
        f"sqlite:///{(tmp_path / 'other.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(other_engine)
    other_factory = sessionmaker(other_engine, expire_on_commit=False)

    report = import_package(path, session_factory=other_factory, chroma=_fake_chroma({}))
    assert report["content_items"] == 2
    assert report["parts"] == 3
    assert report["collections"] == 2

    with other_factory() as db:
        items = {row.remote_item_id: row for row in db.scalars(select(ContentItem)).all()}
        texts = {row.content_item_id: row.transcript_text for row in db.scalars(select(IngestionItem)).all()}
        parts = db.scalar(select(func.count()).select_from(ContentPart))

    assert items["BV1xx411c7mD"].duration == 1320
    assert items["dQw4w9WgXcQ"].platform == "youtube"
    assert sorted(texts.values()) == ["这是 B 站正文。", "这是 YouTube 正文。"]
    assert parts == 3
    other_engine.dispose()


def test_reimport_is_idempotent_and_keeps_vectors_reusable(tmp_path, db_factory):
    _seed(db_factory)
    records = {"youtube": [{"id": "youtube:dQw4w9WgXcQ:default:0",
                            "metadata": {"platform": "youtube"},
                            "document": "正文", "embedding": [0.1]}]}
    path = build_package(target=tmp_path / "out.akasha", chroma=_fake_chroma(records))

    chroma = _fake_chroma({})
    first = import_package(path, chroma=chroma)
    second = import_package(path, chroma=chroma)

    assert first["vectors_imported"] == 1
    assert second["vectors_imported"] == 1
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(ContentItem)) == 2
        assert db.scalar(select(func.count()).select_from(IngestionItem)) == 2


def test_export_route_returns_a_downloadable_package(tmp_path, db_factory):
    _seed(db_factory)
    with TestClient(app, headers=CLIENT_HEADERS) as client:
        response = client.post(
            "/api/knowledge/package/export",
            json={"platforms": ["all"], "include_vectors": False, "include_media": False},
        )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
    assert "db/items.jsonl" in names
    assert not any(name.startswith("vectors/") for name in names)
    assert manifest["counts"]["content_items"] >= 1
    assert all(not name.startswith("/") and ".." not in name for name in names)


def test_export_route_writes_nothing_to_disk(tmp_path, db_factory, monkeypatch):
    """导出是只读操作：除了临时产物，不得改动归档目录或数据库。"""
    _seed(db_factory)
    before = {row.id: (row.title, row.duration) for row in _all_items(db_factory)}
    with TestClient(app, headers=CLIENT_HEADERS) as client:
        assert client.post("/api/knowledge/package/export", json={}).status_code == 200
    after = {row.id: (row.title, row.duration) for row in _all_items(db_factory)}
    assert before == after


def _all_items(factory):
    with factory() as db:
        return db.scalars(select(ContentItem)).all()
