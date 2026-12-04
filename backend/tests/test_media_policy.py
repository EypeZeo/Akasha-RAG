"""媒体下载策略（``media_policy``）与缓存命名空间的契约测试。

锁定的四件事，全部是"加平台时最容易静默坏掉"的性质：

1. 策略里不允许出现注册表之外的孤儿平台 id（平台 id 只有一个 owner）。
2. 未登记平台拿到的是**匿名通用策略**，不会继承抖音的 Referer / 登录态 / 兜底解析。
3. 公共 YouTube 媒体使用匿名下载，客户端由 yt-dlp 选择。
4. 缓存键带平台前缀，且生产调用点必须显式传平台（AST 级检查，不是 grep）。

每条断言都对应路线图 v5 的验收项 A12 与 YT-02 / YT-06。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services import media_service as media
from app.services.media_policy import (
    DEFAULT_MAX_MEDIA_BYTES,
    DEFAULT_USER_AGENT,
    GENERIC_POLICY,
    media_policy_for,
    registered_media_platforms,
)
from app.services.platform_registry import get_platform, supported_platforms

APP_ROOT = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture
def cache(monkeypatch, tmp_path):
    monkeypatch.setattr(media.settings, "audio_cache_dir", str(tmp_path))
    return tmp_path


# --------------------------------------------------------------------------
# 1. 所有权：策略只能描述已登记的平台
# --------------------------------------------------------------------------

def test_every_media_policy_belongs_to_a_registered_platform():
    assert set(registered_media_platforms()) <= set(supported_platforms())
    for platform in registered_media_platforms():
        assert media_policy_for(platform).platform == platform


def test_unknown_platform_gets_an_anonymous_generic_policy():
    """fail-closed：没有策略 = 一个普通的匿名 HTTPS 请求，而不是抖音。"""
    for unknown in ("", None, "xiaohongshu", "  "):
        policy = media_policy_for(unknown)
        assert policy is GENERIC_POLICY
        assert policy.referer == ""
        assert policy.playwright_cookie_state is False
        assert policy.browser_resolver == ""
        assert dict(policy.extractor_args) == {}
        assert policy.legacy_audio_cache is False


def test_policy_lookup_is_case_and_whitespace_insensitive():
    assert media_policy_for("  YouTube  ") is media_policy_for("youtube")
    assert media_policy_for("DouYin").platform == "douyin"


# --------------------------------------------------------------------------
# 2. 抖音策略 = 改动前的写死行为（逐项，不靠"看起来一样"）
# --------------------------------------------------------------------------

def test_douyin_policy_preserves_the_historical_behaviour():
    policy = media_policy_for("douyin")
    assert policy.referer == "https://www.douyin.com/"
    assert policy.playwright_cookie_state is True, "抖音详情页没有登录态会拿不到音频"
    assert policy.browser_resolver == "douyin", "yt-dlp 失败后的浏览器兜底不能被删掉"
    assert policy.legacy_audio_cache is True, "既有缓存文件是裸 id 命名，必须继续命中"
    assert policy.resolved_user_agent == DEFAULT_USER_AGENT
    assert policy.resolved_max_bytes == DEFAULT_MAX_MEDIA_BYTES


# --------------------------------------------------------------------------
# 3. YouTube 策略 = 实测结论（A12）
# --------------------------------------------------------------------------

def test_youtube_policy_is_anonymous_and_pins_no_player_client():
    policy = media_policy_for("youtube")
    assert policy.referer == "https://www.youtube.com/"
    assert policy.playwright_cookie_state is False, "公开内容匿名下载更稳；cookie 只在私有/限制内容时按需导出"
    assert policy.browser_resolver == "", "YouTube 没有抖音那套浏览器媒体解析兜底"
    assert dict(policy.extractor_args) == {}, (
        "实测：手动指定 player_client=web/mweb/web_safari 会直接 'Requested format is not available'"
    )
    assert policy.legacy_audio_cache is False, "YouTube 不得认领历史裸 id 缓存"


def test_youtube_is_registered_with_subtitle_and_audio_capabilities():
    facts = get_platform("youtube")
    assert facts.capabilities == {"subtitle", "audio_asr"}
    assert facts.note_extraction is False, "YouTube 没有图集 OCR，零时长条目不能被当成抖音图文"
    assert facts.canonical_url_template == "https://www.youtube.com/watch?v={remote_item_id}"


# --------------------------------------------------------------------------
# 4. 缓存命名空间（YT-06）
# --------------------------------------------------------------------------

def test_audio_cache_key_is_namespaced_by_platform():
    assert media.audio_cache_key("douyin", "123") == "douyin_123"
    assert media.audio_cache_key("youtube", "123") == "youtube_123"
    assert media.audio_cache_key("douyin", "123") != media.audio_cache_key("youtube", "123")
    # 无平台时退回裸 id：兼容既有调用点，但生产路径必须传平台（见下面的 AST 守卫）。
    assert media.audio_cache_key("", "123") == "123"


@pytest.mark.parametrize("bad", ["../123", "123/456", "123*", "", None])
def test_invalid_cache_keys_are_rejected(bad):
    with pytest.raises(media.MediaPipelineError):
        media.audio_cache_key("youtube", bad)


def test_same_id_on_different_platforms_resolves_to_different_files(cache):
    douyin = media._audio_cache_target(cache, media_policy_for("douyin"), "dQw4w9WgXcQ")
    youtube = media._audio_cache_target(cache, media_policy_for("youtube"), "dQw4w9WgXcQ")
    assert douyin != youtube
    assert douyin.name == "douyin_dQw4w9WgXcQ.mp3"
    assert youtube.name == "youtube_dQw4w9WgXcQ.mp3"


def test_youtube_does_not_reuse_a_legacy_bare_id_cache(cache, monkeypatch):
    """A YouTube id 命中别人的 ``123.mp3`` 就是用别人的音频做 ASR，且全程不报错。"""
    legacy = cache / "123.mp3"
    legacy.write_bytes(b"someone else's audio")
    monkeypatch.setattr(media, "_resolve_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(media, "_valid_mp3", lambda path, _: path.exists())
    downloads: list[str] = []

    def fake_download(url, item, directory, ffmpeg, *, platform="", cancel_check=None):
        downloads.append(platform)
        source = directory / "raw.mp4"
        source.write_bytes(b"source")
        return source

    monkeypatch.setattr(media, "_download_raw", fake_download)
    monkeypatch.setattr(media, "_transcode", lambda source, target, ffmpeg: target.write_bytes(b"new"))

    result = media.download_audio("https://www.youtube.com/watch?v=123", "123", platform="youtube")
    assert downloads == ["youtube"], "YouTube 必须真的下载，而不是复用裸 id 缓存"
    assert result.name == "youtube_123.mp3"
    assert legacy.read_bytes() == b"someone else's audio", "别人的缓存不得被覆盖"

    # 抖音仍复用历史缓存（它是这些文件的作者）。
    reused = media.download_audio("https://www.douyin.com/video/123", "123", platform="douyin")
    assert reused.name == "douyin_123.mp3" or reused.name == "123.mp3"
    assert len(downloads) == 1, "抖音命中缓存后不应该再下载"


def test_download_raw_sends_the_policy_headers_not_douyin_ones(cache, monkeypatch):
    """策略是数据，**必须真的被 ``_download_raw`` 用上**，否则它只是文档。

    这条测试同时守住两件历史耦合：YouTube 不得带抖音 Referer、不得去读抖音登录态。
    """
    captured: dict = {}
    monkeypatch.setattr(media, "_run_ytdlp", lambda url, options, cancel: captured.update(options=options))
    monkeypatch.setattr(media, "_export_cookiefile", lambda dest=None: pytest.fail("YouTube 不应导出 cookie"))

    with pytest.raises(media.MediaPipelineError):
        media._download_raw("https://www.youtube.com/watch?v=x", "x", cache, "ffmpeg", platform="youtube")

    headers = captured["options"]["http_headers"]
    assert headers["Referer"] == "https://www.youtube.com/"
    assert "douyin" not in headers["Referer"]
    assert "cookiefile" not in captured["options"], "匿名下载不应携带账号 cookie 文件"
    assert "extractor_args" not in captured["options"], "不得写死 player_client"


def test_download_raw_keeps_douyin_referer_and_cookiefile(cache, monkeypatch):
    """抖音行为必须逐字节保留：Referer、cookie 文件、体积上限。"""
    captured: dict = {}
    cookie_file = cache / "cookies.txt"
    cookie_file.write_text("# netscape")
    monkeypatch.setattr(media, "_export_cookiefile", lambda dest=None: cookie_file)
    monkeypatch.setattr(media, "_run_ytdlp", lambda url, options, cancel: captured.update(options=options))

    with pytest.raises(media.MediaPipelineError):  # 没有产生下载文件
        media._download_raw("https://www.douyin.com/video/123", "123", cache, "ffmpeg", platform="douyin")

    assert captured["options"]["http_headers"]["Referer"] == "https://www.douyin.com/"
    assert captured["options"]["cookiefile"] == str(cookie_file)
    assert captured["options"]["max_filesize"] == DEFAULT_MAX_MEDIA_BYTES


def test_cleaner_reclaims_abandoned_work_directories_for_letter_ids(cache):
    """YouTube 的 id 含字母：旧的纯数字正则会让中断残留永远不被回收。"""
    import os

    abandoned = cache / "download_dQw4w9WgXcQ_ab12cd34"
    abandoned.mkdir()
    fragment = abandoned / "raw.mp4"
    fragment.write_bytes(b"fragment")
    os.utime(fragment, (1, 1))
    os.utime(abandoned, (1, 1))

    assert media.clean_audio_cache(max_age_hours=0)["deleted_files"] == 1
    assert not abandoned.exists()


# --------------------------------------------------------------------------
# 5. 调用点守卫：生产代码必须显式声明平台（AST，不是字符串 grep）
# --------------------------------------------------------------------------

def _calls_without_platform(func_name: str) -> list[str]:
    offenders: list[str] = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name != func_name:
                continue
            if not any(keyword.arg == "platform" for keyword in node.keywords):
                offenders.append(f"{path.relative_to(APP_ROOT)}:{node.lineno}")
    return offenders


@pytest.mark.parametrize("func_name", ["download_audio", "_download_raw"])
def test_every_media_call_site_states_the_platform(func_name):
    """``platform`` 是可选参数（为了兼容），所以必须靠守卫保证没人漏传。

    漏传的后果不是报错，而是**静默走通用策略**：抖音会失去 Referer 与登录态，
    新平台会被当成匿名请求——下载失败的原因看起来会像"网络问题"。
    """
    assert _calls_without_platform(func_name) == []
