"""Locally-stored, editable-at-runtime API settings: DashScope key + saved chat providers.

Kept out of the SQLite database and out of `.env`: the Settings UI needs to add,
edit, and switch these without an app restart.  On Windows it is stored with
DPAPI under `app/storage/`, bound to the current Windows account.

`.env`'s `DASHSCOPE_API_KEY` / `DEEPSEEK_API_KEY` remain a valid way to configure
the app (documented in the README) and are used as the fallback when nothing has
been saved here yet, so existing `.env`-only setups keep working unchanged.
"""
from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.secure_storage import read_json, storage_signature, write_json

_LOCK = threading.Lock()
# (signature, parsed value) of the last _read(). Guarded by _LOCK, which
# every public function here already holds for its whole read-modify-write
# span, so no separate lock is needed for the cache itself.
_cache: tuple[tuple[bool, int], ApiSettings] | None = None


class ChatProvider(BaseModel):
    id: str
    display_name: str
    protocol: Literal["openai", "anthropic"] = "openai"
    base_url: str
    api_key: str
    model_id: str


class ApiSettings(BaseModel):
    dashscope_api_key: str = ""
    chat_providers: list[ChatProvider] = Field(default_factory=list)
    active_chat_provider_id: Optional[str] = None
    developer_mode: Optional[bool] = None
    # 媒体归档的运行时覆盖项：None 表示"用 app.core.config 里的静态默认值"。
    # 开关/画质/配额的有效值由 get_archive_preferences() 统一解析，读侧只认那个
    # 函数；media_archive_max_bytes（单文件上限）不在这里，仍只读静态配置。
    archive_enabled: Optional[bool] = None
    archive_max_height: Optional[int] = None
    archive_quota_gb: Optional[float] = None


def _store_path() -> Path:
    # Relative like `chroma_persist_dir` / `bilibili_state_path`: resolved against
    # the process CWD, which is `backend/` for every entry point (uvicorn, pytest,
    # the launcher). Do not join it against `settings.project_root` — that property
    # already points at `backend/app`, and joining would double up the `app/` segment.
    return Path(settings.api_settings_path)


def _read() -> ApiSettings:
    global _cache
    path = _store_path()
    signature = storage_signature(path)
    if _cache is not None and _cache[0] == signature:
        return _cache[1].model_copy(deep=True)
    try:
        data = read_json(path)
        parsed = ApiSettings.model_validate(data) if data is not None else ApiSettings()
    except Exception:
        parsed = ApiSettings()
    _cache = (signature, parsed)
    return parsed.model_copy(deep=True)


def _write(data: ApiSettings) -> None:
    global _cache
    path = _store_path()
    write_json(path, data.model_dump(mode="json"))
    _cache = None


def get_dashscope_key() -> str:
    with _LOCK:
        stored = _read().dashscope_api_key.strip()
    return stored or settings.dashscope_api_key.strip()


def set_dashscope_key(key: str) -> None:
    with _LOCK:
        data = _read()
        data.dashscope_api_key = key.strip()
        _write(data)


def list_chat_providers() -> list[ChatProvider]:
    with _LOCK:
        data = _read()
    return data.chat_providers


def get_active_chat_provider_id() -> Optional[str]:
    with _LOCK:
        data = _read()
    if not data.chat_providers:
        return None
    if any(p.id == data.active_chat_provider_id for p in data.chat_providers):
        return data.active_chat_provider_id
    return data.chat_providers[0].id


def get_active_chat_provider() -> Optional[ChatProvider]:
    with _LOCK:
        data = _read()
    if not data.chat_providers:
        return None
    for provider in data.chat_providers:
        if provider.id == data.active_chat_provider_id:
            return provider
    return data.chat_providers[0]


def env_deepseek_provider() -> ChatProvider | None:
    """Return the environment-backed DeepSeek config when it is usable-looking."""
    from app.core.startup_preflight import is_placeholder_api_key

    api_key = settings.deepseek_api_key.strip()
    if is_placeholder_api_key(api_key):
        return None
    return ChatProvider(
        id="env-deepseek",
        display_name="DeepSeek",
        protocol="openai",
        base_url=settings.llm_base_url.strip(),
        api_key=api_key,
        model_id=settings.llm_model.strip(),
    )


def ensure_env_deepseek_provider() -> ChatProvider | None:
    """Persist the validated environment DeepSeek config only when no provider exists."""
    provider = env_deepseek_provider()
    if provider is None:
        return None
    with _LOCK:
        data = _read()
        if data.chat_providers:
            return next((item for item in data.chat_providers if item.id == provider.id), None)
        data.chat_providers = [provider]
        data.active_chat_provider_id = provider.id
        _write(data)
        return provider


def upsert_chat_provider(
    *,
    id: Optional[str],
    display_name: str,
    protocol: str,
    base_url: str,
    api_key: str,
    model_id: str,
) -> ChatProvider:
    with _LOCK:
        data = _read()
        provider_id = id or uuid.uuid4().hex[:12]
        provider = ChatProvider(
            id=provider_id,
            display_name=display_name.strip(),
            protocol=protocol,  # type: ignore[arg-type]
            base_url=base_url.strip(),
            api_key=api_key.strip(),
            model_id=model_id.strip(),
        )
        replaced = False
        next_providers = []
        for existing in data.chat_providers:
            if existing.id == provider_id:
                next_providers.append(provider)
                replaced = True
            else:
                next_providers.append(existing)
        if not replaced:
            next_providers.append(provider)
        data.chat_providers = next_providers
        if data.active_chat_provider_id is None:
            data.active_chat_provider_id = provider_id
        _write(data)
        return provider


def delete_chat_provider(provider_id: str) -> None:
    with _LOCK:
        data = _read()
        data.chat_providers = [p for p in data.chat_providers if p.id != provider_id]
        if data.active_chat_provider_id == provider_id:
            data.active_chat_provider_id = data.chat_providers[0].id if data.chat_providers else None
        _write(data)


def set_active_chat_provider(provider_id: str) -> ChatProvider:
    with _LOCK:
        data = _read()
        match = next((p for p in data.chat_providers if p.id == provider_id), None)
        if match is None:
            raise ValueError(f"未知的供应商 ID: {provider_id}")
        data.active_chat_provider_id = provider_id
        _write(data)
        return match


def config_status() -> dict:
    """Whether there is enough configured to actually run ingest / chat.

    Used by the frontend's soft gate: the app always starts, but "一键入库"
    and sending a chat message check this first and show a modal instead of
    letting the request fail deep inside the pipeline.
    """
    from app.core.startup_preflight import is_placeholder_api_key

    provider = get_active_chat_provider()
    if provider is not None:
        chat_ready = bool(provider.api_key.strip()) and not is_placeholder_api_key(provider.api_key)
    else:
        chat_ready = not is_placeholder_api_key(settings.deepseek_api_key)

    ingest_ready = not is_placeholder_api_key(get_dashscope_key())

    return {"chat_ready": chat_ready, "ingest_ready": ingest_ready}


def get_developer_mode() -> bool:
    """获取开发者模式启用状态，优先使用本地保存的配置，未保存过则回退到环境变量默认值。"""
    with _LOCK:
        stored = _read().developer_mode
    if stored is not None:
        return stored
    return settings.developer_mode


def set_developer_mode(enabled: bool) -> None:
    """设置开发者模式状态并持久化至本地存储文件，同时更新当前进程内存单例。"""
    with _LOCK:
        data = _read()
        data.developer_mode = enabled
        _write(data)
    settings.developer_mode = enabled


# ===== 媒体归档设置（运行时覆盖静态配置）=====
#: 画质上限的可选范围（像素高度）。
ARCHIVE_MAX_HEIGHT_MIN = 240
ARCHIVE_MAX_HEIGHT_MAX = 2160
#: 归档配额的可选范围（GB）。
ARCHIVE_QUOTA_GB_MIN = 1.0
ARCHIVE_QUOTA_GB_MAX = 2048.0


class ArchivePreferences(BaseModel):
    """媒体归档的**有效**设置（已把本地覆盖与静态配置合并）。"""

    enabled: bool
    max_height: int
    quota_gb: float


def _effective_archive_preferences(data: ApiSettings) -> ArchivePreferences:
    """本地覆盖 ?? 静态配置。``settings`` 在调用时才读取，测试里 monkeypatch 才生效。"""
    enabled = data.archive_enabled
    max_height = data.archive_max_height
    quota_gb = data.archive_quota_gb
    return ArchivePreferences(
        enabled=bool(settings.media_archive_enabled if enabled is None else enabled),
        max_height=int(settings.media_archive_max_height if max_height is None else max_height),
        quota_gb=float(settings.media_archive_quota_gb if quota_gb is None else quota_gb),
    )


def get_archive_preferences() -> ArchivePreferences:
    """有效值 = 本地覆盖 ?? 静态配置（settings.*）。

    没有任何本地覆盖时严格回落到 ``settings.media_archive_*``——这是既有调用方
    （测试里 monkeypatch 静态配置）继续可用的前提。
    """
    with _LOCK:
        data = _read()
    return _effective_archive_preferences(data)


def set_archive_preferences(
    *,
    enabled: bool | None = None,
    max_height: int | None = None,
    quota_gb: float | None = None,
) -> ArchivePreferences:
    """只写传入的字段，返回写入后的有效值。

    :raises ValueError: ``max_height`` 不在 240..2160，或 ``quota_gb`` 不在 1..2048
        （由路由转成 400）。这里不用 pydantic 校验，是因为本函数还要守住
        旧文件里手工改坏的值——入口处拦一次比让下载阶段拿到 0 画质上限更省事。
    """
    if max_height is not None:
        value = int(max_height)
        if not ARCHIVE_MAX_HEIGHT_MIN <= value <= ARCHIVE_MAX_HEIGHT_MAX:
            raise ValueError(
                f"画质上限必须在 {ARCHIVE_MAX_HEIGHT_MIN}..{ARCHIVE_MAX_HEIGHT_MAX} 之间：{value}"
            )
    if quota_gb is not None:
        quota = float(quota_gb)
        # NaN 会同时让两侧比较为假，所以必须写成肯定式区间判断而不是 "not (a>b or a<c)"。
        if not ARCHIVE_QUOTA_GB_MIN <= quota <= ARCHIVE_QUOTA_GB_MAX:
            raise ValueError(
                f"归档配额必须在 {ARCHIVE_QUOTA_GB_MIN:g}..{ARCHIVE_QUOTA_GB_MAX:g} GB 之间：{quota}"
            )

    with _LOCK:
        data = _read()
        if enabled is not None:
            data.archive_enabled = bool(enabled)
        if max_height is not None:
            data.archive_max_height = int(max_height)
        if quota_gb is not None:
            data.archive_quota_gb = float(quota_gb)
        # _write() 内部会把 _cache 置空，下一次 _read() 必定重读磁盘——
        # 与 set_developer_mode 完全一致，不要绕过 _write 直接落文件。
        _write(data)
        return _effective_archive_preferences(data)
