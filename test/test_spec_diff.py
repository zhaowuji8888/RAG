"""规格书版本对比的确定性回归测试。"""
from pathlib import Path
import unittest

from app.rag.spec_diff import compare_specs


def chunk(text, version="A", section="规格"):
    return dict(content=text, parent_title=section, file_title="Spec " + version,
                item_name="DEMO", chunk_id=10 if version == "A" else 20)


def table(headers, *rows):
    return "\n".join("| " + " | ".join(row) + " |" for row in
                     [headers, ["---"] * len(headers), *rows])


class SpecDiffTests(unittest.TestCase):
    def test_demo(self):
        root = Path(__file__).resolve().parents[1] / "evaluation/spec_diff"
        a, b = ([chunk((root / f"Rev-{v}.md").read_text(encoding="utf8"), v)] for v in "AB")
        result = compare_specs(a, b)
        rows = {r["status"]: r for r in result["rows"]}
        self.assertEqual(set(rows), {"限值收紧", "单位等价", "条件变更", "新增", "删除"})
        self.assertEqual(rows["限值收紧"]["delta"], "-2 μA")
        self.assertIn("10 µA", rows["限值收紧"]["before"]["quote"])
        self.assertEqual(rows["限值收紧"]["after"]["chunk_id"], 20)
        self.assertFalse(rows["条件变更"]["delta"])

    def test_reordered_conditions_and_multi_limit_columns(self):
        h = ["参数", "温度（°C）", "Min", "Typ", "Max", "单位"]
        a = [["电压", "25", "1", "2", "3", "V"], ["电压", "50", "1", "2", "3", "V"]]
        b = [a[1], ["电压", "25", "1.1", "2", "4", "V"]]
        rows = compare_specs([chunk(table(h,*a))], [chunk(table(h,*b))])["rows"]
        self.assertCountEqual([r["status"] for r in rows], ["相同"]*4 + ["限值收紧", "限值放宽"])

    def test_temperature_matrix_header_units_and_caption_change(self):
        h = ["温区（°C）", "最大误差（°C）"]
        data = table(h, ["-20 至 50", "±0.1"])
        old = "VDD=3.3 V\n\n" + data
        new = old.replace("3.3", "3.6").replace("±0.1", "±0.2")
        row, = compare_specs([chunk(old)], [chunk(new)])["rows"]
        self.assertEqual((row["status"], row["delta"]), ("条件变更", ""))
        self.assertIn("VDD=3.6", row["after"]["quote"])

    def test_ambiguous_conditions_and_incompatible_units(self):
        h = ["测试项", "条件", "值"]
        a = table(h, ["I", "a", "4 mA"], ["I", "b", "5 mA"], ["V", "a", "2 V"])
        b = table(h, ["I", "c", "4 mA"], ["V", "a", "2 mV/s"])
        rows = compare_specs([chunk(a)], [chunk(b)])["rows"]
        self.assertTrue(all(r["status"] == "需核对" and not r["delta"] for r in rows))

    def test_models_and_limit_types_are_separate(self):
        h = ["型号", "参数", "限值类型", "值"]
        a = table(h, ["X1","电流","典型","2 mA"], ["X2","电流","上限","2 mA"])
        b = table(h, ["X1","电流","上限","2 mA"])
        statuses = [r["status"] for r in compare_specs([chunk(a)], [chunk(b)])["rows"]]
        self.assertCountEqual(statuses, ["新增","删除","删除"])

    def test_fenced_example_and_unsupported_headers(self):
        bad = table(["名称","说明"], ["X","文字"])
        fenced = chr(96)*3 + "\n" + table(["测试项","上限"], ["X","3 V"]) + "\n" + chr(96)*3
        res = compare_specs([chunk(bad + "\n\n" + fenced)], [])
        self.assertEqual((res["rows"], res["skipped_before"]), ([], 1))
