"""YouTube 登录采集器（``youtube_collector``）的契约测试。

锁定的性质：

1. **只有 SAPISID 家族才算会话**。``LOGIN_INFO`` / ``VISITOR_INFO1_LIVE`` 在未登录时
   也存在，用它们判断会得出"永远已登录"——这是最典型的静默错误。
2. 过期 cookie 不算会话（``expires`` 为 -1/0 的会话 cookie 例外）。
3. 导出的 cookie **只含 Google 域**，且拒绝含制表符/换行的值（防 cookiefile 注入）。
4. Netscape cookiefile 的字段顺序与 TRUE/FALSE 语义必须能被 yt-dlp 直接吃掉。
5. 浏览器流程只在"检测到会话"后才落盘；失败/超时/取消都不写凭证。
6. 退出登录会删掉凭证**和**专用浏览器目录，但绝不删除不属于我们的目录。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import youtube_collector as module
from app.services.youtube_collector import (
    YoutubeCollector,
    build_netscape_cookies,
    exportable_cookies,
    has_youtube_session,
    materialize_cookiefile,
)

SESSION_COOKIE = {
    "domain": ".google.com", "name": "SAPISID", "value": "abc123",
    "path": "/", "expires": 4102444800, "secure": True, "httpOnly": False,
}
TRACKING_COOKIE = {
    "domain": ".youtube.com", "name": "VISITOR_INFO1_LIVE", "value": "visitor",
    "path": "/", "expires": 4102444800, "secure": True,
}


def _cookie(name: str, *, expires=4102444800, domain=".youtube.com", value="v") -> dict:
    return {"domain": domain, "name": name, "value": value, "path": "/",
            "expires": expires, "secure": True, "httpOnly": True}


@pytest.fixture
def collector(tmp_path, monkeypatch) -> YoutubeCollector:
    state = tmp_path / "youtube_state.json"
    profile_dir = tmp_path / "youtube_user_data"
    monkeypatch.setattr(settings, "youtube_state_path", str(state))
    monkeypatch.setattr(settings, "youtube_user_data_dir", str(profile_dir))
    monkeypatch.setattr(settings, "youtube_login_timeout_seconds", 5.0)
    return YoutubeCollector()


# --------------------------------------------------------------------------
# 1. 会话判定
# --------------------------------------------------------------------------

def test_tracking_cookies_are_not_a_session():
    assert has_youtube_session([TRACKING_COOKIE]) is False
    assert has_youtube_session([]) is False
    assert has_youtube_session(None) is False


def test_sapisid_family_counts_as_a_session():
    for name in ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"):
        assert has_youtube_session([_cookie(name)]) is True, name


def test_expired_session_cookie_is_not_a_session():
    now = 1_700_000_000
    assert has_youtube_session([_cookie("SAPISID", expires=now - 10)], now=now) is False
    # 会话 cookie（-1/0）不按时间过期
    assert has_youtube_session([_cookie("SAPISID", expires=-1)], now=now) is True
    assert has_youtube_session([_cookie("SAPISID", expires=0)], now=now) is True


# --------------------------------------------------------------------------
# 2. 导出与 cookiefile
# --------------------------------------------------------------------------

def test_export_keeps_only_google_domains():
    foreign = _cookie("SAPISID", domain=".example.com")
    kept = exportable_cookies([SESSION_COOKIE, TRACKING_COOKIE, foreign, "not-a-dict"])
    assert {c["name"] for c in kept} == {"SAPISID", "VISITOR_INFO1_LIVE"}
    assert all("example.com" not in c["domain"] for c in kept)


def test_export_rejects_values_that_would_break_the_cookiefile():
    evil = _cookie("SAPISID", value="ok\t.evil.com\tTRUE\t/\tFALSE\t0\tx\ty")
    assert exportable_cookies([evil]) == []


def test_netscape_cookiefile_is_tab_separated_and_ytdlp_compatible():
    text = build_netscape_cookies([SESSION_COOKIE, TRACKING_COOKIE])
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert text.startswith("# Netscape HTTP Cookie File")
    assert len(lines) == 2
    fields = lines[0].split("\t")
    assert len(fields) == 7
    assert fields[0] == ".google.com"
    assert fields[1] == "TRUE"          # 前导点 = 含子域
    assert fields[2] == "/"
    assert fields[3] == "TRUE"          # secure
    assert fields[4] == "4102444800"
    assert fields[5] == "SAPISID"


def test_materialize_cookiefile_requires_a_live_session(collector):
    destination = Path(settings.youtube_state_path).with_name("cookies.txt")
    assert materialize_cookiefile(destination) is None
    assert not destination.exists()

    module.write_json(Path(settings.youtube_state_path), {"cookies": [SESSION_COOKIE]})
    written = materialize_cookiefile(destination)
    assert written == destination
    assert "SAPISID" in destination.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 3. 浏览器流程（全部替身，不启动 Chromium）
# --------------------------------------------------------------------------

class _FakePage:
    def __init__(self, *, abort_first_goto: bool = False) -> None:
        self.urls: list[str] = []
        self.fronted = False
        self.url = "about:blank"
        self.closed = False
        #: 模拟 "Page.goto: net::ERR_ABORTED; maybe frame was detached?"
        self.abort_first_goto = abort_first_goto
        self.goto_attempts = 0

    def goto(self, url, timeout=None, wait_until=None):  # noqa: ARG002 - 替身
        from playwright.sync_api import Error as PlaywrightError

        self.goto_attempts += 1
        if self.abort_first_goto and self.goto_attempts == 1:
            # 真实故障的形态：导航被重定向接管，但页面其实已经落到目标域名
            self.url = "https://accounts.google.com/v3/signin/identifier"
            raise PlaywrightError("Page.goto: net::ERR_ABORTED; maybe frame was detached?")
        self.urls.append(url)
        self.url = url

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def evaluate(self, script):  # noqa: ARG002 - 替身
        return {"nickname": "测试频道", "avatar_url": "https://yt3.ggpht.com/a.png"}

    def bring_to_front(self):
        self.fronted = True


class _FakeContext:
    def __init__(self, cookies):
        self._cookies = cookies
        self.page = _FakePage()
        self.pages = [self.page]
        self.closed = False

    def cookies(self):
        return self._cookies

    def new_page(self):
        self.page = _FakePage()
        self.pages.append(self.page)
        return self.page

    def close(self):
        self.closed = True


class _FakePlaywright:
    def __init__(self, context):
        self._context = context
        self.chromium = SimpleNamespace(launch_persistent_context=lambda **_: self._context)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install_browser(monkeypatch, context):
    import playwright.sync_api as sync_api

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: _FakePlaywright(context))


def test_login_persists_only_after_a_session_appears(collector, monkeypatch):
    context = _FakeContext([TRACKING_COOKIE])
    _install_browser(monkeypatch, context)
    # 第 2 次轮询才出现会话：证明"先打开登录页、后检测"的顺序
    original = context.cookies
    calls = {"n": 0}

    def cookies():
        calls["n"] += 1
        return [TRACKING_COOKIE, SESSION_COOKIE] if calls["n"] >= 2 else [TRACKING_COOKIE]

    context.cookies = cookies

    ok, message = collector.start_login()
    assert ok and message
    assert collector.wait_for_login_retirement(timeout=10)
    assert collector.get_status()["status"] == "logged_in"
    assert collector.get_profile()["nickname"] == "测试频道"
    saved = module.read_json(Path(settings.youtube_state_path))
    assert {c["name"] for c in saved["cookies"]} == {"SAPISID", "VISITOR_INFO1_LIVE"}
    # 登录页先打开，随后进首页读取资料/导出 cookie
    assert context.page.urls[0].startswith("https://accounts.google.com/")
    assert context.page.urls[-1] == "https://www.youtube.com/"
    assert context.closed is True
    assert original is not None


def test_login_failure_never_writes_credentials(collector, monkeypatch):
    """启动失败必须落到 ``failed``，且不留下任何凭证。

    这里替换的是整个 ``sync_playwright``，而不是让真实驱动启动后再抛错——
    后者会在测试进程里留下半开的 Playwright 连接（Task was destroyed 噪音），
    测试应当只验证我们的状态机，不验证第三方驱动的退出顺序。
    """

    class _BrokenPlaywright:
        def __init__(self):
            self.chromium = SimpleNamespace(
                launch_persistent_context=lambda **_: (_ for _ in ()).throw(
                    RuntimeError("chromium crashed")
                )
            )

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    import playwright.sync_api as sync_api

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: _BrokenPlaywright())
    ok, _ = collector.start_login()
    assert ok
    assert collector.wait_for_login_retirement(timeout=10)
    assert collector.get_status()["status"] == "failed"
    assert not Path(settings.youtube_state_path).exists()


def test_login_timeout_marks_expired_and_writes_nothing(collector, monkeypatch):
    context = _FakeContext([TRACKING_COOKIE])
    _install_browser(monkeypatch, context)
    monkeypatch.setattr(settings, "youtube_login_timeout_seconds", 0.01)

    collector.start_login()
    assert collector.wait_for_login_retirement(timeout=10)
    assert collector.get_status()["status"] == "expired"
    assert not Path(settings.youtube_state_path).exists()


def test_cancel_login_returns_to_idle(collector, monkeypatch):
    import threading

    gate = threading.Event()
    context = _FakeContext([TRACKING_COOKIE])
    original = context.cookies

    def blocking_cookies():
        gate.wait(5)
        return original()

    context.cookies = blocking_cookies
    _install_browser(monkeypatch, context)

    collector.start_login()
    ok, _ = collector.cancel_login()
    assert ok
    gate.set()
    assert collector.wait_for_login_retirement(timeout=10)
    assert collector.get_status()["status"] == "idle"
    assert not Path(settings.youtube_state_path).exists()


# --------------------------------------------------------------------------
# 4. 退出登录与目录所有权
# --------------------------------------------------------------------------

def test_logout_removes_state_and_its_own_browser_directory(collector):
    module.write_json(Path(settings.youtube_state_path), {"cookies": [SESSION_COOKIE]})
    profile_dir = Path(settings.youtube_user_data_dir)
    profile_dir.mkdir(parents=True)
    (profile_dir / "Cookies").write_bytes(b"x")

    ok, _ = collector.logout()
    assert ok
    assert not Path(settings.youtube_state_path).exists()
    assert not profile_dir.exists()
    assert collector.get_status()["status"] == "idle"


def test_logout_refuses_to_delete_a_directory_it_does_not_own(tmp_path, monkeypatch):
    foreign = tmp_path / "someone_else"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(settings, "youtube_state_path", str(tmp_path / "state.json"))
    monkeypatch.setattr(settings, "youtube_user_data_dir", str(foreign))
    fresh = YoutubeCollector()
    # 指向自己配置的目录时才算"我们自己的"
    assert module._profile_dir_is_owned(foreign) is True

    monkeypatch.setattr(settings, "youtube_user_data_dir", str(tmp_path / "other"))
    assert module._profile_dir_is_owned(foreign) is False
    fresh.logout()
    assert foreign.exists() and (foreign / "keep.txt").exists()


# --------------------------------------------------------------------------
# 5. 登录页导航：ERR_ABORTED 不能把整次登录判死（真实故障回归）
# --------------------------------------------------------------------------
def test_goto_tolerates_err_aborted_when_page_already_on_google(collector):
    from playwright.sync_api import Error as PlaywrightError

    class _RedirectedPage(_FakePage):
        def goto(self, url, timeout=None, wait_until=None):  # noqa: ARG002
            self.url = "https://accounts.google.com/v3/signin/identifier"
            raise PlaywrightError("Page.goto: net::ERR_ABORTED; maybe frame was detached?")

    collector._goto_tolerating_redirect(_RedirectedPage(), "https://accounts.google.com/ServiceLogin")


def test_goto_reraises_other_navigation_errors(collector):
    from playwright.sync_api import Error as PlaywrightError

    class _BrokenPage(_FakePage):
        def goto(self, url, timeout=None, wait_until=None):  # noqa: ARG002
            self.url = "about:blank"
            raise PlaywrightError("net::ERR_NAME_NOT_RESOLVED")

    with pytest.raises(PlaywrightError):
        collector._goto_tolerating_redirect(_BrokenPage(), "https://accounts.google.com/")


def test_open_login_page_falls_back_to_a_fresh_tab(collector):
    """初始 about:blank 页失效时换新标签页——ERR_ABORTED 的真实成因之一。"""
    from playwright.sync_api import Error as PlaywrightError

    class _DeadFirstPage(_FakePage):
        def goto(self, url, timeout=None, wait_until=None):  # noqa: ARG002
            raise PlaywrightError("Page.goto: net::ERR_ABORTED; maybe frame was detached?")

    context = _FakeContext([TRACKING_COOKIE])
    dead = _DeadFirstPage()
    context.pages = [dead]
    context.page = dead

    page = collector._open_login_page(context)

    assert page is not dead
    assert dead.closed is True, "失效的标签页应当被关掉"
    assert page.urls and page.urls[0].startswith("https://accounts.google.com/")


def test_login_worker_survives_an_aborted_first_navigation(collector, monkeypatch):
    """端到端：首个导航 ERR_ABORTED 时，登录流程仍然能走到 logged_in。"""
    context = _FakeContext([SESSION_COOKIE])
    first = _FakePage(abort_first_goto=True)
    context.pages = [first]
    context.page = first
    _install_browser(monkeypatch, context)

    # 首轮就检测到会话：直接进入落盘分支
    collector.start_login()
    assert collector.wait_for_login_retirement(timeout=10)
    assert collector.get_status()["status"] == "logged_in"
    # Windows 上凭证是 DPAPI 密文（`youtube_state.json.dpapi`），所以用 read_json
    # 判断"有没有真的落盘"，而不是直接看明文文件名。
    assert module.read_json(Path(settings.youtube_state_path)) is not None


@pytest.mark.parametrize("detail,expected", [
    ("browserType.launch: ProcessSingleton lock", "被另一个窗口占用"),
    ("Executable doesn't exist at ...; run playwright install", "Chromium 组件"),
    ("Page.goto: net::ERR_ABORTED", "ERR_ABORTED"),
])
def test_failure_messages_are_actionable(collector, detail, expected):
    assert expected in collector._login_failure_message(RuntimeError(detail))


def test_launch_context_drops_the_automation_fingerprint(collector, monkeypatch):
    """Google 会因 `navigator.webdriver` 中断登录导航（表现为 ERR_ABORTED）。

    这条断言锁住"启动参数里必须去掉自动化指纹"，防止有人为了省事把它删掉——
    删掉之后的表现是登录页偶发加载失败，很难和网络问题区分。
    """
    captured: dict = {}

    class _Chromium:
        def launch_persistent_context(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace()

    collector._launch_context(SimpleNamespace(chromium=_Chromium()))

    assert captured["ignore_default_args"] == ["--enable-automation"]
    assert "--disable-blink-features=AutomationControlled" in captured["args"]
    assert captured["headless"] is False
