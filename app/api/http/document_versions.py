"""导入服务上的文档发布历史与回滚接口。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.infra.config import infra_config
from app.rag.document_versions import VersionConflict, literal, manifest_collection, rollback_document, version_history
from app.rag.spec_diff import compare_specs

router = APIRouter(prefix="/documents", tags=["文档版本"])


def publications():
    return manifest_collection(infra_config.milvus.chunks_collection)


class RollbackRequest(BaseModel):
    publication: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)


def read_chunks(publication):
    from app.infra.vectorstore import milvus_gateway

    iterator = milvus_gateway.client().query_iterator(
        collection_name=milvus_gateway.chunks_collection, batch_size=256,
        filter=f'$meta["publication"] == {literal(publication)}',
        output_fields=["chunk_id", "title", "parent_title", "content", "item_name", "file_title"],
        consistency_level="Strong",
    )
    try:
        first = iterator.next()
        if not first:
            raise HTTPException(409, "该发布批次缺少已入库的切片，无法对比")
        yield from first
        while batch := iterator.next():
            yield from batch
    finally:
        iterator.close()


@router.get("/{key}/compare")
def compare_versions(key: str, before: str, after: str, manifests=Depends(publications)):
    record = manifests.find_one({"_id": key})
    if record is None:
        raise HTTPException(404, "文档不存在")
    snapshots = {s["publication"]: s for s in version_history(record)}
    if before not in snapshots or after not in snapshots:
        raise HTTPException(404, "所选批次不属于该文档的发布历史")
    if before == after:
        raise HTTPException(422, "请选择两个不同的发布批次")
    result = compare_specs(read_chunks(before), read_chunks(after))
    return {"before": snapshots[before], "after": snapshots[after], **result}


@router.get("")
def list_documents(manifests=Depends(publications)):
    fields = {"item_name": 1, "title": 1, "document_id": 1, "version": 1}
    return [{"key": row["_id"], "item_name": row["item_name"], "title": row["title"],
             "document_id": row.get("document_id"), "version": row["version"]}
            for row in manifests.find({}, fields).sort([("item_name", 1), ("title", 1), ("_id", 1)])]


@router.get("/{key}/versions")
def list_versions(key: str, manifests=Depends(publications)):
    record = manifests.find_one({"_id": key})
    if record is None:
        raise HTTPException(404, "文档不存在")
    return {"active": record["publication"], "revision": record.get("revision", 0),
            "versions": list(reversed(version_history(record)))}


@router.post("/{key}/rollback", status_code=204)
def rollback(key: str, request: RollbackRequest, manifests=Depends(publications)):
    try:
        rollback_document(manifests, key, request.publication, request.expected_revision)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from exc
    except VersionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
