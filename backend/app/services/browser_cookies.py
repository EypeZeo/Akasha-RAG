"""从本机浏览器读取 YouTube 登录态（best-effort）。

为什么是"尽力而为"而不是"一定能用"
----------------------------------
在 Windows 上读取浏览器 cookie 有三个不同的失败面，**必须分别告诉用户**，
否则所有失败都会变成同一句"读取失败"：

============================  ==============================================
现象                          真实原因与处置
============================  ==============================================
``Could not copy ...``        浏览器正在运行、SQLite 文件被锁。**完全退出浏览器**
                              再试可能成功（yt-dlp #7271）
``Failed to decrypt with      Chrome/Edge 的 App-Bound Encryption：cookie 用只在
DPAPI``                       浏览器进程内可解的密钥加密，外部工具读不到
                              （yt-dlp #10927 / #15401）。**换 Firefox 或导入
                              cookies.txt**，重试没有意义
``could not find ...``        该浏览器没装，或配置文件在非默认位置
============================  ==============================================

实测（本机，yt-dlp 2026.08.19）：chrome=文件锁、edge=ABE 失败、firefox=未安装。
所以这个功能的定位是"能读就读，读不到就说清楚为什么"，而不是"替代 cookies.txt"。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 目标只读 Google/YouTube 的 cookie；其它站的凭证一条都不碰。
_GOOGLE_SUFFIXES = ("youtube.com", "google.com", "googlevideo.com", "googleusercontent.com")

#: 浏览器 id → 展示名 + 常见的「是否安装」探测路径（仅用于给用户做状态展示）。
_BROWSERS: dict[str, dict[str, Any]] = {
    "chrome": {
        "label": "Chrome",
        "paths": [Path.home() / "AppData/Local/Google/Chrome/User Data"],
    },
    "edge": {
        "label": "Edge",
        "paths": [Path.home() / "AppData/Local/Microsoft/Edge/User Data"],
    },
    "firefox": {
        "label": "Firefox",
        "paths": [Path.home() / "AppData/Roaming/Mozilla/Firefox/Profiles"],
    },
    "brave": {
        "label": "Brave",
        "paths": [Path.home() / "AppData/Local/BraveSoftware/Brave-Browser/User Data"],
    },
    "chromium": {
        "label": "Chromium",
        "paths": [Path.home() / "AppData/Local/Chromium/User Data"],
    },
    "opera": {
        "label": "Opera",
        "paths": [Path.home() / "AppData/Roaming/Opera Software/Opera Stable"],
    },
    "vivaldi": {
        "label": "Vivaldi",
        "paths": [Path.home() / "AppData/Local/Vivaldi/User Data"],
    },
}

#: 失败分类 → 用户可执行的一句话。
_FAILURE_HINTS = {
    "locked": "浏览器正在运行，cookie 数据库被占用。请完全退出该浏览器后重试。",
    "encrypted": (
        "该浏览器启用了 App-Bound Encryption，外部工具无法解密 cookie。"
        "请改用 Firefox，或用扩展导出 cookies.txt 后导入。"
    ),
    "missing": "没有找到该浏览器的 cookie 数据库（可能未安装或使用了非默认配置目录）。",
    "error": "读取失败。",
}


def supported_browsers() -> list[dict[str, Any]]:
    """列出可尝试的浏览器及其是否安装（只做路径探测，不读任何数据）。"""
    result: list[dict[str, Any]] = []
    for browser_id, meta in _BROWSERS.items():
        installed = any(path.exists() for path in meta["paths"])
        result.append({"id": browser_id, "label": meta["label"], "installed": installed})
    return result


def classify_failure(message: str) -> str:
    """把 yt-dlp 的错误文本归到三类可处置的原因上。"""
    text = (message or "").lower()
    if "could not copy" in text or "database is locked" in text:
        return "locked"
    if "failed to decrypt" in text or "dpapi" in text or "app-bound" in text:
        return "encrypted"
    if "could not find" in text or "no such file" in text:
        return "missing"
    return "error"


def _is_google_domain(domain: str) -> bool:
    normalised = (domain or "").lstrip(".").lower()
    return any(normalised == suffix or normalised.endswith("." + suffix) for suffix in _GOOGLE_SUFFIXES)


def read_browser_cookies(browser: str) -> tuple[list[dict[str, Any]], str | None, str]:
    """读取某个浏览器里 Google 域的 cookie。

    :return: ``(cookies, failure_kind, message)``；成功时 ``failure_kind`` 为 ``None``。
    """
    from yt_dlp import YoutubeDL

    if browser not in _BROWSERS:
        return [], "error", f"不支持的浏览器：{browser}"
    try:
        with YoutubeDL({
            "cookiesfrombrowser": (browser,),
            "quiet": True,
            "no_warnings": True,
            "cachedir": False,
        }) as ydl:
            jar = ydl.cookiejar
            raw = list(jar)
    except Exception as exc:  # DownloadError / CookieLoadError / OSError
        message = str(exc)
        kind = classify_failure(message)
        logger.info("读取 %s 的 cookie 失败（%s）：%s", browser, kind, message[:200])
        return [], kind, _FAILURE_HINTS.get(kind, _FAILURE_HINTS["error"])

    cookies: list[dict[str, Any]] = []
    for cookie in raw:
        domain = getattr(cookie, "domain", "") or ""
        if not _is_google_domain(domain):
            continue
        cookies.append({
            "domain": domain,
            "name": getattr(cookie, "name", "") or "",
            "value": getattr(cookie, "value", "") or "",
            "path": getattr(cookie, "path", "/") or "/",
            "expires": int(getattr(cookie, "expires", 0) or 0),
            "secure": bool(getattr(cookie, "secure", True)),
            "httpOnly": bool(getattr(cookie, "has_nonstandard_attr", lambda _n: False)("HttpOnly")),
        })
    if not cookies:
        return [], "missing", "该浏览器里没有 YouTube/Google 的 cookie，请先在里面登录 YouTube。"
    return cookies, None, ""
