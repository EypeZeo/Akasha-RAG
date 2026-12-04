"""字幕解析（``services/subtitles/vtt.py``）的契约测试。

自动字幕是**滚动字幕**：每条 cue 会把上一句再重复一遍。直接拼接会得到
"我我觉得得这个这个方案方案"——向量化后全是噪声。这里锁定四件事：

1. VTT / json3 两种容器都能解析；
2. 行内时间戳与 ``<c>`` 之类的标签必须剥掉；
3. 滚动重复必须去掉（前缀重复与逐句重复两种形态）；
4. 段落合并按停顿与长度切分，时间轴保持单调。
"""
from __future__ import annotations

import pytest

from app.services.subtitles.vtt import (
    Cue,
    dedupe_rolling,
    merge_segments,
    parse_json3,
    parse_subtitle,
    parse_to_text,
    parse_vtt,
    render_text,
)

VTT = """WEBVTT
Kind: captions
Language: en

00:00:00.000 --> 00:00:02.000
Hello there.

00:00:02.000 --> 00:00:04.500
Hello there. This is a test.

00:00:04.500 --> 00:00:07.000
This is a test. With a second line.

00:00:09.000 --> 00:00:11.000
<c>And</c> <00:00:09.500>a new <b>paragraph</b>.
"""


def test_parse_vtt_skips_header_and_keeps_cues():
    cues = parse_vtt(VTT)
    assert [cue.text for cue in cues] == [
        "Hello there.",
        "Hello there. This is a test.",
        "This is a test. With a second line.",
        "And a new paragraph.",
    ]
    assert cues[0].start == 0.0
    assert cues[1].end == 4.5


def test_parse_vtt_strips_inline_timestamps_and_tags():
    cues = parse_vtt(VTT)
    assert "<c>" not in cues[-1].text
    assert "00:00:09.500" not in cues[-1].text
    assert cues[-1].text.startswith("And a new")


def test_rolling_duplicates_are_removed():
    text = render_text(parse_vtt(VTT))
    # "Hello there." 只在开头出现一次；"This is a test." 也只出现一次
    assert text.count("Hello there") == 1
    assert text.count("This is a test") == 1
    assert "And a new paragraph" in text


def test_identical_consecutive_cues_collapse():
    cues = parse_vtt("""WEBVTT

00:00:00.000 --> 00:00:01.000
same line

00:00:01.000 --> 00:00:02.000
same line
""")
    assert render_text(cues).count("same line") == 1


def test_merge_segments_breaks_on_pause_and_keeps_time_order():
    cues = parse_vtt(VTT)
    segments = merge_segments(dedupe_rolling(cues))
    assert len(segments) >= 2, "9 秒处的停顿应该切段"
    starts = [segment.start for segment in segments]
    assert starts == sorted(starts)


def test_merge_segments_breaks_on_length():
    cues = [Cue(start=float(index), end=float(index) + 1, text="x" * 300) for index in range(5)]
    segments = merge_segments(cues, max_chars=480)
    assert len(segments) >= 3


def test_parse_json3_events():
    payload = (
        '{"events":[{"tStartMs":0,"dDurationMs":2000,"segs":[{"utf8":"你好"},{"utf8":"，世界"}]},'
        '{"tStartMs":2000,"dDurationMs":1000,"segs":[{"utf8":"第二句"}]}]}'
    )
    cues = parse_json3(payload)
    assert [cue.text for cue in cues] == ["你好，世界", "第二句"]
    assert cues[1].start == 2.0


def test_parse_subtitle_dispatches_on_extension():
    assert parse_subtitle(VTT, "vtt")
    assert parse_subtitle('{"events":[]}', "json3") == []
    assert parse_subtitle(VTT, "srv3") == []


def test_parse_to_text_returns_text_and_segments():
    text, segments = parse_to_text(VTT, "vtt")
    assert "Hello there" in text
    assert segments and segments[0].end >= segments[0].start


@pytest.mark.parametrize("payload,ext", [("", "vtt"), ("not a subtitle", "json3")])
def test_garbage_payload_is_empty_not_an_exception(payload, ext):
    text, segments = parse_to_text(payload, ext)
    assert text == ""
    assert segments == []


def test_dedupe_never_deletes_distinct_sentences_that_share_phrases():
    """回归：曾把"同一句在上一段出现过"当成重复整句删掉，20 段字幕只剩 310 字。

    真实字幕里相邻两句共享固定短语（口头禅、术语）很常见，只有**边界重叠**
    才是重复，内部重复必须保留。
    """
    vtt = "WEBVTT\n\n" + "\n\n".join(
        f"00:00:{index:02d}.000 --> 00:00:{index + 1:02d}.000\n第 {index} 段。" + "内容" * 40
        for index in range(6)
    )
    text = render_text(parse_vtt(vtt))
    for index in range(6):
        assert f"第 {index} 段。" in text, f"第 {index} 段被误删"
    assert len(text) > 6 * 80
