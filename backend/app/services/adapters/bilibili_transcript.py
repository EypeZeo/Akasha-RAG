"""B 站正文提取器：把原先写死在流水线里的那段 ``elif`` 搬进契约实现。

行为逐项保留（这是重构，不是改行为）：

* 分P为空 → ``RuntimeError("B站视频缺少分P元数据，请先重新同步收藏夹")``；
* **一次** ``asyncio.run`` 里顺序处理全部分P——历史实现就是这么做的，
  每个分P各开一次事件循环会让 ``bilibili_client`` 反复新建/悬空 AsyncClient（BUG-04）；
* 取消：命中 ``cancel_check`` 或抛出 ``TranscriptionCancelled`` 时停止，
  返回 ``cancelled=True``，由流水线走 pending 回退（**不能**写成 failed）；
* 无论成功还是取消，``finally`` 里都 ``await bilibili_client.aclose()``；
* 正文仍是各分P文本用空行连接；
* 来源仍只能写 ``unknown``——``fetch_transcript()`` 只返回一个 ``str``，
  它内部把"官方/AI 字幕"和"DASH 音频 ASR"两条路径合并了，调用方无法区分。
  **不猜**，就是本契约的第一条纪律。
"""
from __future__ import annotations

from app.services.adapters.transcript import (
    SOURCE_UNKNOWN,
    PartTranscript,
    TranscriptProvider,
    TranscriptRequest,
    TranscriptResult,
)


class BilibiliTranscriptProvider(TranscriptProvider):
    """B 站：字幕优先 → DASH 音频 ASR 兜底（顺序由 content_fetcher 决定）。"""

    type_tag = "B站视频"

    @property
    def platform(self) -> str:
        return "bilibili"

    async def fetch(self, request: TranscriptRequest) -> TranscriptResult:
        from app.services.bilibili.client import bilibili_client
        from app.services.bilibili.content_fetcher import (
            TranscriptionCancelled,
            bilibili_content_fetcher,
        )

        if not request.parts:
            raise RuntimeError(f"{self.type_tag}缺少分P元数据，请先重新同步收藏夹")

        def _cancel_check() -> bool:
            return bool(request.cancel_check()) if request.cancel_check else False

        collected: list[PartTranscript] = []
        cancelled = False
        try:
            for part in request.parts:
                if _cancel_check():
                    cancelled = True
                    break
                try:
                    text = await bilibili_content_fetcher.fetch_transcript(
                        bvid=request.remote_item_id,
                        cid=int(part.remote_part_id),
                        title=request.title,
                        part_title=part.part_title,
                        cancel_check=_cancel_check,
                    )
                except TranscriptionCancelled:
                    cancelled = True
                    break
                collected.append(
                    PartTranscript(
                        content_part_id=part.content_part_id,
                        text=text,
                        source=SOURCE_UNKNOWN,
                    )
                )
        finally:
            await bilibili_client.aclose()

        return TranscriptResult(
            text="\n\n".join(item.text for item in collected),
            source=SOURCE_UNKNOWN,
            parts=tuple(collected),
            cancelled=cancelled,
        )
