"""正文提取契约：``TranscriptResult`` 与 ``TranscriptProvider``。

为什么需要它
------------
``knowledge_service.process_one_video`` 里的分支历史长这样：

.. code-block:: python

    elif item_platform == "bilibili":   # ← 平台名硬编码在流水线里
        ...分P、字幕、ASR、取消、aclose 全写在这个 if 里...
    else:
        ...抖音音频 ASR（后来才补上能力门禁）...

后果有两个，第二个更严重：

1. 每加一个平台就要在流水线里再插一个 ``elif``，而流水线是 1093 行的函数体；
2. **"字幕优先"这件事没有承载结构**。B 站那条分支之所以能先字幕后 ASR，
   是因为它整段写死在 ``if`` 里；新平台没有地方表达同样的意图，只能落进
   ``else`` 的音频 ASR——等于把免费的官方字幕换成付费语音识别。

本模块把"某个平台怎么把正文取出来"变成一个**返回值有结构的契约**：
``TranscriptResult`` 带每个分P的文本与**来源**，于是：

* 流水线只按能力派发，不再认识任何平台名（``get_transcript_provider``）；
* 来源归因能逐分P写真实值，而不是全仓库只能写 ``unknown``；
* 取消是一个显式字段（``cancelled``），不会被误当成失败写进 ``failed``。

与 ``base.py`` 的关系
--------------------
``BasePlatformAdapter`` 是"登录 + 收藏夹 + 正文"的全量契约，至今**没有任何生产
调用者**（v4 D1）。本模块是它的**正文子集**，也是唯一会被流水线调用的部分；
登录与收藏夹同步继续留在各 ``*_collector.py`` / ``bilibili/client.py`` 里。
这样 adapter 层第一次真正接上线，而不会顺手把登录也搬一遍。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable

#: 来源取值。与 ``models.entities`` 的 ``TRANSCRIPT_SOURCE_*`` 保持一致；
#: 这里只声明"提取器可以声称什么"，不重复定义常量值。
SOURCE_SUBTITLE_MANUAL = "subtitle_manual"
SOURCE_SUBTITLE_AUTO = "subtitle_auto"
SOURCE_AUDIO_ASR = "audio_asr"
SOURCE_UNKNOWN = "unknown"


@dataclass(frozen=True)
class TranscriptPart:
    """一个分P/分集的元数据快照（由流水线从数据库读出后传入，提取器不碰 DB）。"""

    content_part_id: int
    remote_part_id: str
    part_index: int
    part_title: str = ""
    duration: int = 0


@dataclass(frozen=True)
class TranscriptSegment:
    """带时间轴的一句话。

    YouTube 的字幕天然带时间轴；ASR 也返回带毫秒的片段。保留它，是为了让
    回答能指回视频时间点（YT-13）——流水线会把 ``start`` 写进向量 metadata。
    """

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class PartTranscript:
    """单个分P的提取结果。``source`` 必须是本模块声明的取值之一。"""

    content_part_id: int
    text: str
    source: str = SOURCE_UNKNOWN
    segments: tuple[TranscriptSegment, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class TranscriptRequest:
    """一次正文提取所需的全部输入。

    ``cancel_check`` 由流水线提供：命中时提取器**抛**
    ``TranscriptionCancelled``，或提前返回并把 ``cancelled`` 置真——
    两种方式都允许，但都不得把取消写成"失败"。
    """

    platform: str
    remote_item_id: str
    title: str
    parts: tuple[TranscriptPart, ...] = ()
    cancel_check: Callable[[], bool] | None = None
    checkpoint_text: str = ""


@dataclass(frozen=True)
class TranscriptResult:
    """一次正文提取的结果。

    :param text: 合并后的正文（用于整条内容的向量化/统计）
    :param source: 整条内容的主来源；逐分P的真实来源见 ``parts``
    :param parts: 逐分P结果；为空表示"这条内容只有一个正文，没有分P"
    :param cancelled: 是否因取消而提前结束；为真时流水线走 pending 回退
    """

    text: str
    source: str = SOURCE_UNKNOWN
    parts: tuple[PartTranscript, ...] = field(default_factory=tuple)
    cancelled: bool = False


class TranscriptProvider(ABC):
    """某平台的正文提取器。

    实现者必须只做"取正文"，不做入库、不写数据库、不改 ``IngestionItem`` 状态：
    这些是流水线的职责，混进来就会产生第二套状态机。
    """

    #: 用户可见的形态标签，用于进度文案（例如 B 站显示"B站视频"）。
    type_tag: str = "视频"

    @property
    @abstractmethod
    def platform(self) -> str:
        """平台 id，必须与 ``platform_registry`` 登记的一致。"""

    @abstractmethod
    async def fetch(self, request: TranscriptRequest) -> TranscriptResult:
        """提取正文。

        :raises RuntimeError: 正文不足或缺少必要元数据时抛出（消息可直接展示）
        """
