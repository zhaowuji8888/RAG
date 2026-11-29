"""隔离外部存储与模型，验证发布、证据校验和规格表切分的边界。"""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.rag.document_versions import (
    VersionConflict, publish_document, rollback_document, version_history, visibility_filter,
)
from app.rag.evidence import grounded_lines, validate_claim
from app.rag.table_chunks import split_around_tables


class MemoryManifest:
    def __init__(self):
        self.rows = {}

    def find_one(self, query):
        return self.rows.get(query["_id"])

    def update_one(self, query, update, upsert=False):
        row = self.rows.get(query["_id"])
        if row is None and upsert:
            row = self.rows.setdefault(query["_id"], {"_id": query["_id"]})
        if row is None:
            return SimpleNamespace(matched_count=0)
        for key, value in query.items():
            if value == {"$exists": False}:
                if key in row:
                    return SimpleNamespace(matched_count=0)
            elif row.get(key) != value:
                return SimpleNamespace(matched_count=0)
        row.update(update["$set"])
        for key, value in update.get("$inc", {}).items():
            row[key] = row.get(key, 0) + value
        for key, value in update.get("$push", {}).items():
            row.setdefault(key, []).append(value)
        for key, value in update.get("$addToSet", {}).items():
            if value not in row.setdefault(key, []):
                row[key].append(value)
        return SimpleNamespace(matched_count=1)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.manifests = MemoryManifest()
        self.rows = []

    def insert(self, rows):
        self.rows.extend(rows)
        return len(rows)

    def publish(self, title, contents, insert=None, discard=None, **state):
        chunks = [dict(title="参数", file_title=title, content=s) for s in contents]
        publish_document(dict(item_name="TMP117", file_title=title, **state), chunks,
                         self.manifests, insert or self.insert, discard)

    def visible(self):
        active = {r["publication"] for r in self.manifests.rows.values()}
        return [r["content"] for r in self.rows if r["publication"] in active]

    def test_same_model_two_documents_and_retry(self):
        self.publish("手册", ["旧规格"])
        self.publish("应用笔记", ["接线"])
        self.publish("手册", ["旧规格"])
        self.assertEqual(len(self.rows), 2)
        self.publish("手册", ["新规格"])
        self.assertCountEqual(self.visible(), ["新规格", "接线"])

    def test_partial_batch_failure_then_retry(self):
        self.publish("手册", ["旧规格"])
        def partial(rows):
            self.assertEqual(self.visible(), ["旧规格"])
            return self.insert(rows) if len(rows) == 128 else 0

        def discard(batch):
            self.rows[:] = [r for r in self.rows if r["publication"] != batch]

        with self.assertRaises(RuntimeError):
            self.publish("手册", ["新"] * 129, partial, discard)
        self.assertEqual(self.visible(), ["旧规格"])
        self.assertEqual(len(self.rows), 1)
        self.publish("手册", ["新"] * 129)
        self.assertEqual(len(self.visible()), 129)

    def test_failed_manifest_commit_keeps_previous_publication(self):
        self.publish("手册", ["旧"])
        def fail(*args, **kwargs):
            raise ConnectionError
        self.manifests.update_one = fail
        with self.assertRaises(ConnectionError):
            self.publish("手册", ["新"])
        self.assertEqual(self.visible(), ["旧"])

    def test_overlapping_updates_never_mix_batches(self):
        self.publish("手册", ["初版"])
        def overlapping(rows):
            self.publish("手册", ["第二批"])
            self.assertEqual(self.visible(), ["第二批"])
            return self.insert(rows)
        self.publish("手册", ["第一批 A", "第一批 B"], overlapping)
        self.assertEqual(self.visible(), ["第一批 A", "第一批 B"])

    def test_explicit_id_rename_and_source_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.md"
            source.write_text("same bytes", encoding="utf8")
            meta = dict(document_id="DS1", document_version="D", local_file_path=str(source))
            self.publish("英文手册", ["首次解析"], **meta)
            self.publish("英文手册", ["重复解析"], **meta)
            self.assertEqual(len(self.rows), 1)
            self.publish("中文文件名", ["再次发布"], **meta)
        record, = self.manifests.rows.values()
        self.assertCountEqual(record["legacy_titles"], ["英文手册", "中文文件名"])
        self.assertEqual(record["version"], "D")
        self.assertEqual(self.visible(), ["再次发布"])

    def test_rollback_by_publication_and_roll_forward(self):
        self.publish("手册", ["A"], document_version="Rev", document_id="ds")
        key, = self.manifests.rows
        a = self.rows[-1]["publication"]
        self.publish("更名手册", ["B"], document_version="Rev", document_id="ds")
        b = self.rows[-1]["publication"]
        self.publish("笔记", ["接线"])
        other = self.rows[-1]["publication"]
        rollback_document(self.manifests, key, a, 2)
        self.assertCountEqual(self.visible(), ["A", "接线"])
        record = self.manifests.rows[key]
        self.assertEqual(record["title"], "手册")
        self.assertEqual(len(record["history"]), 2)
        self.assertEqual(record["revision"], 3)
        rollback_document(self.manifests, key, a, 3)
        self.assertEqual(record["revision"], 3)
        with self.assertRaises(KeyError):
            rollback_document(self.manifests, key, other, 3)
        with self.assertRaises(VersionConflict):
            rollback_document(self.manifests, key, b, 2)
        rollback_document(self.manifests, key, b, 3)
        self.assertCountEqual(self.visible(), ["B", "接线"])
        self.assertEqual(len(self.rows), 3)

    def test_intervening_publish_rejects_stale_rollback(self):
        self.publish("手册", ["A"])
        key, = self.manifests.rows
        a = self.rows[-1]["publication"]
        self.publish("手册", ["B"])
        original = self.manifests.update_one
        def race(query, update, **kwargs):
            if "revision" in query:
                self.publish("手册", ["C"])
            return original(query, update, **kwargs)
        with patch.object(self.manifests, "update_one", side_effect=race):
            with self.assertRaises(VersionConflict):
                rollback_document(self.manifests, key, a, 2)
        self.assertEqual(self.visible(), ["C"])

    def test_pre_upgrade_active_version_is_preserved(self):
        self.publish("手册", ["旧"])
        key, = self.manifests.rows
        record = self.manifests.rows[key]
        for field in ("history", "revision", "document_id"):
            del record[field]
        old, = version_history(record)
        self.assertIsNone(old["published_at"])
        self.publish("手册", ["新"])
        self.assertEqual(len(record["history"]), 2)
        rollback_document(self.manifests, key, old["publication"], 1)
        self.assertEqual(self.visible(), ["旧"])

    def test_visibility_retains_unmigrated_files_and_escapes_names(self):
        self.publish('测"试', ["数值"])
        expr = visibility_filter(["TMP117"], self.manifests.rows.values())
        self.assertIn('not (exists $meta["publication"])', expr)
        self.assertIn(json.dumps('测"试', ensure_ascii=False), expr)
        self.assertIn(next(iter(self.manifests.rows.values()))["publication"], expr)
        self.assertNotIn(' in []', visibility_filter(["旧型号"], []))


class EvidenceTests(unittest.TestCase):
    docs = [dict(text="条件 A 的典型电流为 3.5 μA。", file_title="测试规范",
                 parent_title="表 1", version="D", item_name="TMP117")]

    def claim(self, **overrides):
        row = dict(source=1, claim="典型电流为 3.5 μA。", quote=self.docs[0]["text"])
        return json.dumps(dict(row, **overrides), ensure_ascii=False)

    def test_only_verified_claims_are_streamed(self):
        valid = self.claim()
        result = list(grounded_lines(["{}\n" + valid[:4], valid[4:] + "\n", self.claim(source=2)], self.docs))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1]["section"], "表 1")
        self.assertEqual(result[0][1]["version"], "D")
        self.assertIn("[1]", result[0][0])

    def test_question_asking_maximum_with_only_typical_evidence(self):
        text, citation = validate_claim(self.claim(), self.docs, "该条件下的最大电流是多少？")
        self.assertIn("未给出所问的最大值", text)
        self.assertIn("3.5 μA", citation["quote"])

    def test_rejects_neighboring_model_with_identical_value(self):
        candidates = self.docs + [dict(self.docs[0], item_name="TMP116")]
        self.assertIsNone(validate_claim(self.claim(), candidates, "TMP116 的电流是多少？"))
        self.assertIsNotNone(validate_claim(self.claim(), candidates, "比较 TMP116 和 TMP117 的电流"))

    def test_table_column_units_and_hex_registers(self):
        table = "| 电压（V） | 电流（mA） |\n| --- | --- |\n| 12 | 3 |"
        docs = [dict(text=table)]
        self.assertIsNotNone(validate_claim(self.claim(quote=table, claim="电流为 3 mA。"), docs))
        self.assertIsNone(validate_claim(self.claim(quote=table, claim="电流为 12 mA。"), docs))
        docs = [dict(text="寄存器地址 0x0F")]
        self.assertIsNone(validate_claim(self.claim(quote=docs[0]["text"], claim="地址 0x0C"), docs))

    def test_invalid_quote_number_unit_or_limit(self):
        for change in [dict(quote="未出现的句子"), dict(claim="电流为 7 μA。"),
                       dict(claim="典型电流为 3.5 mA。"), dict(claim="最大电流为 3.5 μA。"),
                       dict(source=True), dict(quote="")]:
            with self.subTest(change=change):
                self.assertIsNone(validate_claim(self.claim(**change), self.docs))
        self.assertEqual(list(grounded_lines(["{}", "非法 JSON"], [])), [])


class TableTests(unittest.TestCase):
    def test_each_split_has_header_condition_unit_and_footnote(self):
        rows = [f"| {i} | {i * 2} |" for i in range(16)]
        body = "\n".join(["条件为 25 °C", "| 档位 | 电流（μA） |", "| --- | --- |", *rows, "", "注：仅为典型值。"])
        chunks = [s for s in split_around_tables(body, 80, lambda s: [s]) if "|" in s]
        self.assertGreater(len(chunks), 1)
        for part in chunks:
            for required in ("条件为 25 °C", "电流（μA）", "注：仅为典型值。"):
                self.assertIn(required, part)
        for row in rows:
            self.assertEqual(sum(row in c for c in chunks), 1)

    def test_html_table_retains_merged_cells(self):
        table = '<table><tr><th rowspan="2">单位</th></tr><tr><td>mV</td></tr></table>'
        self.assertIn(table, list(split_around_tables(table, 28, lambda x: [x])))


if __name__ == "__main__":
    unittest.main()
