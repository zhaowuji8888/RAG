"""同一 Milvus 集合的已发布文档清单。每次写入使用独立批次号。"""
import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def manifest_collection(collection_name):
    from app.shared.clients.mongo_history_utils import get_history_mongo_tool

    return get_history_mongo_tool().db[f"{collection_name}_publications"]


def literal(value):
    return json.dumps(value, ensure_ascii=False)


def current_snapshot(record):
    return {field: record[field] for field in ("publication", "title", "version", "digest")}


def version_history(record):
    # 旧清单只记录过当前批次。未登记的 Milvus 批次也可能来自失败的导入。
    return record.get("history") or [dict(current_snapshot(record), published_at=None)]


class VersionConflict(Exception):
    pass


def rollback_document(manifests, key, target, expected_revision):
    record = manifests.find_one({"_id": key})
    if record is None:
        raise KeyError("文档不存在")
    snapshot = next((v for v in version_history(record) if v["publication"] == target), None)
    if snapshot is None:
        raise KeyError("该文档没有此发布版本")
    if record.get("revision", 0) != expected_revision:
        raise VersionConflict("文档版本已变更，请刷新后重试")
    if record["publication"] == target:
        return
    result = manifests.update_one(
        {"_id": key, "revision": expected_revision, "publication": record["publication"]},
        {"$set": current_snapshot(snapshot), "$inc": {"revision": 1}},
    )
    if result.matched_count != 1:
        raise VersionConflict("文档版本已变更，请刷新后重试")


def publish_document(state, chunks, manifests, insert, discard=None):
    item = state["item_name"]
    title = state.get("file_title") or chunks[0]["file_title"]
    logical_id = state.get("document_id") or title
    key = hashlib.sha256(literal([item, logical_id]).encode()).hexdigest()
    path = state.get("local_file_path")
    if path:
        with Path(path).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    else:
        content = [[chunk["title"], chunk["content"]] for chunk in chunks]
        digest = hashlib.sha256(literal(content).encode()).hexdigest()
    version = state.get("document_version") or f"sha256-{digest[:12]}"
    previous = manifests.find_one({"_id": key})
    if previous and (previous["digest"], previous["version"], previous["title"]) == (digest, version, title):
        return
    batch = uuid4().hex
    try:
        for start in range(0, len(chunks), 128):
            rows = [dict(chunk, publication=batch, document_id=logical_id, version=version)
                    for chunk in chunks[start:start + 128]]
            inserted = insert(rows)
            if inserted != len(rows):
                raise RuntimeError(f"文档写入不完整，预期 {len(rows)} 块，实际 {inserted} 块")
    except Exception:
        if discard is not None:
            try:
                discard(batch)
            except Exception:
                logging.getLogger(__name__).exception("未发布批次 %s 待清理", batch)
        raise
    # 仅在所有向量均成功写入后原子切换。旧批次保留，正在进行的读取仍能完成。
    if previous and "history" not in previous:
        manifests.update_one(
            {"_id": key, "publication": previous["publication"], "history": {"$exists": False}},
            {"$set": {"history": version_history(previous)}},
        )
    snapshot = dict(publication=batch, title=title, version=version, digest=digest)
    manifests.update_one({"_id": key}, {
        "$set": {"item_name": item, "document_id": logical_id, **snapshot},
        "$push": {"history": dict(snapshot, published_at=datetime.now(timezone.utc).isoformat())},
        "$inc": {"revision": 1},
        "$addToSet": {"legacy_titles": title},
    }, upsert=True)


def visibility_filter(item_names, publications):
    """未迁移的旧文档继续可见。同名旧数据在首次发布对应文档后隐藏。"""
    legacy = ['not (exists $meta["publication"])']
    active = []
    titles_by_model = {}
    for record in publications:
        active.append(record["publication"])
        titles_by_model.setdefault(record["item_name"], set()).update(record["legacy_titles"])
    for model, titles in titles_by_model.items():
        legacy.append(f"not (item_name == {literal(model)} and file_title in {literal(sorted(titles))})")
    branches = ["(" + " and ".join(legacy) + ")"]
    if active:
        branches.append(f'$meta["publication"] in {literal(active)}')
    return f"item_name in {literal(item_names)} and (" + " or ".join(branches) + ")"
