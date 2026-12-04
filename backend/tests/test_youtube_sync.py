"""YouTube 同步（YT-07/07b/07c/08）与页面客户端的回归测试。

全部离线：页面用构造的 ``ytInitialData``，yt-dlp 用替身。锁定的行为：

* WL/LL/自建播放列表三类来源合并成一份快照，同一条视频出现在多个列表里只建一行；
* 直播条目**在同步层就被丢弃**（``duration=null`` 会被判成图文 → 走错流水线）；
* LL 没有时长 → 触发补全；补全失败/仍是直播的条目**跳过并计数**，不写"时长 0"的记录；
* TTL 内不重复补全；
* 单个收藏夹失败 → 其余照常保存，结果标记 ``partial``。
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.secure_storage import write_json
from app.db import session as session_module
from app.db.base import Base
from app.models.entities import ContentItem, ContentPart, FavoriteCollection, IngestionItem
from app.services import favorites_service as favorites_module
from app.services.favorites_service import favorites_service
from app.services.youtube.client import PageResult, YoutubeClient, YoutubeClientError
from app.services.youtube.page_parser import ParsedPlaylist, ParsedVideo

SESSION_COOKIE = {
    "domain": ".google.com", "name": "SAPISID", "value": "abc",
    "path": "/", "expires": 4102444800, "secure": True,
}


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------
@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'yt.db').as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "session_factory", factory)
    chroma = Mock(delete_by_video=Mock(), upsert_video_chunks=Mock())
    monkeypatch.setattr(favorites_module, "get_chroma_service", lambda: chroma)
    monkeypatch.setattr(settings, "youtube_enrichment_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "youtube_enrichment_concurrency", 1)
    yield factory
    engine.dispose()


class FakeClient:
    is_logged_in = True

    def __init__(self, *, watch_later=None, liked=None, playlists=None, flat=None,
                 probes=None, fail: tuple[str, ...] = ()) -> None:
        self._watch_later = watch_later or PageResult()
        self._liked = liked or PageResult()
        self._playlists = playlists or []
        self._flat = flat or {}
        self._probes = probes or {}
        self._fail = set(fail)
        self.probed: list[str] = []

    async def fetch_watch_later(self):
        if "WL" in self._fail:
            raise YoutubeClientError("WL 读取失败")
        return self._watch_later

    async def fetch_liked(self):
        if "LL" in self._fail:
            raise YoutubeClientError("LL 读取失败")
        return self._liked

    async def list_playlists(self):
        if "playlists" in self._fail:
            raise YoutubeClientError("播放列表页读取失败")
        return self._playlists

    def fetch_playlist_videos_flat(self, playlist_id):
        if playlist_id in self._fail:
            raise YoutubeClientError(f"{playlist_id} 读取失败")
        return self._flat.get(playlist_id, [])

    def probe_video(self, video_id):
        self.probed.append(video_id)
        if video_id in self._fail:
            raise YoutubeClientError(f"{video_id} 元数据失败")
        return self._probes.get(video_id, {"duration": 300, "is_live": False})


@pytest.fixture
def fake_client(monkeypatch):
    def install(client: FakeClient) -> FakeClient:
        monkeypatch.setattr(
            "app.services.youtube.client.default_client_factory", lambda: client
        )
        return client

    return install


def _video(video_id: str, title: str, *, duration=120, live=False, author="频道") -> ParsedVideo:
    return ParsedVideo(video_id=video_id, title=title, author=author,
                       duration=duration, is_live=live)


# --------------------------------------------------------------------------
# 1. 合并 + 直播丢弃
# --------------------------------------------------------------------------
async def test_sync_merges_three_sources_and_drops_live(db_factory, fake_client):
    client = fake_client(FakeClient(
        watch_later=PageResult(items=[_video("wl000000001", "稍后观看里的"), _video("live0000001", "直播", duration=None, live=True)]),
        liked=PageResult(items=[_video("ll000000001", "赞过的", duration=None)]),
        playlists=[ParsedPlaylist("PLself00001", "我的播放列表")],
        flat={"PLself00001": [_video("pl000000001", "列表里的"), _video("wl000000001", "重复的")]},
        probes={"ll000000001": {"duration": 240, "is_live": False}},
    ))

    with db_factory() as db:
        result = await favorites_service.sync_from_youtube(db)

    assert result["videos_total"] == 3
    assert result["skipped_live"] == 1
    assert result["partial"] is False
    assert client.probed == ["ll000000001"], "只有 LL 缺时长，其它不该补全"

    with db_factory() as db:
        rows = {item.remote_item_id: item for item in db.scalars(select(ContentItem)).all()}
        collections = {c.remote_collection_id: c for c in db.scalars(select(FavoriteCollection)).all()}
    assert set(rows) == {"wl000000001", "ll000000001", "pl000000001"}
    assert "live0000001" not in rows, "直播绝不能入库（duration=null 会被判成图文）"
    assert rows["ll000000001"].duration == 240
    assert rows["ll000000001"].content_kind == "video"
    assert rows["wl000000001"].duration == 120
    assert set(collections) == {"WL", "LL", "PLself00001"}
    assert collections["WL"].title == "稍后观看"
    assert collections["PLself00001"].title == "我的播放列表"


async def test_duplicate_video_is_linked_to_every_collection(db_factory, fake_client):
    fake_client(FakeClient(
        watch_later=PageResult(items=[_video("shared00001", "共享")]),
        playlists=[ParsedPlaylist("PLself00002", "列表")],
        flat={"PLself00002": [_video("shared00001", "共享")]},
    ))
    with db_factory() as db:
        await favorites_service.sync_from_youtube(db)

    with db_factory() as db:
        item = db.scalar(select(ContentItem))
        rels = item.collection_items
        assert len(rels) == 2
        assert {rel.collection.remote_collection_id for rel in rels} == {"WL", "PLself00002"}


# --------------------------------------------------------------------------
# 2. 补全失败 → 跳过，不写"时长 0"
# --------------------------------------------------------------------------
async def test_unresolved_duration_is_skipped_not_stored_as_note(db_factory, fake_client):
    fake_client(FakeClient(
        liked=PageResult(items=[_video("unknown0001", "拿不到时长", duration=None)]),
        fail=("unknown0001",),
    ))
    with db_factory() as db:
        result = await favorites_service.sync_from_youtube(db)

    assert result["unresolved_duration_count"] == 1
    assert result["is_complete"] is False
    with db_factory() as db:
        rows = db.scalars(select(ContentItem)).all()
    assert rows == [], "拿不到时长就不要写一条注定被判成图文的记录"


async def test_live_discovered_during_enrichment_is_dropped(db_factory, fake_client):
    fake_client(FakeClient(
        liked=PageResult(items=[_video("live0000002", "其实是直播", duration=None)]),
        probes={"live0000002": {"duration": None, "is_live": True}},
    ))
    with db_factory() as db:
        result = await favorites_service.sync_from_youtube(db)

    assert result["skipped_live"] == 1
    with db_factory() as db:
        assert db.scalars(select(ContentItem)).all() == []


# --------------------------------------------------------------------------
# 3. TTL：同一批视频不重复补全
# --------------------------------------------------------------------------
async def test_enrichment_respects_ttl(db_factory, fake_client):
    client = fake_client(FakeClient(
        liked=PageResult(items=[_video("ttl00000001", "TTL", duration=None)]),
        probes={"ttl00000001": {"duration": 500, "is_live": False}},
    ))
    with db_factory() as db:
        await favorites_service.sync_from_youtube(db)
    assert client.probed == ["ttl00000001"]

    with db_factory() as db:
        await favorites_service.sync_from_youtube(db)
    assert client.probed == ["ttl00000001"], "TTL 内第二次同步不该再打 YouTube"


# --------------------------------------------------------------------------
# 4. 部分失败
# --------------------------------------------------------------------------
async def test_partial_failure_still_persists_other_collections(db_factory, fake_client):
    fake_client(FakeClient(
        liked=PageResult(items=[_video("ok000000001", "能读到")]),
        fail=("WL",),
    ))
    with db_factory() as db:
        result = await favorites_service.sync_from_youtube(db)

    assert result["partial"] is True
    assert "WL" in result["errors"]
    assert result["videos_total"] == 1
    with db_factory() as db:
        assert db.scalar(select(ContentItem)).remote_item_id == "ok000000001"


async def test_everything_failing_raises_with_readable_message(db_factory, fake_client):
    fake_client(FakeClient(fail=("WL", "LL", "playlists")))
    with db_factory() as db, pytest.raises(RuntimeError) as excinfo:
        await favorites_service.sync_from_youtube(db)
    assert "YouTube 同步失败" in str(excinfo.value)


async def test_logged_out_client_is_rejected_before_any_work(db_factory, monkeypatch):
    class LoggedOut(FakeClient):
        is_logged_in = False

    monkeypatch.setattr("app.services.youtube.client.default_client_factory", lambda: LoggedOut())
    with db_factory() as db, pytest.raises(RuntimeError) as excinfo:
        await favorites_service.sync_from_youtube(db)
    assert "未登录" in str(excinfo.value)


# --------------------------------------------------------------------------
# 5. 客户端：HTML 提取与同意页
# --------------------------------------------------------------------------
def test_extract_initial_data_survives_nested_braces_and_escaped_quotes():
    from app.services.youtube.client import extract_initial_data

    html = (
        '<script>var ytInitialData = {"a":{"b":"}{\\"quote\\""},"c":[1,2,{"d":"}"}]};</script>'
        '<script>var other = 1;</script>'
    )
    assert extract_initial_data(html) == {"a": {"b": '}{"quote"'}, "c": [1, 2, {"d": "}"}]}


def test_extract_initial_data_raises_when_marker_missing():
    from app.services.youtube.client import extract_initial_data

    with pytest.raises(YoutubeClientError):
        extract_initial_data("<html>no data here</html>")


@pytest.mark.asyncio
async def test_consent_redirect_is_reported_as_such(tmp_path):
    state = tmp_path / "youtube_state.json"
    write_json(state, {"cookies": [SESSION_COOKIE]})
    client = YoutubeClient(state_path=state)

    async def fake_get(url):
        return "https://consent.youtube.com/m?continue=1", "<html>consent</html>"

    client._get = fake_get
    with pytest.raises(YoutubeClientError, match="Cookie"):
        await client.fetch_watch_later()


@pytest.mark.asyncio
async def test_missing_playlist_alert_becomes_an_actionable_error(tmp_path):
    state = tmp_path / "youtube_state.json"
    write_json(state, {"cookies": [SESSION_COOKIE]})
    client = YoutubeClient(state_path=state)

    async def fake_get(url):
        return "https://www.youtube.com/playlist?list=WL", (
            '<html><script>var ytInitialData = {"alerts":[{"alertRenderer":'
            '{"text":{"simpleText":"该播放列表不存在"}}}]};</script></html>'
        )

    client._get = fake_get
    with pytest.raises(YoutubeClientError, match="不存在"):
        await client.fetch_watch_later()


@pytest.mark.asyncio
async def test_client_without_session_reports_logged_out(tmp_path):
    state = tmp_path / "youtube_state.json"
    write_json(state, {"cookies": []})
    client = YoutubeClient(state_path=state)
    assert client.is_logged_in is False
