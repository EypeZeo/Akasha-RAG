"""归档路由（P4）的接线测试：404/400 边界 + 成功路径 + 清理与删除。

归档服务本身由 ``test_media_archive_service.py`` 覆盖；这里只验证路由把
"用户点了一个按钮"正确翻译成服务调用，并且在禁用/不存在时给出可读原因。
"""
from __future__ import annotations

import datetime
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as session_module
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.entities import ContentItem, MediaAsset

CLIENT_HEADERS = {"X-Akasha-Client": "1"}


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'archive_routes.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    yield factory
    engine.dispose()


@pytest.fixture
def client(db_factory):
    def override_get_db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, headers=CLIENT_HEADERS) as instance:
        yield instance
    app.dependency_overrides.pop(get_db, None)


def _seed(factory, platform="youtube", remote_id="dQw4w9WgXcQ") -> int:
    with factory() as db:
        item = ContentItem(
            platform=platform, remote_item_id=remote_id, title="视频", duration=300,
            canonical_url=f"https://www.youtube.com/watch?v={remote_id}",
        )
        db.add(item)
        db.commit()
        return item.id


@pytest.fixture
def ready_archive(tmp_path, db_factory, monkeypatch):
    archive_root = tmp_path / "media_archive"
    archive_root.mkdir()
    monkeypatch.setattr(settings, "media_archive_dir", str(archive_root))

    item_id = _seed(db_factory)
    relative_path = "youtube/dQw4w9WgXcQ.mp4"
    video_path = archive_root / "youtube" / "dQw4w9WgXcQ.mp4"
    video_path.parent.mkdir(parents=True)
    payload = b"archive route fixture bytes"
    video_path.write_bytes(payload)
    old_access = datetime.datetime(2000, 1, 1)

    with db_factory() as db:
        db.add(MediaAsset(
            content_item_id=item_id,
            kind="video",
            path=relative_path,
            bytes=len(payload),
            container="mp4",
            status="ready",
            last_access_at=old_access,
        ))
        db.commit()

    return item_id, payload, old_access


def test_archive_stats_route_returns_shape(client):
    response = client.get("/api/knowledge/archive/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert "asset_count" in body and "quota_bytes" in body


def test_archive_missing_item_is_404(client):
    response = client.post("/api/knowledge/archive/999999")
    assert response.status_code == 404


def test_archive_disabled_reports_reason(client, db_factory, monkeypatch):
    item_id = _seed(db_factory)
    from app.services import settings_store

    monkeypatch.setattr(
        settings_store, "get_archive_preferences",
        lambda: settings_store.ArchivePreferences(enabled=False, max_height=1080, quota_gb=20.0),
    )
    response = client.post(f"/api/knowledge/archive/{item_id}")
    assert response.status_code == 400
    assert "归档" in response.json()["detail"]


def test_archive_success_is_reported(client, db_factory, monkeypatch):
    item_id = _seed(db_factory)
    captured: dict = {}

    def fake_archive(content_item_id, url, *, platform, platform_item_id, cancel_check=None):
        captured.update(id=content_item_id, url=url, platform=platform, item=platform_item_id)
        return {"status": "ready", "path": "youtube/dQw4w9WgXcQ.mp4", "bytes": 2048, "height": 720, "error": ""}

    monkeypatch.setattr("app.services.media_archive_service.archive_video", fake_archive)
    response = client.post(f"/api/knowledge/archive/{item_id}")
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["bytes"] == 2048
    # 路由必须把注册表里的规范链接传下去，而不是让服务自己拼
    assert captured["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert captured["platform"] == "youtube"


def test_archive_download_returns_bytes_and_updates_last_access(
    client, db_factory, ready_archive
):
    item_id, payload, old_access = ready_archive

    response = client.get(f"/api/knowledge/archive/{item_id}/download")

    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == f'attachment; filename="video-{item_id}.mp4"'
    with db_factory() as db:
        asset = db.query(MediaAsset).filter_by(content_item_id=item_id, kind="video").one()
        assert asset.last_access_at > old_access


@pytest.mark.parametrize(
    ("range_header", "slice_start", "slice_end"),
    [
        ("bytes=2-8", 2, 8),
        ("bytes=-5", -5, None),
    ],
)
def test_archive_download_serves_closed_and_suffix_byte_ranges(
    client, ready_archive, range_header, slice_start, slice_end
):
    item_id, payload, _old_access = ready_archive

    response = client.get(
        f"/api/knowledge/archive/{item_id}/download",
        headers={"Range": range_header},
    )

    assert response.status_code == 206
    if slice_start < 0:
        start = len(payload) + slice_start
        end = len(payload) - 1
        expected = payload[start:]
    else:
        start = slice_start
        end = slice_end
        expected = payload[start:end + 1]
    assert response.headers["content-range"] == f"bytes {start}-{end}/{len(payload)}"
    assert response.content == expected


def test_archive_download_allows_same_origin_navigation_without_client_header(
    client, ready_archive
):
    item_id, payload, _old_access = ready_archive
    client.headers.pop("X-Akasha-Client", None)

    response = client.get(
        f"/api/knowledge/archive/{item_id}/download",
        headers={"Sec-Fetch-Site": "same-origin"},
    )

    assert "x-akasha-client" not in client.headers
    assert response.status_code == 200
    assert response.content == payload


def test_archive_download_rejects_cross_site_request_without_client_header(client):
    client.headers.pop("X-Akasha-Client", None)

    response = client.get(
        "/api/knowledge/archive/1/download",
        headers={"Sec-Fetch-Site": "cross-site"},
    )

    assert "x-akasha-client" not in client.headers
    assert response.status_code == 403


def test_archive_download_missing_file_returns_404(client, db_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_archive_dir", str(tmp_path / "media_archive"))
    item_id = _seed(db_factory)

    response = client.get(f"/api/knowledge/archive/{item_id}/download")

    assert response.status_code == 404


def test_archive_reuse_skips_archive_video_for_existing_file(
    client, ready_archive, monkeypatch
):
    item_id, _payload, _old_access = ready_archive
    archive_video = Mock()
    monkeypatch.setattr("app.services.media_archive_service.archive_video", archive_video)

    response = client.post(f"/api/knowledge/archive/{item_id}?reuse=true")

    assert response.status_code == 200
    assert response.json() == {"success": True, "status": "ready"}
    archive_video.assert_not_called()


def test_cleanup_keeps_archive_record_when_file_is_in_use(db_factory, ready_archive, monkeypatch):
    from pathlib import Path

    from app.services.media_archive_service import archived_video_path, delete_asset, evict_lru

    item_id, payload, _old_access = ready_archive
    path = archived_video_path(item_id)
    assert path is not None
    original_unlink = Path.unlink

    def unlink(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("file in use")
        return original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert evict_lru(target_bytes=0) == {"deleted": 0, "freed_bytes": 0}
    assert delete_asset(item_id) is False
    assert path.read_bytes() == payload
    with db_factory() as db:
        asset = db.query(MediaAsset).filter_by(content_item_id=item_id, kind="video").one()
        assert asset.status == "ready"


def test_archive_failed_status_is_not_success(client, db_factory, monkeypatch):
    item_id = _seed(db_factory)
    monkeypatch.setattr(
        "app.services.media_archive_service.archive_video",
        lambda *a, **k: {"status": "failed", "path": "", "bytes": 0, "height": None, "error": "超限"},
    )
    response = client.post(f"/api/knowledge/archive/{item_id}")
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["error"] == "超限"


def test_cleanup_and_delete_routes_delegate(client, monkeypatch):
    monkeypatch.setattr(
        "app.services.media_archive_service.evict_lru",
        lambda target_bytes=None: {"deleted": 3, "freed_bytes": 4096},
    )
    monkeypatch.setattr("app.services.media_archive_service.delete_asset", lambda cid, kind="video": True)

    cleanup = client.post("/api/knowledge/archive/cleanup")
    assert cleanup.status_code == 200
    assert cleanup.json()["deleted"] == 3

    removed = client.delete("/api/knowledge/archive/1")
    assert removed.status_code == 200
    assert removed.json()["success"] is True
