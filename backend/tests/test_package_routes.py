"""知识库包路由（导出/校验/导入）的接线测试。

用裸 body 上传（不是 multipart），所以这里同时验证"体积上限"与"空 body"两条边界。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as session_module
from app.db.base import Base
from app.main import app
from app.models.entities import ContentItem, IngestionItem
from app.services.package_import_service import SCHEMA_VERSION

CLIENT_HEADERS = {"X-Akasha-Client": "1"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_package(tmp_path: Path, *, items: list[dict], with_vectors: bool = True) -> Path:
    entries = {
        "db/items.jsonl": ("\n".join(json.dumps(row, ensure_ascii=False) for row in items) + "\n").encode(),
        "transcripts/youtube/dQw4w9WgXcQ.md": "# 测试视频\n\n这是一段正文。\n".encode(),
    }
    if with_vectors:
        entries["vectors/youtube.jsonl"] = (
            json.dumps({"id": "youtube:dQw4w9WgXcQ:0:0", "metadata": {"platform": "youtube"},
                        "document": "这是一段正文。", "embedding": [0.1, 0.2]}) + "\n"
        ).encode()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "app_version": "1.3.1",
        "exported_at": "2026-12-03T00:00:00+00:00",
        "platforms": ["youtube"],
        "embedding_model": settings.embedding_model,
        "embedding_dim": 1024,
        "counts": {"content_items": len(items)},
        "files": {name: _sha(payload) for name, payload in entries.items()},
    }
    target = tmp_path / "pkg.akasha"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return target


def _item_row() -> dict:
    return {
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
        "parts": [{"remote_part_id": "default", "part_index": 1,
                   "part_title": "测试视频", "duration": 300,
                   "transcript_source": "subtitle_manual"}],
        "ingestion": {"status": "done", "transcript_text": "这是一段正文。",
                      "error_code": None, "error_message": "", "has_substantive_content": True},
    }


@pytest.fixture
def client():
    with TestClient(app, headers=CLIENT_HEADERS) as instance:
        yield instance


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'routes.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    yield factory
    engine.dispose()


def test_validate_reports_ok_for_a_clean_package(client, tmp_path):
    path = build_package(tmp_path, items=[_item_row()])
    response = client.post("/api/knowledge/package/validate", content=path.read_bytes())
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["vector_mode"] == "reuse"


def test_validate_rejects_garbage_body(client):
    response = client.post("/api/knowledge/package/validate", content=b"not a zip")
    assert response.status_code == 400


def test_validate_rejects_empty_body(client):
    response = client.post("/api/knowledge/package/validate", content=b"")
    assert response.status_code == 400


def test_upload_rejects_oversize_body_before_inspection(client, monkeypatch):
    monkeypatch.setattr(settings, "package_import_max_bytes", 4)

    def unexpected_inspection(_path):
        pytest.fail("Oversized upload reached inspection")

    monkeypatch.setattr("app.services.package_import_service.inspect_package", unexpected_inspection)
    response = client.post("/api/knowledge/package/validate", content=b"12345")
    assert response.status_code == 413


def test_upload_passes_bytes_to_inspection_and_cleans_up(client, monkeypatch):
    from app.services.package_import_service import PackageInspection

    paths = []

    def inspect(path):
        paths.append(path)
        assert path.read_bytes() == b"package preview"
        return PackageInspection(ok=True)

    monkeypatch.setattr("app.services.package_import_service.inspect_package", inspect)
    response = client.post("/api/knowledge/package/validate", content=b"package preview")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert len(paths) == 1 and not paths[0].parent.exists()


def test_validate_rejects_oversize_body(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "package_import_max_bytes", 256)
    path = build_package(tmp_path, items=[_item_row()])
    response = client.post("/api/knowledge/package/validate", content=path.read_bytes())
    assert response.status_code == 413


def test_import_writes_rows_and_is_idempotent(client, tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row()])
    payload = path.read_bytes()

    first = client.post("/api/knowledge/package/import", content=payload)
    assert first.status_code == 200, first.text
    assert first.json()["success"] is True
    assert first.json()["content_items"] == 1

    second = client.post("/api/knowledge/package/import", content=payload)
    assert second.status_code == 200
    with db_factory() as db:
        assert len(db.scalars(select(ContentItem)).all()) == 1
        assert len(db.scalars(select(IngestionItem)).all()) == 1


def test_import_rejects_broken_package_without_writing(client, tmp_path, db_factory):
    path = build_package(tmp_path, items=[_item_row()])
    # 破坏 db/items.jsonl，同时保留 manifest 里的原始哈希 → 校验必须失败
    broken = tmp_path / "broken.akasha"
    with zipfile.ZipFile(path) as source:
        with zipfile.ZipFile(broken, "w") as target:
            for info in source.infolist():
                data = source.read(info)
                if info.filename == "db/items.jsonl":
                    data = b'{"platform":"youtube","remote_item_id":"x"}\n'
                target.writestr(info.filename, data)

    response = client.post("/api/knowledge/package/import", content=broken.read_bytes())
    assert response.status_code == 400
    with db_factory() as db:
        assert db.scalars(select(ContentItem)).all() == []
