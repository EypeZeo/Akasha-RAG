"""``youtube/page_parser.py`` 的契约测试（纯数据，无网络）。

每条断言都对应一个实测到的事实：

* WL 用 ``playlistVideoRenderer`` 且**自带时长**；LL 用 ``lockupViewModel`` 且**没有时长**
  （C5）——两种结构都必须解析出来，否则另一类会静默变成"空收藏夹"；
* 空列表与"结构无法识别"必须**分得开**（D-yt-2）；
* ``/feed/playlists`` 会把 WL/LL 也列出来，必须排除（D-yt-3）。
"""
from __future__ import annotations

import pytest

from app.services.youtube.page_parser import (
    ParsedPlaylist,
    ParsedVideo,
    YoutubeParseError,
    collection_title,
    page_alerts,
    parse_duration_seconds,
    parse_playlists,
    parse_video_items,
)


def _renderer_video(video_id: str, title: str, *, length_seconds="2983", length_text="49:43",
                    author="频道A", live=False) -> dict:
    node = {
        "videoId": video_id,
        "title": {"runs": [{"text": title}]},
        "shortBylineText": {"runs": [{"text": author}]},
        "lengthText": {"simpleText": length_text},
        "index": {"simpleText": "1"},
        "isPlayable": True,
    }
    if length_seconds is not None:
        node["lengthSeconds"] = length_seconds
    if live:
        node["thumbnailOverlays"] = [{"thumbnailOverlayTimeStatusRenderer": {
            "style": "LIVE", "text": {"simpleText": "LIVE"}}}]
    return {"playlistVideoRenderer": node}


def _lockup_video(video_id: str, title: str, *, author="频道B", duration_text=None) -> dict:
    parts = [{"text": {"content": author}}]
    if duration_text:
        parts.append({"text": {"content": duration_text}})
    return {"lockupViewModel": {
        "contentId": video_id,
        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
        "contentImage": {"collectionThumbnailViewModel": {}},
        "metadata": {"lockupMetadataViewModel": {
            "title": {"content": title},
            "metadata": {"contentMetadataViewModel": {"metadataRows": [{"metadataParts": parts}]}},
        }},
    }}


def _lockup_playlist(playlist_id: str, title: str) -> dict:
    return {"lockupViewModel": {
        "contentId": playlist_id,
        "contentType": "LOCKUP_CONTENT_TYPE_PLAYLIST",
        "metadata": {"lockupMetadataViewModel": {"title": {"content": title}}},
    }}


def _page(*nodes: dict) -> dict:
    return {
        "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [
            {"tabRenderer": {"content": {"sectionListRenderer": {"contents": list(nodes)}}}}
        ]}},
        "header": {"playlistHeaderRenderer": {"title": {"simpleText": "收藏"}}},
    }


# --------------------------------------------------------------------------
# 1. 时长解析：不允许把"不认识"变成 0
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("49:43", 2983),
    ("1:02:03", 3723),
    ("19", 19),
    (19, 19),
    (None, None),
    ("", None),
    ("LIVE", None),
    ("-5", None),
    (0, None),
])
def test_parse_duration_seconds(raw, expected):
    assert parse_duration_seconds(raw) == expected


# --------------------------------------------------------------------------
# 2. 两种渲染结构
# --------------------------------------------------------------------------

def test_playlist_renderer_items_carry_duration_and_author():
    items = parse_video_items(_page(_renderer_video("dQw4w9WgXcQ", "第一个"), _renderer_video("abc12345678", "第二个")))
    assert [item.video_id for item in items] == ["dQw4w9WgXcQ", "abc12345678"]
    assert items[0].duration == 2983
    assert items[0].author == "频道A"
    assert items[0].is_live is False


def test_lockup_items_are_parsed_even_without_duration():
    """LL 页面没有时长：解析器必须照样给出条目，把 None 如实传下去。"""
    items = parse_video_items(_page(_lockup_video("SH111111111", "锁定的视频")))
    assert len(items) == 1
    assert items[0].video_id == "SH111111111"
    assert items[0].duration is None
    assert items[0].author == "频道B"


def test_live_items_are_flagged_in_both_shapes():
    live_renderer = parse_video_items(_page(_renderer_video("live1234567", "直播中", live=True)))
    assert live_renderer[0].is_live is True

    lockup_live = {"lockupViewModel": {
        "contentId": "liveabcdefg",
        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
        "contentImage": {"thumbnailOverlayBadgeViewModel": {"thumbnailBadges": [
            {"thumbnailBadgeViewModel": {"text": "LIVE"}}]}},
        "metadata": {"lockupMetadataViewModel": {"title": {"content": "直播"}}},
    }}
    assert parse_video_items(_page(lockup_live))[0].is_live is True


def test_mixed_page_dedupes_by_video_id_preserving_order():
    items = parse_video_items(_page(
        _renderer_video("dupdupdupdu", "A"),
        _lockup_video("dupdupdupdu", "A（另一视图）"),
        _lockup_video("other000001", "B"),
    ))
    assert [item.video_id for item in items] == ["dupdupdupdu", "other000001"]


# --------------------------------------------------------------------------
# 3. 空列表 vs 结构无法识别
# --------------------------------------------------------------------------

def test_page_with_only_an_alert_is_a_legit_empty_list():
    page = {"alerts": [{"alertRenderer": {"text": {"simpleText": "系统已隐藏 1 个无法播放的视频"}}}]}
    assert parse_video_items(page) == []
    assert page_alerts(page) == ["系统已隐藏 1 个无法播放的视频"]


def test_unknown_structure_raises_instead_of_reporting_an_empty_list():
    with pytest.raises(YoutubeParseError):
        parse_video_items({"contents": {"somethingNewRenderer": {}}})
    with pytest.raises(YoutubeParseError):
        parse_playlists({"contents": {"somethingNewRenderer": {}}})


# --------------------------------------------------------------------------
# 4. 播放列表枚举
# --------------------------------------------------------------------------

def test_playlists_exclude_watch_later_and_liked():
    page = _page(
        _lockup_playlist("LL", "赞过的视频"),
        _lockup_playlist("WL", "稍后观看"),
        _lockup_playlist("PLabcdefghijkl", "自建列表"),
    )
    playlists = parse_playlists(page)
    assert [p.playlist_id for p in playlists] == ["PLabcdefghijkl"]
    assert isinstance(playlists[0], ParsedPlaylist)


def test_playlists_dedupe_repeated_entries():
    page = _page(_lockup_playlist("PLsame", "列表"), _lockup_playlist("PLsame", "列表"))
    assert [p.playlist_id for p in parse_playlists(page)] == ["PLsame"]


def test_system_collection_titles():
    assert collection_title("WL") == "稍后观看"
    assert collection_title("LL") == "赞过的视频"
    assert collection_title("PLxyz") == ""
    assert isinstance(ParsedVideo("x", "t"), ParsedVideo)
