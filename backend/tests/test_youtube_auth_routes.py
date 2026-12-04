"""YouTube 认证路由的接线测试（不打真实网络、不启动浏览器）。"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client():
    with TestClient(app, headers={"X-Akasha-Client": "1"}) as c:
        yield c


def test_platforms_endpoint_includes_youtube(client):
    resp = client.get("/api/auth/platforms")
    assert resp.status_code == 200
    platforms = {p["platform"]: p for p in resp.json()["platforms"]}
    assert platforms["youtube"]["name"] == "YouTube"
    assert "is_logged_in" in platforms["youtube"]


def test_youtube_login_start_reports_pending(client):
    with patch("app.api.routes.auth.youtube_collector.wait_for_login_retirement", return_value=True), \
         patch("app.api.routes.auth.youtube_collector.start_login",
               return_value=(True, "请在弹出的浏览器窗口中完成 Google 登录")), \
         patch.object(type(app), "openapi", lambda self: {}):
        resp = client.post("/api/auth/youtube/login/start")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert "Google" in body["message"]


def test_youtube_login_status_shape(client):
    with patch("app.api.routes.auth.youtube_collector.get_status", return_value={
        "status": "logged_in", "message": "已登录（凭证有效）",
        "nickname": "测试频道", "avatar_url": "https://yt3.ggpht.com/a.png",
    }):
        resp = client.get("/api/auth/youtube/login/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "logged_in"
    assert body["nickname"] == "测试频道"


def test_youtube_logout_blocks_ingestion_and_clears_state(client):
    from app.services.worker import worker

    worker.unblock_platform("youtube")
    with patch("app.api.routes.auth.youtube_collector.logout", return_value=(True, "已退出 YouTube 登录")):
        resp = client.post("/api/auth/youtube/logout")
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert worker.is_platform_blocked("youtube") is True
    worker.unblock_platform("youtube")


def test_youtube_window_show_reports_missing_window(client):
    with patch("app.api.routes.auth.youtube_collector.show_window", return_value=False):
        resp = client.post("/api/auth/youtube/window/show")
    assert resp.status_code == 200
    assert resp.json()["success"] is False
