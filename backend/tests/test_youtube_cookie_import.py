"""YouTube 登录态导入（cookies.txt）的回归测试。

这条路存在的理由：Google 没有给第三方应用的扫码/授权接口，而 Windows 上
Chrome/Edge 的 cookie 被 App-Bound Encryption 加密，`--cookies-from-browser`
会直接失败（yt-dlp #10927 / #15401）。用户自己导出的 cookies.txt 是唯一
"所有浏览器都能用、又不用重新输密码"的通道。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import youtube_collector as module
from app.services.youtube_collector import (
    YoutubeCollector,
    parse_netscape_cookies,
)

CLIENT_HEADERS = {"X-Akasha-Client": "1"}
FUTURE = 4102444800

VALID_TXT = f"""# Netscape HTTP Cookie File
.google.com\tTRUE\t/\tTRUE\t{FUTURE}\tSAPISID\tabc123
#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{FUTURE}\tSID\tsid456
.youtube.com\tTRUE\t/\tFALSE\t0\tPREF\tpref
.example.com\tFALSE\t/\tFALSE\t0\tsessionid\tnope
"""


@pytest.fixture
def collector(tmp_path, monkeypatch) -> YoutubeCollector:
    monkeypatch.setattr(settings, "youtube_state_path", str(tmp_path / "youtube_state.json"))
    monkeypatch.setattr(settings, "youtube_user_data_dir", str(tmp_path / "youtube_user_data"))
    return YoutubeCollector()


# --------------------------------------------------------------------------
# 1. 解析：格式兼容性
# --------------------------------------------------------------------------
def test_parse_keeps_only_google_cookies_and_handles_httponly_prefix():
    cookies, skipped = parse_netscape_cookies(VALID_TXT)
    assert {c["name"] for c in cookies} == {"SAPISID", "SID", "PREF"}
    assert skipped == 1, "非 Google 域应当被跳过并计数"
    by_name = {c["name"]: c for c in cookies}
    assert by_name["SID"]["httpOnly"] is True, "#HttpOnly_ 不是注释，必须保留"
    assert by_name["PREF"]["expires"] == 0, "0 表示会话 cookie"
    assert by_name["SAPISID"]["secure"] is True


def test_parse_accepts_space_separated_files():
    text = f".google.com TRUE / TRUE {FUTURE} SAPISID abc\n"
    cookies, _ = parse_netscape_cookies(text)
    assert [c["name"] for c in cookies] == ["SAPISID"]


def test_parse_counts_malformed_lines():
    cookies, skipped = parse_netscape_cookies("garbage line\n\n# 普通注释\n")
    assert cookies == []
    assert skipped == 1


# --------------------------------------------------------------------------
# 2. 导入：只接受真正有会话的文件
# --------------------------------------------------------------------------
def test_import_persists_a_valid_session(collector):
    ok, message = collector.import_cookies(VALID_TXT)
    assert ok is True
    assert collector.get_status()["status"] == "logged_in"
    assert "跳过 1 条" in message

    state = module.read_json(Path(settings.youtube_state_path))
    assert {c["name"] for c in state["cookies"]} == {"SAPISID", "SID", "PREF"}
    assert state["source"] == "cookies.txt"


def test_import_rejects_a_file_without_a_google_session(collector):
    text = f".example.com\tFALSE\t/\tFALSE\t0\tsessionid\tx\n"
    ok, message = collector.import_cookies(text)
    assert ok is False
    assert "没有 YouTube/Google 的 cookie" in message
    assert collector.get_status()["status"] != "logged_in"


def test_import_rejects_a_file_without_sapisid(collector):
    """有 youtube.com 的 cookie 但没登录（只有访客 cookie）→ 必须拒绝。

    接受它会产生"看起来已登录、实际什么都读不到"的状态，比报错更糟。
    """
    text = f".youtube.com\tTRUE\t/\tTRUE\t{FUTURE}\tVISITOR_INFO1_LIVE\tvisitor\n"
    ok, message = collector.import_cookies(text)
    assert ok is False
    assert "SAPISID" in message


def test_import_rejects_an_expired_session(collector):
    text = ".google.com\tTRUE\t/\tTRUE\t1000000000\tSAPISID\tabc\n"
    ok, _ = collector.import_cookies(text)
    assert ok is False


def test_import_rejects_empty_input(collector):
    assert collector.import_cookies("")[0] is False
    assert collector.import_cookies("# Netscape HTTP Cookie File\n")[0] is False


# --------------------------------------------------------------------------
# 3. 路由
# --------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "youtube_state_path", str(tmp_path / "state.json"))
    monkeypatch.setattr(settings, "youtube_user_data_dir", str(tmp_path / "profile"))
    # 路由用的是模块级单例：把它的路径也指到临时目录，避免写到真实存储
    monkeypatch.setattr(module.youtube_collector, "_state_path", Path(tmp_path / "state.json"))
    monkeypatch.setattr(module.youtube_collector, "_profile_path", Path(tmp_path / "profile.json"))
    with TestClient(app, headers=CLIENT_HEADERS) as instance:
        yield instance


def test_route_imports_cookies_text(client):
    response = client.post(
        "/api/auth/youtube/import-cookies",
        content=VALID_TXT.encode("utf-8"),
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["status"] == "logged_in"


def test_route_rejects_empty_and_oversize_bodies(client):
    empty = client.post("/api/auth/youtube/import-cookies", content=b"")
    assert empty.status_code == 200
    assert empty.json()["success"] is False

    oversize = client.post("/api/auth/youtube/import-cookies", content=b"x" * (2 * 1024 * 1024 + 1))
    assert oversize.status_code == 200
    assert oversize.json()["success"] is False
    assert "2 MB" in oversize.json()["message"]
