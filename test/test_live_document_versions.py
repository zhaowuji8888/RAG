"""可选的真实 Milvus/MongoDB 发布测试，只使用本次创建的临时集合。"""
import os
import unittest
from unittest.mock import patch
from uuid import uuid4


@unittest.skipUnless(os.environ.get("RAG_LIVE_TEST") == "1", "需要显式启用真实数据库测试")
class LivePublicationTests(unittest.TestCase):
    def test_read_filter_survives_partial_update_and_preserves_other_manual(self):
        from app.infra.config import infra_config
        from app.infra.vectorstore import milvus_gateway
        from app.rag.document_versions import manifest_collection, rollback_document
        from app.rag.import_ import index_service
        from app.rag.query.search_embedding_service import build_item_name_expr

        collection = "rag_test_" + uuid4().hex
        db = milvus_gateway.client()
        with patch.object(infra_config.milvus, "chunks_collection", collection):
            manifests = manifest_collection(collection)
            self.addCleanup(manifests.drop)
            index_service.prepare_chunks_collection()
            self.addCleanup(db.drop_collection, collection_name=collection)

            def row(title, content):
                return dict(item_name="TMP117", file_title=title, title="规格", parent_title="规格",
                            part=0, content=content, dense_vector=[0.01]*1024, sparse_vector={1: 1.0})

            def publish(title, content):
                return index_service.index_chunks(dict(item_name="TMP117", file_title=title,
                                                       chunks=[row(title, content)]))

            def visible():
                return {x["content"] for x in db.query(collection_name=collection,
                            filter=build_item_name_expr(["TMP117"]), output_fields=["content"],
                            consistency_level="Strong")}

            index_service.insert_chunks([row("手册", "迁移前"), row("旧笔记", "仍可查")])
            self.assertEqual(visible(), {"迁移前", "仍可查"})
            publish("手册", "第一版")
            publish("应用笔记", "案例")
            publish("手册", "第一版")
            expected = {"第一版", "案例", "仍可查"}
            self.assertEqual(visible(), expected)
            original_insert = index_service.insert_chunks

            def fail_after_write(rows):
                original_insert(rows)
                self.assertEqual(visible(), expected)
                raise RuntimeError("模拟写入后中断")

            with patch.object(index_service, "insert_chunks", side_effect=fail_after_write):
                with self.assertRaisesRegex(RuntimeError, "模拟"):
                    publish("手册", "半成品")
            self.assertEqual(visible(), expected)
            publish("手册", "第二版")
            self.assertEqual(visible(), {"第二版", "案例", "仍可查"})
            record = manifests.find_one({"title": "手册"})
            rollback_document(manifests, record["_id"], record["history"][0]["publication"], record["revision"])
            self.assertEqual(visible(), expected)

            from app.api.http.document_versions import compare_versions
            from pathlib import Path
            for version in "AB":
                path = Path(__file__).resolve().parents[1] / "evaluation/spec_diff" / f"Rev-{version}.md"
                publish("测试规范", path.read_text(encoding="utf8"))
            spec = manifests.find_one({"title": "测试规范"})
            a, b = [v["publication"] for v in spec["history"]]
            rollback_document(manifests, spec["_id"], a, spec["revision"])
            diff = compare_versions(spec["_id"], a, b, manifests)
            self.assertIn("-2 μA", [row["delta"] for row in diff["rows"]])
            self.assertEqual(manifests.find_one({"_id": spec["_id"]})["publication"], a)
