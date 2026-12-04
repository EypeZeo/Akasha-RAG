"""字幕解析：WebVTT / YouTube json3 → 段落文本。

为什么单独一层
--------------
YouTube 的字幕（尤其是**自动字幕**）不是"一行一句话"：它是**滚动字幕**，
每条 cue 会把上一句再重复一遍（甚至重复半句），直接拼接会得到
"我我觉得得这个这个方案方案"这样的文本，向量化后语义噪声极大。

这里做三件事：
1. 解析（VTT / json3 两种容器）；
2. **去掉滚动重复**：若当前 cue 的文本以累积文本为前缀，只取新增部分；
3. 按停顿（> 1.5s）或长度（> 480 字）合并成段落，减少切块时的句子截断。

时间轴（``start``/``end``）保留下来：YT-13 要把起始秒数写进向量 metadata，
让回答能指回视频时间点。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

#: 段落合并阈值。
MAX_PARAGRAPH_CHARS = 480
PAUSE_BREAK_SECONDS = 1.5

_TIMESTAMP = re.compile(
    r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})[.,](?P<ms>\d{3})"
)
_CUE_TIMING = re.compile(
    r"^(?P<start>\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s*-->\s*(?P<end>\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})"
)
_TAG = re.compile(r"<[^>]+>")
_INLINE_TIMESTAMP = re.compile(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}>")


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str


def _seconds(value: str) -> float:
    match = _TIMESTAMP.search(value.strip())
    if not match:
        # VTT 允许省略小时：``00:01.500``
        parts = value.strip().replace(",", ".").split(":")
        try:
            numbers = [float(part) for part in parts]
        except ValueError:
            return 0.0
        total = 0.0
        for number in numbers:
            total = total * 60 + number
        return total
    return (
        int(match.group("h")) * 3600
        + int(match.group("m")) * 60
        + int(match.group("s"))
        + int(match.group("ms")) / 1000
    )


def _clean_cue_text(lines: list[str]) -> str:
    text = " ".join(line.strip() for line in lines if line.strip())
    text = _INLINE_TIMESTAMP.sub("", text)
    text = _TAG.sub("", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&nbsp;", " ").replace("&#39;", "'").replace("&quot;", '"')
    return re.sub(r"\s+", " ", text).strip()


def parse_vtt(payload: str) -> list[Cue]:
    """解析 WebVTT。忽略 NOTE/STYLE/REGION 块与 ``WEBVTT`` 头。"""
    cues: list[Cue] = []
    block: list[str] = []
    for raw in payload.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            if block:
                cue = _cue_from_block(block)
                if cue:
                    cues.append(cue)
                block = []
            continue
        if line.startswith(("WEBVTT", "NOTE", "STYLE", "REGION", "X-TIMESTAMP-MAP")):
            continue
        block.append(line)
    if block:
        cue = _cue_from_block(block)
        if cue:
            cues.append(cue)
    return cues


def _cue_from_block(lines: list[str]) -> Cue | None:
    for index, line in enumerate(lines):
        match = _CUE_TIMING.match(line.strip())
        if match:
            text = _clean_cue_text(lines[index + 1:])
            if not text:
                return None
            return Cue(start=_seconds(match.group("start")), end=_seconds(match.group("end")), text=text)
    return None


def parse_json3(payload: str) -> list[Cue]:
    """解析 YouTube 的 ``json3`` 字幕事件流。"""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return []
    cues: list[Cue] = []
    for event in data.get("events") or []:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs") or []
        # json3 的 segs 是**同一个句子被切成多段**（常见于 CJK），必须直接拼接：
        # 用空格连接会得到"你好 ，世界"，中文里这是错字级的噪声。
        raw = "".join(str(seg.get("utf8") or "") for seg in segs if isinstance(seg, dict))
        text = _clean_cue_text([raw])
        if not text:
            continue
        start = float(event.get("tStartMs") or 0) / 1000
        duration = float(event.get("dDurationMs") or 0) / 1000
        cues.append(Cue(start=start, end=start + duration, text=text))
    return cues


def parse_subtitle(payload: str, ext: str) -> list[Cue]:
    """按扩展名选解析器；未知格式返回空（调用方据此回退到 ASR）。"""
    if ext in ("json3", "json"):
        return parse_json3(payload)
    if ext in ("vtt", "webvtt"):
        return parse_vtt(payload)
    return []


def _overlap_suffix_prefix(previous: str, text: str, min_length: int = 6) -> int:
    """``previous`` 的后缀与 ``text`` 的前缀最长重叠长度。"""
    limit = min(len(previous), len(text))
    for size in range(limit, min_length - 1, -1):
        if previous[-size:] == text[:size]:
            return size
    return 0


def dedupe_rolling(cues: list[Cue]) -> list[Cue]:
    """去掉自动字幕的滚动重复。

    YouTube 自动字幕有两种重复形态，都需要处理：

    1. **整段前缀重复**：cue N 的文本 = cue N-1 的全部文本 + 新一句；
    2. **尾部重叠**：cue N 的文本以 cue N-1 的最后几个词开头（英文尤其常见）。

    历史实现只按"整段前缀"判断，而我又一度加了"逐句比对"——那会把正常内容
    也当重复删掉（同一句"内容内容…"在上一段出现过就被整句丢弃），导致一条
    20 段字幕最后只剩 310 个字符。现在只做**连续边界重叠**判定：上一段结尾
    与当前段开头重合的部分才删，不跨句扫全场。
    """
    result: list[Cue] = []
    previous = ""
    for cue in cues:
        text = cue.text
        if not text:
            continue
        if previous and text == previous:
            continue
        if previous:
            if text.startswith(previous):
                text = text[len(previous):].strip()
            else:
                overlap = _overlap_suffix_prefix(previous, text)
                if overlap:
                    text = text[overlap:].strip()
        previous = cue.text
        if text:
            result.append(Cue(start=cue.start, end=cue.end, text=text))
    return result


def merge_segments(cues: list[Cue], *, max_chars: int = MAX_PARAGRAPH_CHARS,
                   pause: float = PAUSE_BREAK_SECONDS) -> list[Segment]:
    """按停顿/长度合并成段落，保留时间范围。"""
    segments: list[Segment] = []
    buffer: list[str] = []
    start = end = 0.0
    for cue in cues:
        if buffer and (cue.start - end > pause or sum(len(part) for part in buffer) >= max_chars):
            segments.append(Segment(start=start, end=end, text=" ".join(buffer).strip()))
            buffer = []
        if not buffer:
            start = cue.start
        buffer.append(cue.text)
        end = cue.end
    if buffer:
        segments.append(Segment(start=start, end=end, text=" ".join(buffer).strip()))
    return [segment for segment in segments if segment.text]


def render_text(cues: list[Cue]) -> str:
    """去重 + 合并后的正文（段落之间空行分隔）。"""
    segments = merge_segments(dedupe_rolling(cues))
    return "\n\n".join(segment.text for segment in segments)


def parse_to_text(payload: str, ext: str) -> tuple[str, list[Segment]]:
    """一次拿到"可用于切块的文本"和"带时间轴的段落"。"""
    cues = parse_subtitle(payload, ext)
    if not cues:
        return "", []
    segments = merge_segments(dedupe_rolling(cues))
    return "\n\n".join(segment.text for segment in segments), segments
