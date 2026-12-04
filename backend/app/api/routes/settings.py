"""
设置面板路由模块

管理仅保存在本机的 API 设置：DashScope Key（ASR / Embedding / 视觉共用）
与对话供应商列表（多份保存 + 切换）。全部存于本地 JSON 文件
（`app.services.settings_store`），从不写入数据库，也从不上传。
"""
from __future__ import annotations

import logging
from typing import Literal, Optional

import httpx
from fastapi import APIRouter, HTTPException
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.launcher_preferences import LauncherLanguage, get_launcher_language, set_launcher_language
from app.services import settings_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["设置"])


def _mask(key: str) -> str:
    key = key or ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"


def _provider_out(provider: settings_store.ChatProvider, active_id: Optional[str]) -> dict:
    return {
        "id": provider.id,
        "display_name": provider.display_name,
        "protocol": provider.protocol,
        "base_url": provider.base_url,
        "model_id": provider.model_id,
        "api_key_masked": _mask(provider.api_key),
        "is_active": provider.id == active_id,
    }


class LauncherLanguageRequest(BaseModel):
    language: LauncherLanguage | None


@router.get("/launcher-language")
def read_launcher_language():
    return {"language": get_launcher_language()}


@router.put("/launcher-language")
def update_launcher_language(body: LauncherLanguageRequest):
    set_launcher_language(body.language)
    return {"language": body.language}


@router.get("/status")
async def get_status():
    """供前端软门禁使用：是否已配置足够信息来跑对话 / 一键入库"""
    return {"success": True, **settings_store.config_status()}


@router.get("/dashscope-key")
async def get_dashscope_key():
    key = settings_store.get_dashscope_key()
    return {"success": True, "configured": bool(key), "api_key_masked": _mask(key) if key else ""}


class SetDashscopeKeyRequest(BaseModel):
    api_key: str


@router.put("/dashscope-key")
async def set_dashscope_key(body: SetDashscopeKeyRequest):
    settings_store.set_dashscope_key(body.api_key)
    return {"success": True}


@router.get("/chat-providers")
async def list_chat_providers():
    providers = settings_store.list_chat_providers()
    active_id = settings_store.get_active_chat_provider_id()
    return {"success": True, "providers": [_provider_out(p, active_id) for p in providers], "active_id": active_id}


@router.post("/chat-providers/detect")
async def detect_chat_provider():
    """Validate the .env DeepSeek key with a non-billing models request.

    A successful check seeds the local provider list only when the user has not
    already saved a custom provider. The response never contains the key.
    """
    provider = settings_store.env_deepseek_provider()
    if provider is None:
        return {"success": True, "status": "not_configured", "provider": None}
    url = f"{provider.base_url.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0), trust_env=True) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {provider.api_key}"})
        if response.status_code < 200 or response.status_code >= 300:
            return {"success": True, "status": "invalid", "provider": None}
    except (httpx.HTTPError, OSError):
        return {"success": True, "status": "unreachable", "provider": None}

    saved = settings_store.ensure_env_deepseek_provider()
    return {
        "success": True,
        "status": "valid",
        "provider": _provider_out(saved or provider, settings_store.get_active_chat_provider_id()),
    }


class UpsertChatProviderRequest(BaseModel):
    id: Optional[str] = None
    display_name: str
    protocol: Literal["openai", "anthropic"] = "openai"
    base_url: str
    api_key: Optional[str] = None
    """留空表示编辑时不修改已保存的 Key（前端从不回显明文 Key，无法在编辑表单里帮用户预填它）"""
    model_id: str


@router.post("/chat-providers")
async def upsert_chat_provider(body: UpsertChatProviderRequest):
    if not body.display_name.strip() or not body.base_url.strip() or not body.model_id.strip():
        raise HTTPException(status_code=400, detail="显示名称 / 地址 / 模型 ID 不能为空")

    api_key = (body.api_key or "").strip()
    if not api_key:
        existing = next((p for p in settings_store.list_chat_providers() if p.id == body.id), None) if body.id else None
        if existing is None:
            raise HTTPException(status_code=400, detail="请填写 API Key")
        api_key = existing.api_key

    provider = settings_store.upsert_chat_provider(
        id=body.id,
        display_name=body.display_name,
        protocol=body.protocol,
        base_url=body.base_url,
        api_key=api_key,
        model_id=body.model_id,
    )
    active_id = settings_store.get_active_chat_provider_id()
    return {"success": True, "provider": _provider_out(provider, active_id)}


@router.delete("/chat-providers/{provider_id}")
async def delete_chat_provider(provider_id: str):
    settings_store.delete_chat_provider(provider_id)
    return {"success": True}


class ActivateChatProviderRequest(BaseModel):
    provider_id: str


@router.post("/chat-providers/activate")
async def activate_chat_provider(body: ActivateChatProviderRequest):
    try:
        provider = settings_store.set_active_chat_provider(body.provider_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"success": True, "provider": _provider_out(provider, body.provider_id)}


# ===== 开发者模式设置 =====

class DeveloperModeRequest(BaseModel):
    enabled: bool


@router.get("/developer-mode")
async def get_developer_mode():
    """获取开发者模式状态（优先读取本地持久化配置）"""
    return {
        "success": True,
        "enabled": settings_store.get_developer_mode(),
    }


@router.post("/developer-mode")
async def set_developer_mode(body: DeveloperModeRequest):
    """
    设置开发者模式（持久化保存至本地存储）
    """
    settings_store.set_developer_mode(body.enabled)
    return {
        "success": True,
        "enabled": body.enabled,
        "message": f"开发者模式已{'启用' if body.enabled else '禁用'}",
    }


# ===== 媒体归档设置（开关 / 画质上限 / 配额）=====

class ArchiveSettingsRequest(BaseModel):
    enabled: bool | None = None
    max_height: int | None = Field(default=None, ge=240, le=2160)
    quota_gb: float | None = Field(default=None, ge=1, le=2048)


async def _archive_usage() -> dict:
    """归档用量统计，失败时降级成 ``{}`` + ``usage_error``。

    归档目录/表可能还不存在（用户从没开过归档），磁盘也可能整个不可读。
    设置页只是要显示一行用量，绝不能因此整页 500。
    """
    # 延迟导入：media_archive_service 会拉起 yt_dlp，设置路由不该在应用启动时就付这个代价。
    from app.services.media_archive_service import archive_stats

    try:
        # 统计会扫目录+查表：放在线程池里跑，不占事件循环。
        return {"usage": await run_in_threadpool(archive_stats)}
    except Exception as exc:  # noqa: BLE001 - 用量读不到不影响设置本身
        logger.warning("归档用量统计失败：%s", exc)
        return {"usage": {}, "usage_error": str(exc) or exc.__class__.__name__}


async def _archive_payload() -> dict:
    prefs = settings_store.get_archive_preferences()
    payload = {
        "success": True,
        "enabled": prefs.enabled,
        "max_height": prefs.max_height,
        "quota_gb": prefs.quota_gb,
        # 单文件上限不在运行时设置的可改范围内，但仍然回给前端展示。
        "single_file_max_bytes": int(settings.media_archive_max_bytes),
    }
    payload.update(await _archive_usage())
    return payload


@router.get("/archive")
async def get_archive_settings():
    """媒体归档的生效设置 + 当前用量。"""
    return await _archive_payload()


@router.put("/archive")
async def update_archive_settings(body: ArchiveSettingsRequest):
    """只写入请求体里出现的字段（省略 = 保持原样），返回最新生效值。"""
    try:
        settings_store.set_archive_preferences(
            enabled=body.enabled,
            max_height=body.max_height,
            quota_gb=body.quota_gb,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _archive_payload()
