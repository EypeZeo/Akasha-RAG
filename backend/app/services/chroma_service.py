"""Platform-partitioned ChromaDB vector storage."""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import Iterable

from app.core.config import settings
from app.services.platform_registry import build_canonical_url, get_platform, supported_platforms

logger = logging.getLogger(__name__)

DISTANCE_METRIC = "cosine"

_write_lock = threading.RLock()
_init_lock = threading.Lock()


def _resolve_persist_dir(raw_path: str) -> str:
    """Resolve storage relative to the backend package, independent of cwd."""
    path = Path(raw_path)
    if path.is_absolute():
        return str(path)
    backend_root = Path(__file__).resolve().parents[2]
    return str(backend_root / path)


class ChromaService:
    """Store each supported provider in its own durable Chroma collection."""

    def __init__(self) -> None:
        if sys.version_info >= (3, 14):
            raise RuntimeError("ChromaDB 当前不兼容 Python 3.14，请使用 Python 3.12")
        import chromadb
        self._client = chromadb.PersistentClient(path=_resolve_persist_dir(settings.chroma_persist_dir))
        with _write_lock:
            self._collections = {platform: self._create_collection(platform) for platform in supported_platforms()}
        logger.info("ChromaDB 初始化完成: %s (%s)", settings.chroma_persist_dir,
                    ", ".join(f"{p}={c.count()}" for p, c in self._collections.items()))

    @staticmethod
    def _collection_name(platform: str) -> str:
        return get_platform(platform).collection_name


    def _create_collection(self, platform: str):
        return self._client.get_or_create_collection(
            name=self._collection_name(platform),
            metadata={"hnsw:space": DISTANCE_METRIC, "platform": platform},
            # All vectors come from our configured embedding provider. Do not
            # instantiate Chroma's default model or an EF from stored config.
            embedding_function=None,
        )

    def _collection_for(self, platform: str):
        # 平台白名单只有一份：platform_registry（未登记平台抛 UnsupportedPlatformError，
        # 它是 ValueError 的子类，旧调用方的异常处理不变）。
        # 用 get_platform 返回的 canonical id 去索引，而不是原始字符串：
        # get_platform 会做 strip().lower()，若仍拿 'DoUyIn' 去查 _collections
        # 就会漏成裸 KeyError；历史实现对非规范拼写一律抛 ValueError。
        facts = get_platform(platform)
        # Preserve old lightweight unit-test doubles. Production always has partitions.
        if not hasattr(self, "_collections"):
            return self._collection
        return self._collections[facts.platform]

    def _target_platforms(self, platform: str | None) -> tuple[str, ...]:
        if platform is None:
            if not hasattr(self, "_collections"):
                return (supported_platforms()[0],)
            # Production initializes every registered partition. Lightweight
            # test doubles and older callers may expose only a subset; skip
            # absent partitions instead of turning a cross-platform read into
            # a KeyError.
            return tuple(item for item in supported_platforms() if item in self._collections)
        # 返回 canonical id，保证后续按平台过滤的元数据比较用的是规范拼写。
        return (get_platform(platform).platform,)

    def upsert_video_chunks(self, platform_item_id: str, title: str, chunks: list[str], embeddings: list[list[float]],
                            platform: str, content_item_id: int | None = None, canonical_url: str = "",
                            part_id: int = 0, part_index: int = 0,
                            start_seconds: list[float] | None = None) -> list[str]:
        # ``platform`` 是必填的位置参数（无默认值）。历史实现是
        # ``platform: str = "douyin"``，任何漏传的调用点都会把正文静默写进抖音分区；
        # 那种污染既不报错也无法事后区分。去掉默认值后，漏传会在调用点直接
        # TypeError，而不是在向量库里留下一批来源错误的 chunk。
        if not chunks:
            return []
        if len(chunks) != len(embeddings):
            raise ValueError("正文块与向量数量不匹配")
        if start_seconds is not None and len(start_seconds) != len(chunks):
            # 时间轴与切块必须一一对应；对不上就报错，而不是错位标注每一条引用。
            raise ValueError("时间轴数量与正文块不匹配")
        # 平台 id 必须在**写入前**就规范化：集合查找已经用 canonical id，但
        # chunk_id / metadata["platform"] / 日志此前仍写原始字符串。两者不一致时
        # （例如 'DoUyIn'）向量会落进 akasha_douyin，而 search() 按 metadata
        # platform 过滤时把它们全部丢掉 —— 入库显示 done，检索却永远 0 命中。
        platform = get_platform(platform).platform
        collection = self._collection_for(platform)
        with _write_lock:
            clauses = [{"platform_item_id": platform_item_id}]
            if part_id != 0:
                clauses.append({"part_id": part_id})
            existing = collection.get(where=clauses[0] if len(clauses) == 1 else {"$and": clauses}, include=[])
            if platform == "douyin" and part_id == 0:
                chunk_ids = [f"{platform_item_id}:{idx}" for idx in range(len(chunks))]
            else:
                chunk_ids = [f"{platform}:{platform_item_id}:{part_id}:{idx}" for idx in range(len(chunks))]
            resolved_url = build_canonical_url(platform, platform_item_id) or canonical_url
            now_ts = int(time.time())
            collection.upsert(ids=chunk_ids, embeddings=embeddings, metadatas=[{
                "chunk_id": chunk_ids[idx], "platform": platform, "platform_item_id": platform_item_id,
                "remote_item_id": platform_item_id, "content_item_id": content_item_id if content_item_id is not None else 0,
                "canonical_url": resolved_url, "part_id": part_id, "part_index": part_index,
                "chunk_index": idx, "title": title[:500], "created_at": now_ts,
                **({"start_sec": round(float(start_seconds[idx]), 1)} if start_seconds is not None else {}),
            } for idx in range(len(chunks))], documents=chunks)
            stale_ids = sorted(set(existing.get("ids", [])) - set(chunk_ids))
            if stale_ids:
                collection.delete(ids=stale_ids)
        logger.info("向量入库完成: [%s] %s (part=%d), %d chunks", platform, platform_item_id, part_id, len(chunks))
        return chunk_ids

    def search(self, query_vector: list[float], top_k: int = 20, platform: str | None = None,
               scope_ids: set[tuple[str, str]] | None = None, use_mmr: bool = True, fetch_k: int = 32,
               lambda_mult: float = 0.55) -> list[dict]:
        if top_k <= 0:
            return []
        # BUG-03: an empty (but not None) scope means "this collection has no
        # content" and must return nothing — `if scope_ids:` treats an empty
        # set the same as "no filter" and silently searches the whole store.
        if scope_ids is not None and not scope_ids:
            return []
        candidates: list[dict] = []
        n_fetch = max(fetch_k, top_k * 3)
        for target in self._target_platforms(platform):
            target_ids = {remote for owner, remote in scope_ids if owner == target} if scope_ids is not None else None
            if target_ids is not None and not target_ids:
                continue
            collection = self._collection_for(target)
            count = int(collection.count())
            if count == 0:
                continue
            query_kw = {"query_embeddings": [query_vector], "n_results": min(n_fetch, count),
                        "include": ["metadatas", "distances", "documents"]}
            if scope_ids is not None:
                query_kw["where"] = {"platform_item_id": {"$in": list(target_ids)}}
            try:
                result = collection.query(**query_kw)
            except Exception as exc:
                if scope_ids is None:
                    raise
                logger.warning("Chroma 平台范围检索异常，使用后置过滤: %s", exc)
                query_kw.pop("where", None)
                result = collection.query(**query_kw)
            ids = (result.get("ids") or [[]])[0]
            distances = (result.get("distances") or [[]])[0]
            metadatas = (result.get("metadatas") or [[]])[0]
            documents = (result.get("documents") or [[]])[0]
            for idx, metadata in enumerate(metadatas):
                if not metadata:
                    continue
                item_id = metadata.get("platform_item_id") or metadata.get("remote_item_id")
                chunk_id = ids[idx] if idx < len(ids) else metadata.get("chunk_id")
                if not item_id or not chunk_id:
                    continue
                source_platform = str(metadata.get("platform", target))
                if source_platform != target or (scope_ids is not None and (source_platform, item_id) not in scope_ids):
                    continue
                url = metadata.get("canonical_url") or build_canonical_url(source_platform, item_id)
                candidates.append({"chunk_id": str(chunk_id), "platform": source_platform,
                    "platform_item_id": str(item_id), "remote_item_id": str(item_id),
                    "content_item_id": metadata.get("content_item_id"), "canonical_url": url,
                    "part_id": metadata.get("part_id", 0), "part_index": metadata.get("part_index", 0),
                    "title": str(metadata.get("title", "")),
                    # 没有时间轴的旧数据这里就是 None，调用方按"无时间点"处理即可。
                    "start_sec": metadata.get("start_sec"),
                    "score": 1.0 - float(distances[idx] if idx < len(distances) else 0.0),
                    "text": str(documents[idx] if idx < len(documents) else "")})
        candidates.sort(key=lambda item: item["score"], reverse=True)
        if not candidates or not use_mmr or len(candidates) <= top_k:
            return candidates[:top_k]
        return self._mmr(candidates, top_k, lambda_mult)

    @staticmethod
    def _mmr(candidates: list[dict], top_k: int, lambda_mult: float) -> list[dict]:
        cand_sets = [set(candidate["text"][:200]) for candidate in candidates]
        selected = [0]
        remaining = list(range(1, len(candidates)))
        while remaining and len(selected) < top_k:
            best = max(remaining, key=lambda index: lambda_mult * candidates[index]["score"] - (1.0 - lambda_mult) * max(
                (len(cand_sets[index] & cand_sets[current]) / len(cand_sets[index] | cand_sets[current]))
                if (cand_sets[index] or cand_sets[current]) else 0.0 for current in selected))
            selected.append(best)
            remaining.remove(best)
        return [candidates[index] for index in selected]

    def delete_by_video(self, platform_item_id: str, platform: str | None = None, content_item_id: int | None = None) -> None:
        with _write_lock:
            for target in self._target_platforms(platform):
                clauses = [{"platform_item_id": platform_item_id}]
                if content_item_id is not None:
                    clauses.append({"content_item_id": content_item_id})
                self._collection_for(target).delete(where=clauses[0] if len(clauses) == 1 else {"$and": clauses})

    def delete_videos(self, platform_item_ids: Iterable[str], platform: str | None = None) -> None:
        item_ids = [item for item in platform_item_ids if item]
        if not item_ids:
            return
        with _write_lock:
            for target in self._target_platforms(platform):
                self._collection_for(target).delete(where={"platform_item_id": {"$in": item_ids}})

    def _delete_collection_or_raise(self, platform: str) -> None:
        """Delete one platform's collection, tolerating only "already gone".

        A missing collection is the expected, safe-to-ignore case (this is
        what makes clear_all/clear_platform idempotent/retry-safe). Any other
        failure -- lock contention, disk I/O, corruption -- must propagate
        instead of being swallowed, so the caller's follow-up SQL step never
        runs against a vector store that didn't actually get cleared.
        """
        import chromadb.errors

        try:
            self._client.delete_collection(name=self._collection_name(platform))
        except chromadb.errors.NotFoundError:
            pass

    def clear_all(self) -> None:
        with _write_lock:
            for platform in supported_platforms():
                self._delete_collection_or_raise(platform)
                self._collections[platform] = self._create_collection(platform)

    def export_vectors(self, platform: str) -> list[dict]:
        """导出某平台的全部向量（id / metadata / document / embedding）。

        给知识库包使用：允许把"文本 + 向量"一起搬走，导入端就不必重新付一次
        Embedding 费用。只读，不改任何集合。
        """
        facts = get_platform(platform)
        collection = self._collection_for(facts.platform)
        payload = collection.get(include=["metadatas", "documents", "embeddings"])
        ids = payload.get("ids") or []
        metadatas = payload.get("metadatas") or []
        documents = payload.get("documents") or []
        embeddings = payload.get("embeddings")
        if embeddings is None:
            # 老版本 chroma 可能不返回 embeddings；宁可报错，也不要导出一个
            # 看起来完整、实际没有向量的包。
            raise RuntimeError("当前向量库无法导出 embedding，请升级 chromadb")
        records: list[dict] = []
        for index, chunk_id in enumerate(ids):
            embedding = embeddings[index] if index < len(embeddings) else None
            if embedding is None:
                continue
            records.append({
                "id": str(chunk_id),
                "metadata": dict(metadatas[index] or {}) if index < len(metadatas) else {},
                "document": str(documents[index] or "") if index < len(documents) else "",
                "embedding": [float(value) for value in embedding],
            })
        return records

    def import_vectors(self, platform: str, records: list[dict]) -> int:
        """把导出的向量原样写回（不改 id、不重算 embedding）。

        幂等：``id`` 是确定性的（``platform:item:part:idx``），重复导入是覆盖
        而不是追加。``metadata["platform"]`` 会被强制改写成规范平台 id——包可能
        来自另一台机器，不能相信里面写的平台字段。
        """
        if not records:
            return 0
        facts = get_platform(platform)
        collection = self._collection_for(facts.platform)
        ids, embeddings, metadatas, documents = [], [], [], []
        for record in records:
            chunk_id = str(record.get("id") or "").strip()
            embedding = record.get("embedding") or []
            if not chunk_id or not embedding:
                continue
            ids.append(chunk_id)
            embeddings.append([float(value) for value in embedding])
            metadata = dict(record.get("metadata") or {})
            metadata["platform"] = facts.platform
            metadatas.append(metadata)
            documents.append(str(record.get("document") or ""))
        if not ids:
            return 0
        with _write_lock:
            collection.upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=documents)
        return len(ids)

    def clear_platform(self, platform: str) -> None:
        """Drop and recreate only one platform's collection, leaving the others untouched.

        Delete-then-recreate is idempotent: calling this twice (e.g. a retry
        after the caller's follow-up SQL step failed) just re-creates an
        already-empty collection, no error.
        """
        # 与 _collection_for 一致地用 canonical id：否则 'DoUyIn' 会按原文
        # 创建集合（akasha_DoUyIn）、并以原文为键写进 _collections，
        # 留下一个永不使用的垃圾分区 + 过期的 canonical 句柄。
        platform = get_platform(platform).platform
        with _write_lock:
            self._delete_collection_or_raise(platform)
            self._collections[platform] = self._create_collection(platform)

    def count(self) -> int:
        return sum(int(self._collection_for(platform).count()) for platform in self._target_platforms(None))

    def get_video_count(self) -> int:
        ids = set()
        for platform in self._target_platforms(None):
            for metadata in self._collection_for(platform).get(include=["metadatas"]).get("metadatas", []):
                if metadata and (item_id := metadata.get("remote_item_id") or metadata.get("platform_item_id")):
                    ids.add((platform, item_id))
        return len(ids)


_chroma_service: ChromaService | None = None


def get_chroma_service() -> ChromaService:
    global _chroma_service
    if _chroma_service is None:
        with _init_lock:
            if _chroma_service is None:
                _chroma_service = ChromaService()
    return _chroma_service
