"""按平台声明「怎么把这条内容下载下来」——媒体传输策略的唯一来源。

背景（为什么需要这个模块）
--------------------------
``media_service.py`` 是全仓库唯一的媒体下载入口，B 站语音路径也复用它
（``bilibili/content_fetcher.py`` 调 ``transcode_audio_to_mp3``）。但它的通用函数里
混着三处抖音专属逻辑：按**域名**判断平台、无条件注入抖音 Referer、只导出抖音
cookie，外加一条抖音专用的浏览器兜底解析。

结果是「加平台」这件事在媒体层没有落脚点：任何新平台要么被当成抖音（带抖音
Referer、试图读抖音登录态），要么得在那三个位置各插一个 ``if``。本模块把这类
事实抽成**声明式策略**，``media_service`` 只负责执行。

分层与所有权
------------
* 平台 **id** 的所有权仍在 ``platform_registry.py``；本模块用
  ``tests/test_media_policy.py::test_every_media_policy_belongs_to_a_registered_platform``
  保证这里不会出现注册表之外的孤儿平台。
* 本模块只描述**传输事实**（Referer、UA、cookie 来源、浏览器兜底、extractor 参数、
  单文件上限），不描述平台是什么（显示名、分区名、能力集合仍在注册表）。

默认值刻意是「什么都没有」
--------------------------
未登记的键拿到的是 :data:`GENERIC_POLICY`：不带 Referer、不读任何 cookie、不做
浏览器兜底、不注入 extractor 参数。这是 fail-closed：新平台忘记声明策略时，
不会静默继承抖音的登录态与 Referer，而是按「一个普通 HTTPS 地址」去下载。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

#: 媒体下载的默认 UA。与改动前的行为逐字一致（原 ``media_service.USER_AGENT``）。
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

#: 单文件上限（字节）。与改动前 ``media_service._MAX_MEDIA_BYTES`` 一致。
DEFAULT_MAX_MEDIA_BYTES = 256 * 1048576


@dataclass(frozen=True)
class MediaPolicy:
    """一个平台的媒体下载策略（全部字段都有安全默认值）。

    :param platform: 平台 id（必须是 ``platform_registry`` 已登记的平台）
    :param referer: ``http_headers.Referer``；空串表示不注入该头
    :param user_agent: 覆盖默认 UA；空串表示用 :data:`DEFAULT_USER_AGENT`
    :param playwright_cookie_state: 是否将 Playwright ``storage_state`` 中的登录状态
        以 cookie 文件传给 yt-dlp。公开内容使用匿名下载。
    :param browser_resolver: 需要在 yt-dlp 失败后启用浏览器兜底解析时的解析器名；
        空串表示没有兜底（失败即失败，不掩盖真实原因）。
    :param extractor_args: 透传给 yt-dlp 的 ``extractor_args``。默认由下载器选择客户端。
    :param max_bytes: 单文件上限；``None`` 表示用 :data:`DEFAULT_MAX_MEDIA_BYTES`
    :param legacy_audio_cache: 兼容历史缓存文件名 ``{item_id}.mp3``（无平台前缀）。
        只对「本功能上线前就存在的平台」打开，避免新平台去命中别人的旧文件。
    """

    platform: str
    referer: str = ""
    user_agent: str = ""
    playwright_cookie_state: bool = False
    browser_resolver: str = ""
    extractor_args: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    max_bytes: int | None = None
    legacy_audio_cache: bool = False

    @property
    def resolved_user_agent(self) -> str:
        return self.user_agent or DEFAULT_USER_AGENT

    @property
    def resolved_max_bytes(self) -> int:
        return self.max_bytes if self.max_bytes is not None else DEFAULT_MAX_MEDIA_BYTES


#: 未登记平台的策略：一个普通的、匿名的 HTTPS 请求。
GENERIC_POLICY = MediaPolicy(platform="")


def _policy(platform: str, **kwargs) -> MediaPolicy:
    return MediaPolicy(platform=platform, **kwargs)


#: 平台 id 必须来自 ``platform_registry``（见模块文档的守卫测试）。
PLATFORM_MEDIA_POLICIES: dict[str, MediaPolicy] = {
    # 抖音：详情页需要 Referer 与登录态；yt-dlp 解析失败时有浏览器兜底。
    # 这三项都是改动前写死在 media_service 里的行为，此处仅搬位置，不改取值。
    "douyin": _policy(
        "douyin",
        referer="https://www.douyin.com/",
        playwright_cookie_state=True,
        browser_resolver="douyin",
        legacy_audio_cache=True,
    ),
    # B 站：音频由 ``bilibili/client.py`` 自己下载（DASH 直链 + 独立缓存目录），
    # 不经过本策略；这里保留一条显式记录，说明「它确实不用 cookie 文件」。
    "bilibili": _policy("bilibili", legacy_audio_cache=True),
    # YouTube：实测（2026-12-02）公开内容在**匿名**会话下即可拿到格式、字幕与音频；
    # cookie 只在私有/年龄限制/会员内容时需要，且交给下载器后会被轮换失效。
    # 因此默认不导出 cookie，也不指定 player_client。
    "youtube": _policy("youtube", referer="https://www.youtube.com/"),
}

#: 只读视图，防止调用方在运行时改写策略。
_FROZEN = MappingProxyType(dict(PLATFORM_MEDIA_POLICIES))


def media_policy_for(platform: str | None) -> MediaPolicy:
    """取某平台的媒体策略；未登记/空值返回 :data:`GENERIC_POLICY`（不抛异常）。

    这里与 ``platform_registry.get_platform`` 的取舍不同：下载路径**必须能对未知
    平台工作到"试着下载"这一步**，因为平台合法性已经由入库前的
    ``platform_capability_precheck`` 判过。若在这里再抛一次，失败信息会变成
    "策略未登记"，掩盖真正的下载错误。
    """
    if not isinstance(platform, str):
        return GENERIC_POLICY
    return _FROZEN.get(platform.strip().lower(), GENERIC_POLICY)


def registered_media_platforms() -> tuple[str, ...]:
    """声明了媒体策略的平台 id（顺序稳定，供测试与诊断使用）。"""
    return tuple(_FROZEN)
