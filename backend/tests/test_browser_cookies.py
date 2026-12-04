"""从本机浏览器读取登录态的契约测试。

关键点不是"能读出来"，而是**三种失败必须被分开**：文件被占用（退出浏览器可解）、
App-Bound Encryption（重试无用）、浏览器没装（换一个）。把它们混成一句"读取失败"，
用户就会在一条注定失败的路上反复点。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import browser_cookies as module
from app.services import youtube_collector as collector_module

CLIENT_HEADERS = {"X-Akasha-Client": "1"}
FUTURE = 4102444800


# --------------------------------------------------------------------------
# 1. 失败分类
# --------------------------------------------------------------------------
@pytest.mark.parametrize("message,expected", [
    ("ERROR: Could not copy Chrome cookie database.", "locked"),
    ("database is locked", "locked"),
    ("ERROR: Failed to decrypt with DPAPI.", "encrypted"),
    ("App-Bound encryption key unavailable", "encrypted"),
    ("ERROR: could not find firefox cookies database in ...", "missing"),
    ("something unexpected", "error"),
])
def test_failure_classification(message, expected):
    assert module.classify_failure(message) == expected


def test_hint_for_locked_tells_the_user_to_close_the_browser():
    assert "完全退出" in module._FAILURE_HINTS["locked"]
    assert "cookies.txt" in module._FAILURE_HINTS["encrypted"], (
        "ABE 失败的唯一出路是换 Firefox 或导入 cookies.txt，提示必须说清楚"
    )


# --------------------------------------------------------------------------
# 2. 读取
# --------------------------------------------------------------------------
class _FakeJar(list):
    pass


class _FakeYDL:
    def __init__(self, jar=None, error: Exception | None = None):
        self._jar = jar or []
        self._error = error

    def __enter__(self):
        if self._error is not None:
            raise self._error
        return self

    def __exit__(self, *exc):
        return False

    @property
    def cookiejar(self):
        return self._jar


def _cookie(domain: str, name: str, value: str = "v") -> SimpleNamespace:
    return SimpleNamespace(domain=domain, name=name, value=value, path="/",
                           expires=FUTURE, secure=True,
                           has_nonstandard_attr=lambda attr: attr == "HttpOnly")


def _patch_ydl(monkeypatch, jar=None, error=None):
    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: _FakeYDL(jar, error))


def test_read_keeps_only_google_cookies(monkeypatch):
    _patch_ydl(monkeypatch, jar=_FakeJar([
        _cookie(".google.com", "SAPISID"),
        _cookie(".youtube.com", "SID"),
        _cookie(".example.com", "sessionid"),
    ]))
    cookies, failure, message = module.read_browser_cookies("chrome")
    assert failure is None and message == ""
    assert {c["name"] for c in cookies} == {"SAPISID", "SID"}
    assert cookies[0]["httpOnly"] is True


def test_read_reports_locked_database(monkeypatch):
    _patch_ydl(monkeypatch, error=RuntimeError("ERROR: Could not copy Chrome cookie database."))
    cookies, failure, message = module.read_browser_cookies("chrome")
    assert cookies == [] and failure == "locked"
    assert "退出" in message


def test_read_reports_app_bound_encryption(monkeypatch):
    _patch_ydl(monkeypatch, error=RuntimeError("ERROR: Failed to decrypt with DPAPI."))
    _, failure, message = module.read_browser_cookies("edge")
    assert failure == "encrypted"
    assert "cookies.txt" in message


def test_read_reports_missing_browser(monkeypatch):
    _patch_ydl(monkeypatch, error=RuntimeError("ERROR: could not find firefox cookies database in ..."))
    _, failure, message = module.read_browser_cookies("firefox")
    assert failure == "missing"
    assert "未安装" in message


def test_read_without_google_cookies_is_reported_as_missing(monkeypatch):
    _patch_ydl(monkeypatch, jar=_FakeJar([_cookie(".example.com", "sessionid")]))
    _, failure, message = module.read_browser_cookies("chrome")
    assert failure == "missing"
    assert "登录 YouTube" in message


def test_unknown_browser_is_rejected():
    _, failure, message = module.read_browser_cookies("netscape")
    assert failure == "error" and "不支持" in message


def test_supported_browsers_reports_installed_flag():
    browsers = module.supported_browsers()
    assert {b["id"] for b in browsers} >= {"chrome", "edge", "firefox"}
    assert all(isinstance(b["installed"], bool) for b in browsers)


# --------------------------------------------------------------------------
# 3. 采集器与路由
# --------------------------------------------------------------------------
@pytest.fixture
def collector(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "youtube_state_path", str(tmp_path / "state.json"))
    monkeypatch.setattr(settings, "youtube_user_data_dir", str(tmp_path / "profile"))
    return collector_module.YoutubeCollector()


def test_import_from_browser_persists_session(collector, monkeypatch):
    monkeypatch.setattr(
        module, "read_browser_cookies",
        lambda browser: ([
            {"domain": ".google.com", "name": "SAPISID", "value": "abc",
             "path": "/", "expires": FUTURE, "secure": True, "httpOnly": False},
        ], None, ""),
    )
    ok, message = collector.import_from_browser("firefox")
    assert ok is True
    assert "browser:firefox" in message
    assert collector.get_status()["status"] == "logged_in"


def test_import_from_browser_surfaces_the_failure_reason(collector, monkeypatch):
    monkeypatch.setattr(
        module, "read_browser_cookies",
        lambda browser: ([], "encrypted", "该浏览器启用了 App-Bound Encryption……"),
    )
    ok, message = collector.import_from_browser("edge")
    assert ok is False
    assert "App-Bound" in message


def test_routes_list_browsers_and_import(monkeypatch):
    monkeypatch.setattr(settings, "youtube_state_path", str(Path("unused.json")))
    with TestClient(app, headers=CLIENT_HEADERS) as client:
        listing = client.get("/api/auth/youtube/browser-cookies")
        assert listing.status_code == 200
        body = listing.json()
        assert body["success"] is True
        assert any(b["id"] == "chrome" for b in body["browsers"])

        monkeypatch.setattr(
            "app.api.routes.auth.youtube_collector.import_from_browser",
            lambda browser: (True, f"已从 browser:{browser} 导入 YouTube 登录态"),
        )
        imported = client.post("/api/auth/youtube/browser-cookies/import?browser=firefox")
        assert imported.status_code == 200
        assert imported.json()["success"] is True
        assert "firefox" in imported.json()["message"]
