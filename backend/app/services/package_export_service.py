"""知识库包（``.akasha``）导出。

包结构（``.akasha`` 就是一个普通 zip）::

    manifest.json
    db/items.jsonl
    media/{platform}/{item_id}.{ext}      可选，默认不含
    transcripts/{platform}/{item_id}.md
    vectors/{platform}.jsonl              可选

设计约束与理由
--------------
**流式写盘**：向量可能上百 MB，``chroma_service.export_vectors()`` 一次只给一个
平台，所以这里也是"逐平台取 → 写 → 释放"。整个包绝不在内存里拼成 bytes 再写，
``zipfile.ZipFile.open(..., "w")`` 逐块写入，sha256 在写入边算。

**可复现**：同一条目名只写一次；条目按名字排序后分组写入；``json`` 一律
``ensure_ascii=False`` + ``sort_keys=True``；zip 条目的时间戳固定为 1980-01-01
（zip 格式下限）而不是当前时间。于是同一份数据两次导出，除
``manifest.exported_at`` 外逐字节一致——差异只来自数据本身。

**条目名安全**：zip 里的名字是字符串而不是路径，``..``、``/`` 开头、反斜杠都能
出现在"合法"压缩包里。导出的每一个条目名都由本模块自己拼（平台 id 走注册表
规范化，作品 id / 媒体相对路径走 :func:`_safe_path_segment`），绝不复用数据库里
的自由文本（例如收藏夹标题）当文件名。

**只读**：只 ``select``，不 commit、不 flush、不碰向量库的写接口。

**空正文也写文件**：正文为空时写占位符而不是跳过——否则导入端无法区分
"包里没有这个文件"和"这条内容确实没有正文"。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from sqlalchemy import select

from app.core.config import settings
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
    MediaAsset,
)
from app.services.export_common import display_author, display_link
from app.services.platform_registry import supported_platforms, try_get_platform

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

#: 包里唯一允许省略 sha256 的条目（它自己记录别人的哈希）。
MANIFEST_NAME = "manifest.json"

#: 正文为空时写入的占位符。导入端**不会**读这个字符串，它只是给人看的；
#: 真正的正文以 ``db/items.jsonl`` 的 ``ingestion.transcript_text`` 为准。
EMPTY_TRANSCRIPT_PLACEHOLDER = "（无正文）"

#: zip 条目时间戳固定值。用当前时间会让两次导出逐字节不同，而条目时间戳对
#: 知识库包没有任何意义。1980-01-01 是 zip/msdos 格式能表示的最小值。
_FIXED_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)

#: 流式读写的块大小（媒体文件直接搬运时用）。
_CHUNK_SIZE = 1024 * 1024

#: SQLite 的绑定参数上限是 32766（老版本 999），``IN (...)`` 分批以免大库炸掉。
_IN_CLAUSE_CHUNK = 500

#: 拼接条目名时单个路径段的最大长度（避免超长 id 把 Windows 路径顶爆）。
_MAX_SEGMENT_LENGTH = 120

#: Windows 上非法、以及会被当成路径分隔符的字符。
_UNSAFE_NAME_CHARS = set('/\\:*?"<>|')


class PackageExportError(RuntimeError):
    """导出失败（消息可直接展示给用户）。"""


# ----------------------------------------------------------------------
# 序列化 / 哈希 / 命名
# ----------------------------------------------------------------------
def _dump_json(payload: Any) -> bytes:
    """``ensure_ascii=False`` + ``sort_keys=True`` 的确定性 JSON（UTF-8 bytes）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _safe_path_segment(raw: str, *, fallback: str) -> str:
    """把一个自由文本字段变成单层安全的文件名片段。

    数据库里的 ``remote_item_id`` 是平台给的字符串，没有形态约束：它可能带
    ``/``、``..``、冒号，甚至整个是 ``..``。这里只做"变成单层名字"这一件事：

    * 非法字符 → ``_``，于是 ``a/b`` 不会再产生一层目录、``..\\..`` 也不会；
    * 去掉首尾的 ``.`` 和空格（Windows 不允许结尾点/空格，且 ``..`` 会退化）；
    * 结果为空或仍是 ``..`` → 用调用方给的 fallback（含条目主键）。
    """
    text = str(raw or "")
    cleaned = "".join(
        "_" if ch in _UNSAFE_NAME_CHARS or ord(ch) < 32 else ch for ch in text
    )
    cleaned = cleaned.strip(". ")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:_MAX_SEGMENT_LENGTH]


def _safe_relative_path(raw: str) -> str | None:
    """把 ``media_assets.path`` 写成安全的相对 POSIX 路径；不安全返回 None。

    绝对路径、盘符、``..`` 一律拒绝（返回 None 让调用方记 warning 并跳过），而不是
    就地"修好"——媒体路径是数据库里的既有事实，猜它比跳过它危险。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    normalised = text.replace("\\", "/")
    if normalised.startswith("/") or normalised.startswith("~"):
        return None
    if len(normalised) >= 2 and normalised[1] == ":":
        return None
    parts: list[str] = []
    for part in normalised.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def _normalise_exported_at(now: datetime.datetime | None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        # 无时区的注入值按 UTC 解释：manifest 要求带偏移量的 ISO 8601。
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def _resolve_platforms(platforms: Sequence[str] | None) -> tuple[str, ...]:
    """把用户输入的平台列表规范成注册表里的 canonical id（排序、去重）。"""
    if platforms is None:
        return tuple(sorted(supported_platforms()))
    if isinstance(platforms, str):  # 单平台字符串不该被逐字符拆开
        candidates: Sequence[str] = [platforms]
    else:
        candidates = platforms
    resolved: list[str] = []
    for raw in candidates:
        facts = try_get_platform(raw)
        if facts is None:
            raise PackageExportError(f"未登记的平台：{raw!r}")
        if facts.platform not in resolved:
            resolved.append(facts.platform)
    if not resolved:
        raise PackageExportError("没有指定要导出的平台")
    return tuple(sorted(resolved))


def _embedding_facts() -> tuple[str, int]:
    """导出时的 Embedding 模型与维度。

    维度只有一处声明（``llm_service.EMBEDDING_DIMENSION``），这里不复制常量：
    复制出来的第二个数会在换模型时静默过期，而导入端正是靠这两个值决定
    "复用包里的向量"还是"只导文本、重算向量"。
    """
    from app.services.llm_service import EMBEDDING_DIMENSION

    return settings.embedding_model, int(EMBEDDING_DIMENSION)


def _app_version() -> str:
    from app._version import __version__

    return __version__


def _chunked(values: Sequence[Any], size: int = _IN_CLAUSE_CHUNK) -> Iterator[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


# ----------------------------------------------------------------------
# 只读快照
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class _SnapshotItem:
    platform: str
    remote_item_id: str
    #: ``None`` = 没有写出 Markdown（清洗后重名），条目仍在 items.jsonl 里。
    entry_name: str | None
    row: dict[str, Any]
    transcript_markdown: str


@dataclass(frozen=True)
class _SnapshotMedia:
    entry_name: str
    path: Path
    source: str


@dataclass(frozen=True)
class _Snapshot:
    items: tuple[_SnapshotItem, ...]
    collections: int
    parts: int
    media: tuple[_SnapshotMedia, ...]
    warnings: tuple[str, ...]


def _pick_ingestion(rows: list[IngestionItem]) -> IngestionItem | None:
    """一条内容可能有多条入库记录（换了 pipeline_version / fingerprint）。

    选取规则必须是确定的，否则同一份数据两次导出会挑到不同的记录：正文最长者
    优先，长度相同则取 id 最小者（``rows`` 已按 id 排序，先到者胜）。
    """
    best: IngestionItem | None = None
    for row in rows:
        if best is None or len(row.transcript_text or "") > len(best.transcript_text or ""):
            best = row
    return best


def _render_transcript_markdown(
    item: ContentItem,
    ingestion: IngestionItem | None,
) -> str:
    """单条内容的 Markdown 转写文件。正文为空时写占位符，不跳过文件。"""
    raw_text = (ingestion.transcript_text or "") if ingestion is not None else ""
    body = raw_text if raw_text.strip() else EMPTY_TRANSCRIPT_PLACEHOLDER
    status = (ingestion.status or "") if ingestion is not None else ""
    lines = [
        f"# {item.title or item.remote_item_id}",
        "",
        f"- 平台：{item.platform}",
        f"- 作者：{display_author(item)}",
        f"- 链接：{display_link(item)}",
        f"- 作品ID：{item.remote_item_id}",
        f"- 入库状态：{status or '（无）'}",
        "",
        "## 正文",
        "",
        body,
        "",
    ]
    return "\n".join(lines)


def _read_snapshot(
    factory,
    scope: tuple[str, ...],
    *,
    include_media: bool,
) -> _Snapshot:
    """一次性读出这次导出需要的全部数据，会话随后立刻关闭。

    导出是只读操作：这里只有 ``select``，没有 ``commit``/``flush``。写 zip 的
    整个过程不持有数据库会话，避免长时间占用 SQLite 连接。
    """
    warnings: list[str] = []
    with factory() as db:
        items = list(
            db.scalars(
                select(ContentItem)
                .where(
                    ContentItem.is_active.is_(True),
                    ContentItem.platform.in_(scope),
                )
                # 排序用远端 id 而不是自增主键：跨机器 import→export 后主键会变，
                # 远端 id 不会，这样包内条目顺序才真正可复现。
                .order_by(ContentItem.platform, ContentItem.remote_item_id, ContentItem.id)
            ).all()
        )
        collection_count = len(
            db.scalars(
                select(FavoriteCollection.id).where(
                    FavoriteCollection.is_active.is_(True),
                    FavoriteCollection.platform.in_(scope),
                )
            ).all()
        )

        item_ids = [item.id for item in items]
        collection_links: dict[int, list[str]] = {item_id: [] for item_id in item_ids}
        parts_by_item: dict[int, list[ContentPart]] = {item_id: [] for item_id in item_ids}
        ingestion_by_item: dict[int, list[IngestionItem]] = {item_id: [] for item_id in item_ids}

        for chunk in _chunked(item_ids):
            for content_item_id, remote_collection_id in db.execute(
                select(
                    CollectionItemRelation.content_item_id,
                    FavoriteCollection.remote_collection_id,
                )
                .join(
                    FavoriteCollection,
                    FavoriteCollection.id == CollectionItemRelation.collection_id,
                )
                .where(
                    CollectionItemRelation.content_item_id.in_(chunk),
                    CollectionItemRelation.is_active.is_(True),
                    FavoriteCollection.is_active.is_(True),
                )
            ).all():
                collection_links[content_item_id].append(remote_collection_id)

            for part in db.scalars(
                select(ContentPart)
                .where(ContentPart.content_item_id.in_(chunk))
                .order_by(ContentPart.content_item_id, ContentPart.part_index, ContentPart.remote_part_id)
            ).all():
                parts_by_item[part.content_item_id].append(part)

            for record in db.scalars(
                select(IngestionItem)
                .where(IngestionItem.content_item_id.in_(chunk))
                .order_by(IngestionItem.id)
            ).all():
                ingestion_by_item[record.content_item_id].append(record)

        media: list[_SnapshotMedia] = []
        if include_media:
            media = _read_media_rows(db, item_ids, warnings)

        snapshot_items: list[_SnapshotItem] = []
        used_names: set[str] = set()
        parts_total = 0
        for item in items:
            ingestion = _pick_ingestion(ingestion_by_item.get(item.id, []))
            item_parts = parts_by_item.get(item.id, [])
            parts_total += len(item_parts)
            parts_payload = [
                {
                    "remote_part_id": part.remote_part_id,
                    "part_index": int(part.part_index or 1),
                    "part_title": part.part_title or "",
                    "duration": int(part.duration or 0),
                    "transcript_source": part.transcript_source or "",
                }
                for part in item_parts
            ]
            row = {
                "platform": item.platform,
                "remote_item_id": item.remote_item_id,
                "title": item.title or "",
                "author": item.author or "",
                "duration": int(item.duration or 0),
                "content_kind": item.content_kind or "",
                "canonical_url": item.canonical_url or "",
                "cover_url": item.cover_url or "",
                "part_count": int(item.part_count or 0),
                "collections": sorted(collection_links.get(item.id, [])),
                "parts": parts_payload,
                "ingestion": {
                    "status": (ingestion.status or "") if ingestion is not None else "",
                    "transcript_text": (ingestion.transcript_text or "") if ingestion is not None else "",
                    "error_code": (ingestion.error_code or None) if ingestion is not None else None,
                    "error_message": (ingestion.error_message or "") if ingestion is not None else "",
                    "has_substantive_content": (
                        bool(ingestion.has_substantive_content) if ingestion is not None else False
                    ),
                },
            }
            segment = _safe_path_segment(item.remote_item_id, fallback=f"item-{item.id}")
            entry_name = f"transcripts/{item.platform}/{segment}.md"
            markdown = _render_transcript_markdown(item, ingestion)
            if entry_name in used_names:
                # 两个不同的远端 id 被清洗成同一个文件名。只跳过 Markdown 这一份
                # 人读副本（正文仍在 db/items.jsonl 里，导入端读的是它），但不能
                # 静默覆写：否则两个条目会共用同一个文件，而包里看不出少了谁。
                warnings.append(
                    f"作品 id 清洗后重名，已跳过转写文件：{item.platform}/{item.remote_item_id}"
                )
                entry_name = None
            else:
                used_names.add(entry_name)
            snapshot_items.append(
                _SnapshotItem(
                    platform=item.platform,
                    remote_item_id=item.remote_item_id,
                    entry_name=entry_name,
                    row=row,
                    transcript_markdown=markdown if entry_name else "",
                )
            )

    return _Snapshot(
        items=tuple(snapshot_items),
        collections=collection_count,
        parts=parts_total,
        media=tuple(media),
        warnings=tuple(warnings),
    )


def _read_media_rows(db, item_ids: Sequence[int], warnings: list[str]) -> list[_SnapshotMedia]:
    """收集 ``status="ready"`` 的归档媒体，换算成 zip 条目名 + 绝对源路径。"""
    if not item_ids:
        return []
    root = Path(settings.media_archive_dir).expanduser().resolve()
    entries: list[_SnapshotMedia] = []
    seen: set[str] = set()
    assets: list[MediaAsset] = []
    for chunk in _chunked(item_ids):
        assets.extend(
            db.scalars(
                select(MediaAsset)
                .where(
                    MediaAsset.content_item_id.in_(chunk),
                    MediaAsset.status == "ready",
                )
                .order_by(MediaAsset.content_item_id, MediaAsset.kind, MediaAsset.path)
            ).all()
        )
    for asset in assets:
        relative = _safe_relative_path(asset.path)
        if relative is None:
            warnings.append(f"媒体路径不安全或不合法，已跳过：{asset.path!r}")
            continue
        candidate = root / relative
        try:
            # resolve() 同时挡住符号链接穿越：媒体目录里一个指向外面的软链不该
            # 把家目录里的文件打进包里。
            candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            warnings.append(f"媒体路径逃出归档目录，已跳过：{relative}")
            continue
        entry_name = f"media/{relative}"
        if entry_name in seen:
            warnings.append(f"媒体条目重名，已跳过：{relative}")
            continue
        seen.add(entry_name)
        entries.append(_SnapshotMedia(entry_name=entry_name, path=candidate, source=relative))
    return entries


# ----------------------------------------------------------------------
# 向量
# ----------------------------------------------------------------------
def _normalise_vector_records(records: Iterable[Any]) -> list[dict[str, Any]]:
    """把 ``export_vectors()`` 的返回值收敛成四字段的 JSON 友好字典。

    ``embedding`` 强制 float：numpy 标量不能 ``json.dumps``，而 Chroma 在不同版本
    里给回来的类型并不统一。
    """
    normalised: list[dict[str, Any]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        embedding = record.get("embedding") or []
        try:
            vector = [float(value) for value in embedding]
        except (TypeError, ValueError):
            continue
        if not vector:
            continue
        metadata = record.get("metadata") or {}
        normalised.append(
            {
                "id": str(record.get("id") or ""),
                "metadata": {str(k): v for k, v in dict(metadata).items()},
                "document": str(record.get("document") or ""),
                "embedding": vector,
            }
        )
    return normalised


def _export_vectors(client, platform: str) -> list[dict[str, Any]]:
    exporter = getattr(client, "export_vectors", None)
    if not callable(exporter):
        raise PackageExportError("向量库接口缺少 export_vectors(platform)，无法导出向量")
    try:
        records = exporter(platform)
    except Exception as exc:  # noqa: BLE001 - 统一转成可展示的导出失败
        raise PackageExportError(f"导出 {platform} 向量失败：{exc}") from exc
    return _normalise_vector_records(records)


def _vector_chunks(records: Sequence[dict[str, Any]]) -> Iterator[bytes]:
    for record in records:
        yield _dump_json(record) + b"\n"


def _file_chunks(path: Path, chunk_size: int = _CHUNK_SIZE) -> Iterator[bytes]:
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                return
            yield block


# ----------------------------------------------------------------------
# 写包
# ----------------------------------------------------------------------
def _write_entry(
    archive: zipfile.ZipFile,
    name: str,
    chunks: Iterable[bytes],
    files: dict[str, str] | None,
) -> int:
    """流式写入一个条目，同时边写边算 sha256。

    ``files`` 为 None 时（只有 ``manifest.json`` 自己）不记录哈希——manifest 是
    唯一不给自己算哈希的条目，否则哈希会自我引用。
    """
    info = zipfile.ZipInfo(name, date_time=_FIXED_ZIP_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    # 0o644 固定权限位，避免把宿主机 umask 带进包。
    info.external_attr = 0o644 << 16
    digest = hashlib.sha256()
    size = 0
    with archive.open(info, "w") as handle:
        for chunk in chunks:
            if not chunk:
                continue
            digest.update(chunk)
            size += len(chunk)
            handle.write(chunk)
    if files is not None:
        if name in files:
            raise PackageExportError(f"包内条目重名（内部错误）：{name}")
        files[name] = digest.hexdigest()
    return size


def _resolve_target(
    target: Path | None,
    exported_at: datetime.datetime,
) -> tuple[Path, bool]:
    """确定落盘路径，返回 ``(路径, 是否由本函数临时创建)``。

    默认路径用 ``mkstemp`` 在系统临时目录里直接开一个唯一文件名，而不是
    ``mkdtemp`` 建目录：调用方（路由）只会删掉这个 zip 文件，不会删目录，建目录
    等于每次导出都留一个空目录。
    """
    if target is not None:
        destination = Path(target).expanduser()
        if destination.exists() and destination.is_dir():
            raise PackageExportError(f"导出目标是一个目录：{destination}")
        return destination, False
    stamp = exported_at.strftime("%Y%m%d-%H%M%S")
    handle, name = tempfile.mkstemp(prefix=f"akasha-export-{stamp}-", suffix=".akasha")
    os.close(handle)
    return Path(name), True


def _build_manifest(
    *,
    exported_at: datetime.datetime,
    platforms: Sequence[str],
    counts: dict[str, int],
    files: dict[str, str],
    warnings: Sequence[str],
    include_vectors: bool,
    include_media: bool,
) -> dict[str, Any]:
    embedding_model, embedding_dim = _embedding_facts()
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "app_version": _app_version(),
        "exported_at": exported_at.isoformat(),
        "platforms": list(platforms),
        "embedding_model": embedding_model,
        "embedding_dim": embedding_dim,
        "counts": dict(counts),
        "files": dict(files),
        # 空的 warnings 也保留这个键：消费端可以无条件读 manifest["warnings"]，
        # 不必先判断字段在不在。
        "warnings": list(warnings),
        "options": {
            "include_vectors": include_vectors,
            "include_media": include_media,
        },
    }
    return manifest


def build_package(
    *,
    platforms: list[str] | None = None,
    include_vectors: bool = True,
    include_media: bool = False,
    target: Path | None = None,
    session_factory=None,
    chroma=None,
    now: datetime.datetime | None = None,
) -> Path:
    """把知识库打包成 ``.akasha`` 并返回文件路径。

    :param platforms: ``None`` = 全部已登记平台；否则按注册表规范化后过滤
    :param include_vectors: 是否写入 ``vectors/{platform}.jsonl``
    :param include_media: 是否把归档媒体文件放进 ``media/``（默认不含）
    :param target: 目标 zip 路径；``None`` = 临时目录下的 ``akasha-export-*.akasha``
    :param session_factory: 测试注入的 SQLAlchemy session 工厂
    :param chroma: 测试注入的向量库（需要 ``export_vectors(platform)``）
    :param now: 测试注入的导出时间（决定 ``manifest.exported_at``）
    :raises PackageExportError: 平台未登记、向量导出失败、写盘失败等
    """
    exported_at = _normalise_exported_at(now)
    scope = _resolve_platforms(platforms)

    factory = session_factory
    if factory is None:
        from app.db.session import session_factory as default_factory

        factory = default_factory

    client = chroma
    if include_vectors and client is None:
        from app.services.chroma_service import get_chroma_service

        client = get_chroma_service()

    snapshot = _read_snapshot(factory, scope, include_media=include_media)
    items_payload = b"".join(_dump_json(item.row) + b"\n" for item in snapshot.items)
    warnings: list[str] = list(snapshot.warnings)

    destination, ephemeral = _resolve_target(target, exported_at)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # 先写 .part 再原子替换：中途失败不会留下一个"看起来完整"的半包。
    staging = destination.with_name(destination.name + ".part")

    files: dict[str, str] = {}
    platforms_with_data = {item.platform for item in snapshot.items}
    chunks_total = 0
    try:
        with zipfile.ZipFile(staging, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            # 分组顺序 = 组内条目名排序后的顺序：db/ → media/ → transcripts/ →
            # vectors/ → manifest.json（manifest 最后写，因为它的 files 字段
            # 必须包含其它所有条目的哈希）。
            _write_entry(archive, "db/items.jsonl", [items_payload], files)

            for entry in sorted(snapshot.media, key=lambda record: record.entry_name):
                if not entry.path.is_file():
                    # 数据库说"就绪"但文件被删/被清理了：跳过并记录，
                    # 不静默产出一个指向空气的包。
                    warnings.append(f"媒体文件缺失，已跳过：{entry.source}")
                    continue
                _write_entry(archive, entry.entry_name, _file_chunks(entry.path), files)

            for item in snapshot.items:
                if not item.entry_name:
                    continue
                _write_entry(
                    archive,
                    item.entry_name,
                    [item.transcript_markdown.encode("utf-8")],
                    files,
                )

            if include_vectors:
                for platform in scope:
                    records = _export_vectors(client, platform)
                    if not records:
                        # 空平台不写空文件：导入端用"有没有这个条目"判断
                        # 向量是否可用，一个 0 行的文件只会制造歧义。
                        continue
                    _write_entry(
                        archive,
                        f"vectors/{platform}.jsonl",
                        _vector_chunks(records),
                        files,
                    )
                    chunks_total += len(records)
                    platforms_with_data.add(platform)
                    del records

            counts = {
                "content_items": len(snapshot.items),
                "collections": snapshot.collections,
                "parts": snapshot.parts,
                "chunks": chunks_total,
            }
            manifest = _build_manifest(
                exported_at=exported_at,
                platforms=sorted(platforms_with_data) or list(scope),
                counts=counts,
                files=files,
                warnings=warnings,
                include_vectors=include_vectors,
                include_media=include_media,
            )
            _write_entry(archive, MANIFEST_NAME, [_dump_json(manifest)], None)
    except BaseException:
        staging.unlink(missing_ok=True)
        if ephemeral:
            # mkstemp 建出来的空占位文件由我们负责清掉；用户指定的路径绝不删。
            destination.unlink(missing_ok=True)
        raise

    os.replace(staging, destination)
    logger.info(
        "知识库包导出完成: %s（条目 %d，内容项 %d，向量 %d）",
        destination,
        len(files) + 1,
        counts["content_items"],
        chunks_total,
    )
    return destination
