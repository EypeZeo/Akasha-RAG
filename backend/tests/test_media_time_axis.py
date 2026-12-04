"""YT-12（长音频分段转写）与 YT-13（时间轴入向量 metadata）的回归测试。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import media_service as media
from app.services.asr_service import ASRService
from app.services.chroma_service import ChromaService
from app.services.text_processing import RawSegment


# --------------------------------------------------------------------------
# 1. 媒体层：时长探测与分段
# --------------------------------------------------------------------------
def test_probe_duration_reads_ffmpeg_banner(tmp_path, monkeypatch):
    source = tmp_path / "a.mp3"
    source.write_bytes(b"x")
    stderr = "  Duration: 01:02:03.50, start: 0.000000, bitrate: 128 kb/s"
    monkeypatch.setattr(media, "_run_media_tool",
                        lambda command, timeout: SimpleNamespace(returncode=0, stderr=stderr))
    assert media.probe_audio_duration_seconds(source, "ffmpeg") == pytest.approx(3723.5)


def test_probe_duration_returns_none_when_unparsable(tmp_path, monkeypatch):
    source = tmp_path / "a.mp3"
    source.write_bytes(b"x")
    monkeypatch.setattr(media, "_run_media_tool",
                        lambda command, timeout: SimpleNamespace(returncode=0, stderr="nope"))
    assert media.probe_audio_duration_seconds(source, "ffmpeg") is None


def test_split_audio_produces_ordered_segments(tmp_path, monkeypatch):
    source = tmp_path / "long.mp3"
    source.write_bytes(b"x" * 300)
    monkeypatch.setattr(media, "_resolve_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(media, "probe_audio_duration_seconds", lambda path, ffmpeg=None: 1800.0)

    def fake_tool(command, timeout):
        target = Path(command[-1])
        target.write_bytes(b"chunk")
        return SimpleNamespace(returncode=0, stderr="Duration: 00:30:00.00")

    monkeypatch.setattr(media, "_run_media_tool", fake_tool)

    pieces = media.split_audio_for_asr(source, max_bytes=100, work_dir=tmp_path / "work")
    assert len(pieces) >= 3
    assert pieces[0][1] == 0.0
    assert [offset for _, offset in pieces] == sorted(offset for _, offset in pieces)
    assert all(path.is_file() for path, _ in pieces)


def test_split_audio_refuses_when_duration_unknown(tmp_path, monkeypatch):
    source = tmp_path / "long.mp3"
    source.write_bytes(b"x" * 300)
    monkeypatch.setattr(media, "_resolve_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(media, "probe_audio_duration_seconds", lambda path, ffmpeg=None: None)
    with pytest.raises(media.MediaPipelineError, match="无法读取时长"):
        media.split_audio_for_asr(source, max_bytes=100, work_dir=tmp_path / "work")


# --------------------------------------------------------------------------
# 2. ASR：短音频仍是一次调用，长音频分段并平移时间
# --------------------------------------------------------------------------
def _fake_asr_file(tmp_path: Path, name="audio.mp3") -> Path:
    path = tmp_path / name
    path.write_bytes(b"x" * 64)
    return path


def test_short_audio_keeps_the_single_call_path(tmp_path, monkeypatch):
    audio = _fake_asr_file(tmp_path)
    service = ASRService()
    calls = []

    def transcribe(path, cancel_check=None):
        calls.append(path)
        return ([RawSegment(text="短音频", start_ms=0, end_ms=1000, lang="")], "短音频")

    monkeypatch.setattr(service, "transcribe", transcribe)
    segments, text = service.transcribe_long_audio(audio)
    assert len(calls) == 1
    assert text == "短音频"
    assert segments[0].start_ms == 0


def test_long_audio_is_split_and_offsets_are_applied(tmp_path, monkeypatch):
    audio = _fake_asr_file(tmp_path)
    service = ASRService()
    monkeypatch.setattr(settings, "asr_max_audio_size_mb", 0.000001)
    monkeypatch.setattr(
        "app.services.media_service.split_audio_for_asr",
        lambda path, max_bytes, work_dir: [(tmp_path / "p1.mp3", 0.0), (tmp_path / "p2.mp3", 600.0)],
    )
    calls = []

    def transcribe(path, cancel_check=None):
        calls.append(path)
        return ([RawSegment(text=f"第{len(calls)}段", start_ms=1000, end_ms=2000, lang="")], f"第{len(calls)}段")

    monkeypatch.setattr(service, "transcribe", transcribe)
    segments, text = service.transcribe_long_audio(audio)

    assert len(calls) == 2, "长音频必须分段调用"
    assert [segment.text for segment in segments] == ["第1段", "第2段"]
    assert segments[0].start_ms == 1000
    assert segments[1].start_ms == 601_000, "第二段的时间轴必须按 600s 偏移"
    assert text == "第1段\n第2段"


def test_long_audio_cancellation_stops_between_pieces(tmp_path, monkeypatch):
    audio = _fake_asr_file(tmp_path)
    service = ASRService()
    monkeypatch.setattr(settings, "asr_max_audio_size_mb", 0.000001)
    monkeypatch.setattr(
        "app.services.media_service.split_audio_for_asr",
        lambda path, max_bytes, work_dir: [(tmp_path / "p1.mp3", 0.0), (tmp_path / "p2.mp3", 600.0)],
    )
    monkeypatch.setattr(
        service, "transcribe",
        lambda path, cancel_check=None: ([RawSegment(text="x", start_ms=0, end_ms=1, lang="")], "x"),
    )
    state = {"calls": 0}

    def cancel_check() -> bool:
        state["calls"] += 1
        return state["calls"] > 1

    with pytest.raises(RuntimeError, match="取消"):
        service.transcribe_long_audio(audio, cancel_check=cancel_check)


# --------------------------------------------------------------------------
# 3. 向量：start_sec 写入与数量校验
# --------------------------------------------------------------------------
class _FakeCollection:
    def __init__(self) -> None:
        self.metadatas: list[dict] = []

    def get(self, where=None, include=None):  # noqa: ARG002 - 替身
        return {"ids": []}

    def upsert(self, ids, embeddings, metadatas, documents):  # noqa: ARG002 - 替身
        self.metadatas.extend(metadatas)

    def delete(self, ids=None):  # noqa: ARG002 - 替身
        return None


def _service_with(platform: str = "youtube") -> tuple[ChromaService, _FakeCollection]:
    collection = _FakeCollection()
    service = object.__new__(ChromaService)
    service._collections = {platform: collection}
    return service, collection


def test_start_seconds_are_written_into_metadata():
    service, collection = _service_with()
    service.upsert_video_chunks(
        "dQw4w9WgXcQ", "标题", ["块一", "块二"], [[0.1], [0.2]],
        platform="youtube", part_id=0, part_index=0, start_seconds=[0.0, 42.5],
    )
    assert [m["start_sec"] for m in collection.metadatas] == [0.0, 42.5]


def test_start_seconds_length_must_match_chunks():
    service, _ = _service_with()
    with pytest.raises(ValueError, match="时间轴"):
        service.upsert_video_chunks(
            "dQw4w9WgXcQ", "标题", ["块一", "块二"], [[0.1], [0.2]],
            platform="youtube", start_seconds=[0.0],
        )


def test_chunks_without_time_axis_keep_the_old_metadata_shape():
    service, collection = _service_with("douyin")
    service.upsert_video_chunks("123", "标题", ["块"], [[0.1]], platform="douyin")
    assert "start_sec" not in collection.metadatas[0]


def test_transcribe_to_text_is_the_long_audio_entry_point(tmp_path, monkeypatch):
    """公共文本入口必须走分段逻辑——否则调用方一升级就悄悄退回"长音频整条失败"。"""
    audio = _fake_asr_file(tmp_path)
    service = ASRService()
    monkeypatch.setattr(settings, "asr_max_audio_size_mb", 0.000001)
    monkeypatch.setattr(
        "app.services.media_service.split_audio_for_asr",
        lambda path, max_bytes, work_dir: [(tmp_path / "p1.mp3", 0.0), (tmp_path / "p2.mp3", 600.0)],
    )
    calls: list[int] = []

    def transcribe(path, cancel_check=None):
        calls.append(len(calls))
        return ([RawSegment(text="片段", start_ms=0, end_ms=1000, lang="")], "片段")

    monkeypatch.setattr(service, "transcribe", transcribe)
    text = service.transcribe_to_text(audio)
    assert len(calls) == 2, "transcribe_to_text 必须为超限音频分段"
    assert text == "片段\n片段"
