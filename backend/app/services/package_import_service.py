"""知识库包（``.akasha``）导入：校验 + 落库。

安全边界（这是整个 P4 里最需要小心的一块）
------------------------------------------
导入包是**不可信输入**：它可能来自另一台机器、另一个账号，甚至手工拼出来。
因此这里只做三件事，且顺序固定：

1. **只读校验**（:func:`inspect_package`）：结构、schema 版本、每个条目的 sha256、
   解压体积与压缩比、向量维度。校验不过就不碰数据库。
2. **路径安全**：任何条目名不得绝对路径、不得含 ``..``、不得含反斜杠；
   落盘位置必须解析后仍在目标目录内（zip-slip 的两种写法都拦住）。
3. **限定写入面**：只写 ``favorite_collections`` / ``content_items`` /
   ``collection_items`` / ``content_parts`` / ``ingestion_items`` 与向量库；
   不执行包里的任何内容，不读取包外的任何文件。

向量怎么办
----------
``manifest`` 里带了导出时的 Embedding 模型与维度。与当前配置**一致**才复用向量
（省一次付费 Embedding）；不一致时只导入文本，并把入库状态压回 ``pending``，
让用户在前端点「一键入库」重建索引。**绝不把维度不符的向量写进库**——那种库
不会报错，只会让检索永远命中不了。
"""
from __future__ import annotations

import hashlib
import json
import logging
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select

from app.core.config import settings
from app.models.entities import (
    CollectionItemRelation,
    ContentItem,
    ContentPart,
    FavoriteCollection,
    IngestionItem,
)
from app.services.content_kind import content_kind_for
from app.services.platform_registry import supported_platforms, try_get_platform

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

#: 允许出现在包里的顶层前缀。其它条目一律忽略并记 warning。
_ALLOWED_PREFIXES = ("db/", "transcripts/", "vectors/", "media/")
_MAX_COMPRESSION_RATIO = 200
_MAX_ENTRIES = 200_000


class PackageImportError(RuntimeError):
    """包结构/内容不合法（消息可直接展示给用户）。"""


@dataclass
class PackageInspection:
    """只读校验结果。``ok=False`` 表示不应继续导入。"""

    ok: bool
    manifest: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    vector_mode: str = "rebuild"          # "reuse" | "rebuild"
    platforms: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "manifest": self.manifest,
            "errors": self.errors,
            "warnings": self.warnings,
            "counts": self.counts,
            "vector_mode": self.vector_mode,
            "platforms": self.platforms,
        }


# ----------------------------------------------------------------------
# 条目名安全
# ----------------------------------------------------------------------
def safe_entry_name(name: str) -> str | None:
    """把 zip 条目名规范成安全的相对 POSIX 路径；不安全返回 ``None``。

    zip 里的名字是字符串而不是路径：``/etc/passwd``、``../../x``、
    ``a\\..\\b``、``a/./b`` 都能出现在合法 zip 里。Windows 上反斜杠还会被
    当成目录分隔符——所以这里先统一成正斜杠再判定，不能只查 ``".."``。
    """
    if not isinstance(name, str) or not name:
        return None
    normalised = name.replace("\\", "/")
    if normalised.startswith("/"):
        return None
    parts = [part for part in normalised.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ----------------------------------------------------------------------
# 只读校验
# ----------------------------------------------------------------------
def inspect_package(
    package_path: Path,
    *,
    current_embedding_model: str | None = None,
    current_embedding_dim: int = 1024,
    max_total_bytes: int | None = None,
) -> PackageInspection:
    """只读校验：不写数据库、不写文件系统。"""
    path = Path(package_path)
    if not path.is_file():
        raise PackageImportError("找不到要导入的包文件")
    limit = max_total_bytes or int(settings.package_import_max_bytes)

    inspection = PackageInspection(ok=False)
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise PackageImportError("不是有效的 .akasha 包（zip 解析失败）") from exc

    with archive:
        infos = archive.infolist()
        if len(infos) > _MAX_ENTRIES:
            raise PackageImportError(f"包内条目过多（>{_MAX_ENTRIES}），已拒绝")

        total_uncompressed = 0
        for info in infos:
            name = safe_entry_name(info.filename)
            if name is None:
                inspection.errors.append(f"非法条目名：{info.filename!r}")
                continue
            if not (
                name == "manifest.json"
                or any(name.startswith(prefix) for prefix in _ALLOWED_PREFIXES)
            ):
                inspection.warnings.append(f"忽略未知条目：{name}")
                continue
            total_uncompressed += info.file_size
            if info.compress_size and info.file_size / max(1, info.compress_size) > _MAX_COMPRESSION_RATIO:
                inspection.errors.append(f"条目压缩比异常（疑似压缩炸弹）：{name}")
        if total_uncompressed > limit:
            inspection.errors.append(
                f"解压后体积 {total_uncompressed} 字节超过上限 {limit} 字节"
            )

        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except KeyError:
            raise PackageImportError("包里缺少 manifest.json") from None
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PackageImportError("manifest.json 不是合法的 UTF-8 JSON") from exc
        if not isinstance(manifest, dict):
            raise PackageImportError("manifest.json 结构不正确")
        inspection.manifest = manifest

        version = manifest.get("schema_version")
        if version != SCHEMA_VERSION:
            inspection.errors.append(
                f"包格式版本 {version!r} 与本机支持的 {SCHEMA_VERSION} 不一致"
            )

        # 逐条目校验哈希
        declared = manifest.get("files") or {}
        if not isinstance(declared, dict):
            inspection.errors.append("manifest.files 结构不正确")
            declared = {}
        verified = 0
        for info in infos:
            name = safe_entry_name(info.filename)
            if name is None or name == "manifest.json" or name not in declared:
                continue
            expected = str(declared.get(name) or "")
            if not expected:
                continue
            actual = _sha256(archive.read(info))
            if actual != expected:
                inspection.errors.append(f"校验失败（内容被修改）：{name}")
            else:
                verified += 1
        inspection.counts["verified_files"] = verified
        missing = [name for name in declared if name not in archive.namelist()]
        if missing:
            inspection.warnings.append(f"manifest 声明了 {len(missing)} 个未包含的文件")

        # 平台与向量兼容性
        platforms = manifest.get("platforms") or []
        inspection.platforms = [p for p in platforms if isinstance(p, str)]
        unknown = [p for p in inspection.platforms if try_get_platform(p) is None]
        if unknown:
            inspection.warnings.append(f"包内包含本机未登记的平台：{', '.join(unknown)}")

        model = current_embedding_model or settings.embedding_model
        package_model = str(manifest.get("embedding_model") or "")
        package_dim = manifest.get("embedding_dim")
        if package_model and package_model != model:
            inspection.vector_mode = "rebuild"
            inspection.warnings.append(
                f"Embedding 模型不同（包：{package_model} / 本机：{model}），"
                "只导入文本，入库状态会标记为待重建"
            )
        elif isinstance(package_dim, int) and package_dim != current_embedding_dim:
            inspection.vector_mode = "rebuild"
            inspection.warnings.append(
                f"向量维度不同（包：{package_dim} / 本机：{current_embedding_dim}），"
                "只导入文本，入库状态会标记为待重建"
            )
        else:
            inspection.vector_mode = "reuse" if "vectors" in {
                name.split("/")[0] for name in declared
            } else "rebuild"

    inspection.ok = not inspection.errors
    return inspection


# ----------------------------------------------------------------------
# 落库
# ----------------------------------------------------------------------
def _read_jsonl(archive: zipfile.ZipFile, name: str) -> list[dict]:
    try:
        raw = archive.read(name).decode("utf-8")
    except KeyError:
        return []
    rows: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise PackageImportError(f"{name} 含非法 JSON 行") from None
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def import_package(
    package_path: Path,
    *,
    mode: str = "merge",
    apply_vectors: bool = True,
    session_factory=None,
    chroma=None,
) -> dict[str, Any]:
    """导入知识库包。``mode`` 目前只支持 ``merge``（按平台 + 远端 id 覆盖）。

    重复导入是**幂等**的：内容项按 ``(platform, remote_item_id)``、分P 按
    ``(content_item_id, remote_part_id)``、chunk 按确定性 id 覆盖。
    """
    from app.db.session import session_factory as default_factory

    if mode != "merge":
        raise PackageImportError(f"不支持的导入模式：{mode}")
    factory = session_factory or default_factory
    if chroma is None:
        from app.services.chroma_service import get_chroma_service

        chroma = get_chroma_service()

    inspection = inspect_package(Path(package_path))
    if not inspection.ok:
        raise PackageImportError("；".join(inspection.errors) or "包校验失败")

    report: dict[str, Any] = {
        "mode": mode,
        "vector_mode": inspection.vector_mode,
        "warnings": list(inspection.warnings),
        "collections": 0,
        "content_items": 0,
        "parts": 0,
        "ingestion_updated": 0,
        "vectors_imported": 0,
        "media_imported": 0,
        "skipped_items": 0,
    }

    with zipfile.ZipFile(Path(package_path)) as archive:
        items = _read_jsonl(archive, "db/items.jsonl")
        vector_records: dict[str, list[dict]] = {}
        if apply_vectors and inspection.vector_mode == "reuse":
            for platform in supported_platforms():
                records = _read_jsonl(archive, f"vectors/{platform}.jsonl")
                if records:
                    vector_records[platform] = records

        with factory() as db:
            collection_cache: dict[tuple[str, str], FavoriteCollection] = {}
            for row in items:
                platform = str(row.get("platform") or "")
                remote_id = str(row.get("remote_item_id") or "")
                if try_get_platform(platform) is None or not remote_id:
                    report["skipped_items"] += 1
                    report["warnings"].append(f"跳过未登记平台/缺 id 的条目：{platform}/{remote_id}")
                    continue

                duration = _coerce_int(row.get("duration"))
                canonical = str(row.get("canonical_url") or "")
                item = db.scalar(
                    select(ContentItem).where(
                        ContentItem.platform == platform,
                        ContentItem.remote_item_id == remote_id,
                    )
                )
                if item is None:
                    item = ContentItem(
                        platform=platform,
                        remote_item_id=remote_id,
                        canonical_url=canonical,
                        title=str(row.get("title") or "")[:512],
                        author=str(row.get("author") or "")[:128],
                        duration=duration,
                        cover_url=str(row.get("cover_url") or ""),
                        content_kind=content_kind_for(platform, duration),
                        part_count=max(1, _coerce_int(row.get("part_count"), 1)),
                        is_active=True,
                    )
                    db.add(item)
                else:
                    item.title = str(row.get("title") or item.title)[:512]
                    item.author = str(row.get("author") or item.author)[:128]
                    item.duration = duration
                    item.canonical_url = canonical or item.canonical_url
                    item.cover_url = str(row.get("cover_url") or item.cover_url)
                    # 形态判据只有一处：不信任包里的 content_kind，按 duration 重算。
                    item.content_kind = content_kind_for(platform, duration)
                    item.part_count = max(1, _coerce_int(row.get("part_count"), item.part_count))
                    item.is_active = True
                db.flush()
                report["content_items"] += 1

                # 收藏夹与关联
                for collection_id in row.get("collections") or []:
                    key = (platform, str(collection_id))
                    collection = collection_cache.get(key)
                    if collection is None:
                        collection = db.scalar(
                            select(FavoriteCollection).where(
                                FavoriteCollection.platform == platform,
                                FavoriteCollection.remote_collection_id == key[1],
                            )
                        )
                        if collection is None:
                            collection = FavoriteCollection(
                                platform=platform,
                                remote_collection_id=key[1],
                                title=key[1],
                                video_count=0,
                                is_active=True,
                            )
                            db.add(collection)
                            db.flush()
                            report["collections"] += 1
                        collection_cache[key] = collection
                    link = db.get(CollectionItemRelation, (collection.id, item.id))
                    if link is None:
                        db.add(CollectionItemRelation(
                            collection_id=collection.id, content_item_id=item.id, is_active=True
                        ))
                    else:
                        link.is_active = True

                # 分P
                for part in row.get("parts") or []:
                    remote_part = str(part.get("remote_part_id") or "")
                    if not remote_part:
                        continue
                    existing = db.scalar(
                        select(ContentPart).where(
                            ContentPart.content_item_id == item.id,
                            ContentPart.remote_part_id == remote_part,
                        )
                    )
                    duration_part = _coerce_int(part.get("duration"))
                    if existing is None:
                        db.add(ContentPart(
                            content_item_id=item.id,
                            remote_part_id=remote_part,
                            part_index=max(1, _coerce_int(part.get("part_index"), 1)),
                            part_title=str(part.get("part_title") or "")[:256],
                            duration=duration_part,
                            transcript_version="1",
                            time_range=f"0-{duration_part}",
                            transcript_source=str(part.get("transcript_source") or ""),
                        ))
                    else:
                        existing.part_index = max(1, _coerce_int(part.get("part_index"), existing.part_index))
                        existing.part_title = str(part.get("part_title") or existing.part_title)[:256]
                        existing.duration = duration_part
                        existing.time_range = f"0-{duration_part}"
                    report["parts"] += 1

                # 入库状态
                ingestion = row.get("ingestion") or {}
                record = db.scalar(
                    select(IngestionItem)
                    .where(IngestionItem.content_item_id == item.id)
                    .order_by(IngestionItem.id)
                )
                if record is None:
                    record = IngestionItem(content_item_id=item.id)
                    db.add(record)
                if inspection.vector_mode == "rebuild":
                    # 没有可用向量：把状态压回 pending，让"一键入库"重建索引。
                    record.status = "pending"
                else:
                    record.status = str(ingestion.get("status") or "pending")
                record.transcript_text = str(ingestion.get("transcript_text") or "")
                record.error_code = (
                    str(ingestion["error_code"]) if ingestion.get("error_code") else None
                )
                record.error_message = str(ingestion.get("error_message") or "")
                record.has_substantive_content = bool(ingestion.get("has_substantive_content"))
                report["ingestion_updated"] += 1
            db.commit()

        # 向量：包里的 id 是确定性的，重复导入是覆盖而不是追加。
        for platform, records in vector_records.items():
            report["vectors_imported"] += chroma.import_vectors(platform, records)

        if "media/" in {name.split("/")[0] for name in archive.namelist()}:
            report["media_imported"] = _import_media(archive, factory, report["warnings"])

    logger.info("知识库包导入完成: %s", report)
    return report


def _import_media(archive: zipfile.ZipFile, factory, warnings: list[str]) -> int:
    """导入归档媒体文件（仅在归档目录已启用时）。

    只写 ``media_archive_dir`` 内的路径；条目名已在校验阶段规范化，
    这里再做一次解析后的包含性检查。
    """
    # 必须读**运行时**开关：用户在设置页打开归档之后，这里仍看静态配置会导致
    # "设置里明明开着，导入却说没开"——两处语义必须只有一处。
    from app.services import settings_store

    if not settings_store.get_archive_preferences().enabled:
        warnings.append("本机未启用媒体归档，已跳过包内媒体文件")
        return 0
    root = Path(settings.media_archive_dir).resolve()
    imported = 0
    names = [name for name in archive.namelist() if safe_entry_name(name) and name.startswith("media/")]
    for name in names:
        relative = safe_entry_name(name)
        if relative is None:
            continue
        target = (root / relative[len("media/"):]).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            warnings.append(f"拒绝越界的媒体路径：{name}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.read(name))
        imported += 1
    return imported


def iter_package_entries(package_path: Path) -> Iterable[str]:
    """列出包里通过安全检查的条目名（诊断用）。"""
    with zipfile.ZipFile(package_path) as archive:
        for info in archive.infolist():
            name = safe_entry_name(info.filename)
            if name:
                yield name
