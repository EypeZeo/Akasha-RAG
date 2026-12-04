"""媒体归档设置（开关 / 画质上限 / 配额）的运行时覆盖回归测试。

锁定的行为：

* 没有本地覆盖时，``get_archive_preferences()`` **严格等于** ``settings.*``
  ——既有测试 monkeypatch 静态配置的做法必须继续有效；
* ``set_archive_preferences`` 只写传入字段，写完后缓存失效（换进程语义下仍读到新值）；
* 越界值抛 ``ValueError``，且不落盘、不改任何字段；
* ``GET/PUT /api/settings/archive`` 的契约（字段类型、单文件上限、用量兜底）；
* ``media_archive_service`` 的开关判断 / 画质上限 / 配额真的跟随覆盖值。

全部离线：不触网、不启动 ffmpeg、不碰真实 ``api_settings.json``。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import media_archive_service as archive_module
from app.services import settings_store
from app.services.media_archive_service import MediaArchiveError, archive_video

STORE_NAME = "api_settings.json"
PATTERN = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
ITEM_ID = "dQw4w9WgXcQ"


# ---------------------------------------------------------------------------
# 夹具：隔离真实的 api_settings.json + 缓存
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def reset_store_cache():
    settings_store._cache = None
    yield
    settings_store._cache = None


@pytest.fixture
def store_path(tmp_path, monkeypatch):
    """把本地设置文件指到 tmp_path（与 tests/test_settings_store_cache.py 同法）。"""
    path = tmp_path / STORE_NAME
    monkeypatch.setattr(settings_store.settings, "api_settings_path", str(path))
    return path


@pytest.fixture
def client():
    with TestClient(app, headers={"X-Akasha-Client": "1"}) as test_client:
        yield test_client


@pytest.fixture
def static_defaults(monkeypatch):
    """固定的静态默认值：任何断言都不依赖开发机上的 .env。"""
    monkeypatch.setattr(settings, "media_archive_enabled", False)
    monkeypatch.setattr(settings, "media_archive_max_height", 1080)
    monkeypatch.setattr(settings, "media_archive_quota_gb", 20.0)
    monkeypatch.setattr(settings, "media_archive_max_bytes", 2 * 1024**3)
    return settings


# ---------------------------------------------------------------------------
# 1. 无覆盖 → 回落到静态配置
# ---------------------------------------------------------------------------
def test_defaults_fall_back_to_static_config(store_path, static_defaults):
    prefs = settings_store.get_archive_preferences()

    assert prefs.enabled is False
    assert prefs.max_height == 1080
    assert prefs.quota_gb == 20.0
    assert not store_path.exists()  # 纯读取不应该顺手建文件


def test_defaults_track_monkeypatched_static_config(store_path, monkeypatch):
    monkeypatch.setattr(settings, "media_archive_enabled", True)
    monkeypatch.setattr(settings, "media_archive_max_height", 720)
    monkeypatch.setattr(settings, "media_archive_quota_gb", 3.5)

    prefs = settings_store.get_archive_preferences()

    assert (prefs.enabled, prefs.max_height, prefs.quota_gb) == (True, 720, 3.5)


# ---------------------------------------------------------------------------
# 2. 覆盖后持久化（换进程语义：清空缓存重读）
# ---------------------------------------------------------------------------
def test_override_survives_a_process_restart(store_path, static_defaults):
    written = settings_store.set_archive_preferences(enabled=True)
    assert written.enabled is True
    assert written.max_height == 1080  # 未传入的字段保持默认
    assert written.quota_gb == 20.0

    # 模拟新进程：缓存清空后必须从磁盘重新解析。
    settings_store._cache = None
    reread = settings_store.get_archive_preferences()

    assert reread.enabled is True
    assert reread.max_height == 1080
    assert reread.quota_gb == 20.0


def test_partial_updates_do_not_clobber_other_fields(store_path, static_defaults):
    settings_store.set_archive_preferences(enabled=True)
    settings_store.set_archive_preferences(max_height=720)
    settings_store.set_archive_preferences(quota_gb=5.0)

    settings_store._cache = None
    prefs = settings_store.get_archive_preferences()

    assert (prefs.enabled, prefs.max_height, prefs.quota_gb) == (True, 720, 5.0)


# ---------------------------------------------------------------------------
# 3. 越界 → ValueError，且不写坏文件
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"max_height": 100}, "画质上限"),
        ({"max_height": 2161}, "画质上限"),
        ({"quota_gb": 0}, "归档配额"),
        ({"quota_gb": 2049}, "归档配额"),
    ],
)
def test_out_of_range_values_raise(store_path, static_defaults, kwargs, needle):
    with pytest.raises(ValueError, match=needle):
        settings_store.set_archive_preferences(**kwargs)

    settings_store._cache = None
    prefs = settings_store.get_archive_preferences()
    assert (prefs.enabled, prefs.max_height, prefs.quota_gb) == (False, 1080, 20.0)
    assert not store_path.exists()


def test_boundaries_are_accepted(store_path, static_defaults):
    prefs = settings_store.set_archive_preferences(max_height=240, quota_gb=1)
    assert (prefs.max_height, prefs.quota_gb) == (240, 1.0)

    prefs = settings_store.set_archive_preferences(max_height=2160, quota_gb=2048)
    assert (prefs.max_height, prefs.quota_gb) == (2160, 2048.0)


# ---------------------------------------------------------------------------
# 4. GET 契约
# ---------------------------------------------------------------------------
def test_get_archive_settings_contract(client, store_path, static_defaults, monkeypatch):
    monkeypatch.setattr(settings, "media_archive_max_bytes", 123456)
    fake_usage = {
        "asset_count": 2,
        "total_bytes": 4096,
        "by_kind": {"video": {"count": 2, "bytes": 4096}},
        "quota_bytes": 20 * 1024**3,
        "over_quota": False,
    }
    monkeypatch.setattr(archive_module, "archive_stats", lambda: fake_usage)

    response = client.get("/api/settings/archive")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["enabled"] is False
    assert body["max_height"] == 1080
    assert body["quota_gb"] == 20.0
    assert body["single_file_max_bytes"] == 123456
    assert body["usage"] == fake_usage
    assert "usage_error" not in body
    # 字段类型（JSON 里 bool/int/float 不能被字符串化）
    assert isinstance(body["enabled"], bool)
    assert isinstance(body["max_height"], int)
    assert isinstance(body["quota_gb"], float)
    assert isinstance(body["usage"], dict)


def test_get_archive_settings_degrades_when_stats_fail(
    client, store_path, static_defaults, monkeypatch
):
    def boom() -> dict:
        raise OSError("归档目录不可读")

    monkeypatch.setattr(archive_module, "archive_stats", boom)

    response = client.get("/api/settings/archive")

    assert response.status_code == 200  # 设置页不能因为磁盘问题整页 500
    body = response.json()
    assert body["success"] is True
    assert body["usage"] == {}
    assert body["usage_error"] == "归档目录不可读"
    assert body["max_height"] == 1080


# ---------------------------------------------------------------------------
# 5. PUT → GET；空 body 不改任何值
# ---------------------------------------------------------------------------
def test_put_then_get_roundtrip(client, store_path, static_defaults, monkeypatch):
    monkeypatch.setattr(archive_module, "archive_stats", lambda: {"asset_count": 0})

    response = client.put(
        "/api/settings/archive",
        json={"enabled": True, "max_height": 720, "quota_gb": 8.5},
    )

    assert response.status_code == 200
    written = response.json()
    assert written["success"] is True
    assert (written["enabled"], written["max_height"], written["quota_gb"]) == (True, 720, 8.5)

    settings_store._cache = None  # 新进程语义
    fetched = client.get("/api/settings/archive").json()
    assert (fetched["enabled"], fetched["max_height"], fetched["quota_gb"]) == (True, 720, 8.5)


def test_put_with_empty_body_changes_nothing(client, store_path, static_defaults, monkeypatch):
    monkeypatch.setattr(archive_module, "archive_stats", lambda: {"asset_count": 0})
    client.put("/api/settings/archive", json={"enabled": True, "max_height": 720, "quota_gb": 8.5})

    response = client.put("/api/settings/archive", json={})

    assert response.status_code == 200
    body = response.json()
    assert (body["enabled"], body["max_height"], body["quota_gb"]) == (True, 720, 8.5)
    settings_store._cache = None
    prefs = settings_store.get_archive_preferences()
    assert (prefs.enabled, prefs.max_height, prefs.quota_gb) == (True, 720, 8.5)


def test_put_rejects_out_of_range_with_422(client, store_path, static_defaults):
    """pydantic 的 ge/le 在路由层先拦一次，值根本不进 store。"""
    response = client.put("/api/settings/archive", json={"max_height": 100})
    assert response.status_code == 422

    settings_store._cache = None
    assert settings_store.get_archive_preferences().max_height == 1080


# ---------------------------------------------------------------------------
# 6. media_archive_service 跟随覆盖值
# ---------------------------------------------------------------------------
def test_archive_switch_follows_override(store_path, tmp_path, static_defaults, monkeypatch):
    monkeypatch.setattr(settings, "media_archive_dir", str(tmp_path / "archive"))

    # 静态配置是关的，本地覆盖打开 → 必须越过开关，走到路径校验。
    settings_store.set_archive_preferences(enabled=True)

    with pytest.raises(MediaArchiveError) as info:
        archive_video(1, PATTERN, platform="youtube", platform_item_id="../x")

    assert "未启用" not in str(info.value)
    assert "无效的作品 ID" in str(info.value)


def test_archive_switch_override_can_also_turn_it_off(
    store_path, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "media_archive_enabled", True)  # 静态开
    monkeypatch.setattr(settings, "media_archive_dir", str(tmp_path / "archive"))
    settings_store.set_archive_preferences(enabled=False)  # 本地关

    with pytest.raises(MediaArchiveError, match="未启用"):
        archive_video(1, PATTERN, platform="youtube", platform_item_id=ITEM_ID)


def test_override_max_height_reaches_yt_dlp_options(store_path, static_defaults, monkeypatch):
    """画质上限走覆盖值；单文件上限仍然只认静态配置。"""
    monkeypatch.setattr(settings, "media_archive_max_bytes", 4096)
    settings_store.set_archive_preferences(max_height=480)

    seen: dict = {}
    work_dir = Path(settings.api_settings_path).parent / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    class StubYDL:
        def __init__(self, options):
            seen.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=True):
            target = work_dir / "archive.mp4"
            target.write_bytes(b"stub-video")
            return {"filepath": str(target), "height": 480}

    monkeypatch.setattr(archive_module, "YoutubeDL", StubYDL)
    monkeypatch.setattr(archive_module, "_resolve_ffmpeg_path", lambda: "ffmpeg")

    path, height = archive_module._download_video(PATTERN, work_dir, None)

    assert path.read_bytes() == b"stub-video"
    assert "height<=480" in seen["format"]
    assert seen["max_filesize"] == 4096  # 静态值，不受 archive_max_height 覆盖影响
    assert height == 480


def test_override_quota_drives_quota_bytes(store_path, static_defaults):
    assert archive_module._quota_bytes() == int(20.0 * 1024**3)

    settings_store.set_archive_preferences(quota_gb=2)

    assert archive_module._quota_bytes() == 2 * 1024**3
    settings_store._cache = None
    assert archive_module._quota_bytes() == 2 * 1024**3
