"""
认证路由模块

提供多平台 (Douyin, Bilibili, Zhihu) 登录、登录状态查询、退出登录等认证接口。
"""
import logging

from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.core.external_urls import safe_platform_image_url
from app.db.session import get_db
from app.services.account_state import record_account_state
from app.services.bilibili.client import bilibili_client
from app.services.douyin_collector import collector
from app.services.youtube_collector import youtube_collector
from app.services.zhihu_collector import zhihu_collector

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["认证"])


def _display_profile(platform: str, row, nickname: str, avatar_url: str) -> tuple[str, str]:
    """Use fresh provider data when available, otherwise keep safe local cache."""
    display_avatar = avatar_url or (row.avatar_url if row else "")
    return nickname or (row.nickname if row else ""), safe_platform_image_url(platform, display_avatar)


# ==================================================================
# 统一平台状态概览
# ==================================================================

@router.get("/platforms")
async def list_platforms_status(db: Session = Depends(get_db)):
    """获取所有支持平台的登录鉴权状态汇总"""
    dy_status, dy_msg = collector.get_status()
    bili_status = await bilibili_client.get_auth_status()
    dy_profile = collector.get_profile()
    is_dy_logged = dy_status in ("logged_in", "syncing")
    if is_dy_logged:
        from app.services.worker import worker
        worker.unblock_platform("douyin")
    dy_account = record_account_state(
        db, "douyin", active=is_dy_logged,
        auth_state_ref="playwright_user_data/state.json",
        nickname=dy_profile.get("nickname", ""),
        avatar_url=dy_profile.get("avatar_url", ""),
    )
    # Do not turn a transient validation/network failure into a durable logout.
    if bili_status.is_logged_in or bili_status.error_message in {"", "未登录"}:
        bili_account = record_account_state(
            db, "bilibili", active=bili_status.is_logged_in,
            auth_state_ref="bilibili_state.json",
            nickname=bili_status.nickname,
            avatar_url=bili_status.avatar_url,
        )
    else:
        bili_account = None
    dy_nickname, dy_avatar = _display_profile(
        "douyin", dy_account, dy_profile.get("nickname", ""), dy_profile.get("avatar_url", "")
    )
    bili_nickname, bili_avatar = _display_profile(
        "bilibili", bili_account, bili_status.nickname, bili_status.avatar_url
    )
    zhihu_status = zhihu_collector.get_status()
    is_zhihu_logged = zhihu_status["status"] in ("logged_in", "syncing")
    if is_zhihu_logged:
        from app.services.worker import worker
        worker.unblock_platform("zhihu")
    zhihu_account = record_account_state(
        db, "zhihu", active=is_zhihu_logged,
        auth_state_ref="zhihu_state.json",
        nickname=zhihu_status.get("nickname", ""),
        avatar_url=zhihu_status.get("avatar_url", ""),
    )
    zhihu_nickname, zhihu_avatar = _display_profile(
        "zhihu", zhihu_account, zhihu_status.get("nickname", ""), zhihu_status.get("avatar_url", "")
    )

    # YouTube 的"登录"是浏览器里由人完成的 Google 登录，不是扫码；
    # 这里只读采集器状态，绝不在这里启动浏览器。
    youtube_status = youtube_collector.get_status()
    is_youtube_logged = youtube_status["status"] == "logged_in"
    if is_youtube_logged:
        from app.services.worker import worker
        worker.unblock_platform("youtube")
    youtube_account = record_account_state(
        db, "youtube", active=is_youtube_logged,
        auth_state_ref="youtube_state.json",
        nickname=youtube_status.get("nickname", ""),
        avatar_url=youtube_status.get("avatar_url", ""),
    )
    youtube_nickname, youtube_avatar = _display_profile(
        "youtube", youtube_account,
        youtube_status.get("nickname", ""), youtube_status.get("avatar_url", "")
    )

    return {
        "success": True,
        "platforms": [
            {
                "platform": "douyin",
                "name": "抖音",
                "is_logged_in": is_dy_logged,
                "status": dy_status,
                "nickname": dy_nickname,
                "avatar_url": dy_avatar,
                "message": dy_msg,
                "sync_diagnostic": collector.get_sync_diagnostic(),
            },
            {
                "platform": "bilibili",
                "name": "哔哩哔哩",
                "is_logged_in": bili_status.is_logged_in,
                "status": "logged_in" if bili_status.is_logged_in else "idle",
                "account_id": bili_status.account_id,
                "nickname": bili_nickname,
                "avatar_url": bili_avatar,
                "message": bili_status.error_message,
            },
            {
                "platform": "zhihu",
                "name": "知乎",
                "is_logged_in": is_zhihu_logged,
                "status": zhihu_status.get("status", "idle"),
                "nickname": zhihu_nickname,
                "avatar_url": zhihu_avatar,
                "message": zhihu_status.get("message", ""),
            },
            {
                "platform": "youtube",
                "name": "YouTube",
                "is_logged_in": youtube_status["status"] == "logged_in",
                "status": youtube_status["status"],
                "nickname": youtube_nickname,
                "avatar_url": youtube_avatar,
                "message": youtube_status.get("message", ""),
            },
        ],
    }


# ==================================================================
# 抖音相关接口 (保持原有 /api/auth/douyin/* 完全一致)
# ==================================================================

@router.post("/douyin/login/start")
async def douyin_login_start():
    """
    启动抖音扫码登录

    后台启动 Playwright 浏览器打开抖音登录页，
    用户扫码后自动检测并保存登录态。
    """
    success, message = collector.start_login()
    return {
        "success": success,
        "message": message,
        "status": collector.status,
    }


@router.post("/douyin/qrcode/generate")
async def douyin_qrcode_generate():
    """
    启动抖音登录会话并获取内嵌渲染的 Base64 登录二维码
    """
    if not await collector.wait_for_login_retirement():
        return {"success": False, "message": "上一次登录正在结束或已取消，请重试"}
    started, message = collector.start_login()
    if not started:
        return {
            "success": False,
            "data": {"qrcode_image_base64": "", "status": collector.status, "expires_in": 120},
            "message": message,
        }
    qr_b64 = await collector.wait_for_qrcode(timeout=30.0)
    return {
        "success": bool(qr_b64),
        "data": {
            "qrcode_image_base64": qr_b64 or "",
            "status": collector.status,
            "expires_in": 120,
        },
        "message": collector.message,
    }


@router.post("/douyin/qrcode/refresh")
async def douyin_qrcode_refresh():
    """
    刷新抖音登录二维码
    """
    qr_b64 = collector.refresh_qrcode()
    if not qr_b64 and collector.status == "pending":
        # The browser belongs to the login worker. Wait asynchronously for its
        # refreshed image instead of touching sync Playwright on the API loop.
        qr_b64 = await collector.wait_for_qrcode(timeout=30.0)
    return {
        "success": bool(qr_b64),
        "data": {
            "qrcode_image_base64": qr_b64 or "",
            "status": collector.status,
        },
        "message": "二维码已刷新" if qr_b64 else "刷新失败，请稍候重试",
    }


@router.post("/douyin/window/show")
async def douyin_window_show():
    """
    将后台隐形/最小化的浏览器窗口恢复至桌面，便于用户完成滑块验证等交互
    """
    ok = collector.show_browser_window()
    return {
        "success": ok,
        "message": "已恢复显示浏览器窗口" if ok else "未找到可恢复的浏览器窗口",
    }


@router.get("/douyin/login/status")
async def douyin_login_status():
    """查询抖音登录状态，附带最新二维码 Base64（如就绪）"""
    status, message = collector.get_status()
    return {
        "status": status,
        "message": message,
        "qrcode_image_base64": collector.get_qrcode() or "",
        "sync_diagnostic": collector.get_sync_diagnostic(),
    }


@router.post("/douyin/login/cancel")
async def douyin_login_cancel():
    """取消正在进行的抖音扫码登录并释放浏览器资源"""
    success, message = collector.cancel_login()
    return {
        "success": success,
        "message": message,
        "status": collector.status,
    }


@router.post("/douyin/logout")
async def douyin_logout(db: Session = Depends(get_db)):
    """立即停止该平台新入库工作并清除本地登录态。"""
    from app.services.worker import worker
    worker.block_platform("douyin")
    success, message = collector.logout()
    record_account_state(db, "douyin", active=False, auth_state_ref="")
    return {
        "success": success,
        "message": message,
        "status": collector.status,
    }


# ==================================================================
# Bilibili 相关接口 (/api/auth/bilibili/*)
# ==================================================================

@router.post("/bilibili/qrcode/generate")
async def bilibili_qrcode_generate():
    """申请 B 站登录二维码及 Base64 渲染图片"""
    try:
        qr = await bilibili_client.generate_qrcode()
        return {
            "success": True,
            "data": {
                "qrcode_key": qr.qrcode_key,
                "qrcode_url": qr.qrcode_url,
                "qrcode_image_base64": qr.qrcode_image_base64,
                "expires_in": qr.expires_in,
            },
        }
    except Exception as exc:
        logger.exception("生成 B站 登录二维码失败")
        return {"success": False, "message": str(exc)}


@router.get("/bilibili/qrcode/poll")
async def bilibili_qrcode_poll(
    qrcode_key: str = Query(..., description="二维码唯一 Key"),
    db: Session = Depends(get_db),
):
    """轮询 B 站二维码扫码登录状态"""
    try:
        result = await bilibili_client.poll_qrcode_status(qrcode_key)
        if result.status == "confirmed":
            from app.services.worker import worker
            worker.unblock_platform("bilibili")
            record_account_state(
                db, "bilibili", active=True, auth_state_ref="bilibili_state.json",
                nickname=result.nickname, avatar_url=result.avatar_url,
            )
        return {
            "success": True,
            "status": result.status,
            "message": result.message,
            "account_id": result.account_id,
            "nickname": result.nickname,
            "avatar_url": safe_platform_image_url("bilibili", result.avatar_url),
        }
    except Exception as exc:
        logger.exception("轮询 B站 二维码状态失败")
        return {"success": False, "status": "error", "message": str(exc)}


@router.get("/bilibili/status")
async def bilibili_status():
    """查询 B 站登录凭据有效状态"""
    try:
        status = await bilibili_client.get_auth_status()
        return {
            "success": True,
            "is_logged_in": status.is_logged_in,
            "account_id": status.account_id,
            "nickname": status.nickname,
            "avatar_url": safe_platform_image_url("bilibili", status.avatar_url),
            "message": status.error_message,
        }
    except Exception as exc:
        return {"success": False, "is_logged_in": False, "message": str(exc)}


@router.post("/bilibili/logout")
async def bilibili_logout(db: Session = Depends(get_db)):
    """立即停止该平台新入库工作并清除本地 Cookie 状态。"""
    try:
        from app.services.worker import worker
        worker.block_platform("bilibili")
        bilibili_client.clear_state()
        record_account_state(db, "bilibili", active=False, auth_state_ref="")
        return {"success": True, "message": "已退出 B站 登录"}
    except Exception as exc:
        return {"success": False, "message": str(exc)}


# ==================================================================
# 知乎相关接口 (/api/auth/zhihu/*)
# ==================================================================

@router.post("/zhihu/login/start")
async def zhihu_login_start():
    """在无头知乎登录页中获取二维码，用户扫码后保存本机登录态。"""
    if not await zhihu_collector.wait_for_login_retirement():
        return {"success": False, "status": "failed", "message": "上一次知乎登录正在结束或已取消，请重试"}
    success, message = zhihu_collector.start_login()
    status = zhihu_collector.get_status()
    return {
        "success": success,
        "message": message,
        "status": status["status"],
        "qrcode_image_base64": status.get("qrcode_image_base64", ""),
    }


@router.get("/zhihu/login/status")
async def zhihu_login_status():
    """查询知乎登录流程状态。"""
    return zhihu_collector.get_status()


@router.post("/zhihu/login/cancel")
async def zhihu_login_cancel():
    """取消正在等待的知乎登录。"""
    success, message = zhihu_collector.cancel_login()
    return {"success": success, "message": message, "status": zhihu_collector.status}


@router.post("/zhihu/logout")
async def zhihu_logout(db: Session = Depends(get_db)):
    """停止知乎相关入库任务并清除本机登录态。"""
    from app.services.worker import worker
    worker.block_platform("zhihu")
    success, message = zhihu_collector.logout()
    record_account_state(db, "zhihu", active=False, auth_state_ref="")
    return {"success": success, "message": message, "status": zhihu_collector.status}


# ==================================================================
# YouTube 接口
# ==================================================================

@router.post("/youtube/login/start")
async def youtube_login_start():
    """打开专用浏览器窗口，由用户本人完成 Google 登录。

    返回 ``pending`` 表示浏览器已打开、正在等待用户操作；本接口**不会**代为
    输入账号密码。
    """
    if not youtube_collector.wait_for_login_retirement():
        return {"success": False, "message": "上一次登录窗口正在关闭，请重试", "status": youtube_collector.status}
    success, message = youtube_collector.start_login()
    return {"success": success, "message": message, "status": youtube_collector.status}


@router.get("/youtube/login/status")
async def youtube_login_status():
    """查询 YouTube 登录状态（浏览器轮询；登录成功后 cookie 立即写盘）。"""
    status = youtube_collector.get_status()
    return {
        "status": status["status"],
        "message": status["message"],
        "nickname": status["nickname"],
        "avatar_url": status["avatar_url"],
    }


@router.post("/youtube/login/cancel")
async def youtube_login_cancel():
    success, message = youtube_collector.cancel_login()
    return {"success": success, "message": message, "status": youtube_collector.status}


@router.post("/youtube/window/show")
async def youtube_window_show():
    """把登录窗口带回前台（用户最小化后找不到时用）。"""
    ok = youtube_collector.show_window()
    return {"success": ok, "message": "已恢复登录窗口" if ok else "未找到可恢复的登录窗口"}


@router.post("/youtube/import-cookies")
async def youtube_import_cookies(request: Request):
    """从用户导出的 ``cookies.txt`` 导入登录态（裸文本 body）。

    这条路是为 Windows 上 Chrome/Edge 的 App-Bound Encryption 准备的：浏览器
    扩展导出的文件不经过那层加密，``yt-dlp --cookies-from-browser`` 会失败而
    这里仍然可用。文件只在本机解析，会话仍然走 DPAPI 落盘。
    """
    limit = 2 * 1024 * 1024
    body = await request.body()
    if not body:
        return {"success": False, "message": "请求体为空，请上传导出的 cookies.txt"}
    if len(body) > limit:
        return {"success": False, "message": "cookies.txt 超过 2 MB，请确认文件是否正确"}
    try:
        text = body.decode("utf-8", errors="replace")
    except Exception:
        return {"success": False, "message": "cookies.txt 不是文本文件"}
    success, message = youtube_collector.import_cookies(text)
    return {"success": success, "message": message, "status": youtube_collector.status}


@router.get("/youtube/browser-cookies")
async def youtube_browser_cookies():
    """列出可尝试的本机浏览器（只做安装探测，不读取任何数据）。"""
    from app.services.browser_cookies import supported_browsers

    return {
        "success": True,
        "browsers": supported_browsers(),
        # 这两类失败是"重试没用"的，提前说清楚，避免用户反复点。
        "hint": (
            "Chrome/Edge 在 Windows 上可能因 App-Bound Encryption 读不到；"
            "浏览器正在运行时也会因数据库被占用而失败。"
        ),
    }


@router.post("/youtube/browser-cookies/import")
async def youtube_browser_cookies_import(browser: str = Query(..., max_length=32)):
    """从本机浏览器导入 YouTube 登录态（best-effort）。"""
    if not youtube_collector.wait_for_login_retirement():
        return {"success": False, "message": "登录窗口正在关闭，请稍后重试"}
    success, message = await run_in_threadpool(youtube_collector.import_from_browser, browser)
    return {"success": success, "message": message, "status": youtube_collector.status}


@router.post("/youtube/logout")
async def youtube_logout(db: Session = Depends(get_db)):
    """退出 YouTube：删除凭证 + 专用浏览器目录，并阻断该平台入库。"""
    from app.services.worker import worker
    worker.block_platform("youtube")
    success, message = youtube_collector.logout()
    record_account_state(db, "youtube", active=False, auth_state_ref="")
    return {"success": success, "message": message, "status": youtube_collector.status}


@router.post("/logout-all")
async def logout_all(db: Session = Depends(get_db)):
    """Clear every supported local session after the explicit UI confirmation."""
    from app.services.worker import worker

    worker.block_platform("douyin")
    worker.block_platform("bilibili")
    worker.block_platform("zhihu")
    worker.block_platform("youtube")
    dy_ok, dy_message = collector.logout()
    try:
        bilibili_client.clear_state()
        bili_ok, bili_message = True, "已退出 B站 登录"
    except Exception as exc:
        bili_ok, bili_message = False, str(exc)
    try:
        zhihu_ok, zhihu_message = zhihu_collector.logout()
    except Exception as exc:
        zhihu_ok, zhihu_message = False, str(exc)
    try:
        youtube_ok, youtube_message = youtube_collector.logout()
    except Exception as exc:
        youtube_ok, youtube_message = False, str(exc)
    record_account_state(db, "douyin", active=False, auth_state_ref="")
    record_account_state(db, "bilibili", active=False, auth_state_ref="")
    record_account_state(db, "zhihu", active=False, auth_state_ref="")
    record_account_state(db, "youtube", active=False, auth_state_ref="")
    return {
        "success": dy_ok and bili_ok and zhihu_ok and youtube_ok,
        "platforms": {
            "douyin": {"success": dy_ok, "message": dy_message},
            "bilibili": {"success": bili_ok, "message": bili_message},
            "zhihu": {"success": zhihu_ok, "message": zhihu_message},
            "youtube": {"success": youtube_ok, "message": youtube_message},
        },
    }
