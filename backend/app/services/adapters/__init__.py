"""
平台适配器包

两套契约并存，职责明确：

* ``BasePlatformAdapter``（``base.py``）：登录 + 收藏夹 + 正文的**全量**契约，
  目前仍无生产调用者（v4 D1），保留给"适配器彻底接管采集"这个未来决定；
* ``TranscriptProvider``（``transcript.py``）：**正文提取**的窄契约，
  是流水线真正调用的那一层（``get_transcript_provider``）。

新平台要接正文，实现后者即可；不要在两个契约里各写一份提取逻辑。
"""
from app.services.adapters.base import (
    AuthStatus,
    BasePlatformAdapter,
    PlatformCollection,
    PlatformItem,
    PlatformItemPart,
    QRCodeInfo,
    QRCheckResult,
)
from app.services.adapters.factory import get_adapter, list_supported_platforms
from app.services.adapters.transcript import (
    PartTranscript,
    TranscriptPart,
    TranscriptProvider,
    TranscriptRequest,
    TranscriptResult,
)
from app.services.adapters.transcript_registry import (
    get_transcript_provider,
    registered_transcript_platforms,
)

__all__ = [
    "AuthStatus",
    "BasePlatformAdapter",
    "PartTranscript",
    "PlatformCollection",
    "PlatformItem",
    "PlatformItemPart",
    "QRCodeInfo",
    "QRCheckResult",
    "TranscriptPart",
    "TranscriptProvider",
    "TranscriptRequest",
    "TranscriptResult",
    "get_adapter",
    "get_transcript_provider",
    "list_supported_platforms",
    "registered_transcript_platforms",
]
