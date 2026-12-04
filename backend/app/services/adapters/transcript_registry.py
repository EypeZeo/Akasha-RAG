"""正文提取器的派发表：``platform -> TranscriptProvider``。

这里取代了历史流水线里的 ``elif item_platform == "bilibili"``。两条不变量：

1. **能登记提取器的平台，必须已在 ``platform_registry`` 登记**；
2. **声明了 ``CAPABILITY_SUBTITLE`` 的平台，必须有提取器**——否则流水线
   会在"字幕优先"这件事上静默退化成音频 ASR，而这正是本契约要消灭的。

第 2 条当前有一个**显式缺口**：``youtube`` 已在注册表声明 subtitle 能力，
但同步与提取器要到 YT-10 才落地。缺口写死在 :data:`AWAITING_PROVIDER`
里而不是靠注释，任何一边改动都会让 ``tests/test_transcript_provider.py`` 变红。
"""
from __future__ import annotations

from app.services.adapters.transcript import TranscriptProvider
from app.services.platform_registry import supported_platforms, try_get_platform

#: 已在注册表声明 subtitle、但提取器尚未落地的平台。
#: 当前为空：YouTube 提取器已在 YT-10 落地。这个集合只能保持为空——
#: 一旦有人新增"有字幕能力但没实现提取器"的平台，守卫测试会立刻变红。
AWAITING_PROVIDER: frozenset[str] = frozenset()

_PROVIDERS: dict[str, TranscriptProvider] = {}


def _build(platform: str) -> TranscriptProvider:
    if platform == "bilibili":
        from app.services.adapters.bilibili_transcript import BilibiliTranscriptProvider

        return BilibiliTranscriptProvider()
    if platform == "youtube":
        from app.services.youtube.transcript import YoutubeTranscriptProvider

        return YoutubeTranscriptProvider()
    raise LookupError(f"没有为平台 '{platform}' 注册正文提取器")


def get_transcript_provider(platform: str | None) -> TranscriptProvider | None:
    """取某平台的正文提取器；未登记/无实现返回 ``None``（不抛异常）。

    返回 ``None`` 是**语义**而不是错误：没有提取器的平台由流水线决定是走
    图集 OCR、文章正文，还是"下载音频 → ASR"的通用路径。
    """
    if not isinstance(platform, str):
        return None
    key = platform.strip().lower()
    if not key or try_get_platform(key) is None:
        return None
    if key in _PROVIDERS:
        return _PROVIDERS[key]
    try:
        provider = _build(key)
    except LookupError:
        return None
    _PROVIDERS[key] = provider
    return provider


def registered_transcript_platforms() -> tuple[str, ...]:
    """有正文提取器的平台 id（按注册表顺序，供测试与诊断）。"""
    return tuple(platform for platform in supported_platforms() if get_transcript_provider(platform))
