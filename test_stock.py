"""回归检查使用临时副本，不修改本机库存。"""
import contextlib
from copy import deepcopy
from io import StringIO
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import stock as st


class InventoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "data").mkdir()
        for table, cols in (("parts", st.PARTS), ("photos", st.PHOTOS), ("events", st.EVENTS)):
            (self.root / "data" / f"{table}.csv").write_bytes(st.as_csv([], cols))
        shutil.copytree(st.ROOT / "tools", self.root / "tools")
        self.parts = st.read_table(self.root / "data/parts.csv", st.PARTS)
        self.photos = st.read_table(self.root / "data/photos.csv", st.PHOTOS)
        self.events = st.read_table(self.root / "data/events.csv", st.EVENTS)
        self.pid = "TestPart"
        part = dict(zip(st.PARTS, (self.pid, "测试", "样品", "Test", "Sample", "0603",
                                  "10 kΩ", "", "精确", "")))
        self.parts.append(part)
        (self.root / "data/parts.csv").write_bytes(st.as_csv(self.parts, st.PARTS))

    def command(self, line):
        args = st.parser().parse_args(line.split())
        out = StringIO()
        with contextlib.redirect_stdout(out):
            st.run(args, self.root)
        return out.getvalue()

    def test_receive_consume_count_and_return(self):
        self.command("receive TestPart LotA 6 --id a")
        self.command("receive TestPart LotB 3 --id b")
        self.command("use TestPart LotA 4 --id c")
        self.command("return TestPart LotA 1 --id d")
        self.command("count TestPart LotB 1 --id e")
        self.assertIn("可用 4", self.command("find TestPart"))
        self.assertIn("缺口 1 件", self.command("need TestPart 5"))
        self.command("check")
        self.command("count TestPart LotA 0 --id f")
        self.assertIn("可用 1", self.command("find TestPart"))

    def test_concurrent_writers_cannot_overwrite_each_other(self):
        process = st.process

        def overlapping_write(args, root):
            with self.assertRaisesRegex(ValueError, "锁定账本"):
                self.command("receive TestPart B 2 --id b")
            with self.assertRaisesRegex(ValueError, "锁定账本"):
                self.command("build")
            return process(args, root)

        with patch.object(st, "process", side_effect=overlapping_write):
            self.command("receive TestPart A 1 --id a")
        self.command("receive TestPart B 2 --id b")
        self.assertIn("可用 3", self.command("find TestPart"))
        self.command("check")

    def test_errors_do_not_write(self):
        self.command("receive TestPart LotA 3 --id a --date 2026-12-19")
        p = self.root / "data/events.csv"
        before = p.read_bytes()
        for bad in ("use TestPart LotA 4 --id b", "use TestPart LotA 1 --id a",
                    "use TestPart LotA -3 --id b", "return TestPart LotX 2 --id c",
                    "count TestPart LotA 6 --id d --date 2026-01-01",
                    "receive TestPart LotA 5 --id e", "count TestPart LotA 1 --id f --note =9",
                    "receive Unknown New 3 --id g"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.command(bad)
            self.assertEqual(before, p.read_bytes())

    def test_cannot_return_other_lots_or_more_than_withdrawn(self):
        self.command("receive TestPart A 4 --id a")
        self.command("receive TestPart B 5 --id b")
        self.command("use TestPart A 3 --id c")
        self.command("return TestPart A 1 --id d")
        for bad in ("return TestPart A 3 --id e", "return TestPart B 1 --id f"):
            with self.assertRaisesRegex(ValueError, "退回数超过"):
                self.command(bad)
        self.command("return TestPart A 2 --id g")
        self.assertIn("可用 9", self.command("find TestPart"))

    def test_filled_count_sheet_not_overwritten(self):
        row = dict(zip(st.PHOTOS, ("77777","2026-12-19","LotA",self.pid,"5","","袋标","")))
        (self.root / "data/photos.csv").write_bytes(st.as_csv([row], st.PHOTOS))
        self.command("build")
        sheet = self.root / "pending.csv"
        filled = dict(st.read_table(sheet, st.SHEET)[0], 实点数="0")
        before = st.as_csv([filled], st.SHEET)
        sheet.write_bytes(before)
        for command in ("build", "receive TestPart LotB 1 --id x"):
            with self.assertRaisesRegex(ValueError, "已填"):
                self.command(command)
        self.assertEqual(sheet.read_bytes(), before)
        self.assertEqual(st.read_table(self.root / "data/events.csv", st.EVENTS), [])

    def test_photo_evidence_and_duplicate(self):
        sample = dict(zip(st.PHOTOS, ("99999","2026-12-19","LotZ",self.pid,"100","","袋标","")))
        closeup = dict(sample, 照片编号="99998", 袋标数="", 数量依据="特写")
        rows = self.photos + [sample, closeup]
        (self.root / "data/photos.csv").write_bytes(st.as_csv(rows, st.PHOTOS))
        self.assertIn("先实点", self.command("need TestPart 1"))
        with self.assertRaises(ValueError):
            self.command("use TestPart LotZ 1 --id a")
        self.command("count TestPart LotZ 12 --id b")
        detail = st.read_table(self.root / "data/events.csv", st.EVENTS)
        self.assertEqual(detail[-1]["数量"], "12")
        self.assertIn("可用 12", self.command("find TestPart"))
        for extra in (sample, dict(sample, 照片编号="99997"),
                      dict(closeup, 照片编号="99996", 批次ID="LotMissing")):
            with self.assertRaises(ValueError):
                st.compute(self.parts, rows + [extra], self.events)

    def test_import_counts_and_reject_duplicate_or_mismatched_rows(self):
        sample = dict(zip(st.PHOTOS, ("99999","2026-12-19","LotZ",self.pid,"100","","袋标","")))
        rows = self.photos + [sample, dict(sample, 照片编号="99998", 批次ID="LotY")]
        (self.root / "data/photos.csv").write_bytes(st.as_csv(rows, st.PHOTOS))
        self.command("build")
        blank = st.read_table(self.root / "pending.csv", st.SHEET)
        filled = [dict(row, 实点数="0" if row["批次ID"] == "LotZ" else "6")
                  for row in blank if row["物料ID"] == self.pid]
        target = self.root / "actual.csv"
        args = st.parser().parse_args(["import-counts", str(target)])
        for bad in (filled * 2, [filled[0], dict(filled[1], 品名="不同料")], blank):
            target.write_bytes(st.as_csv(bad, st.SHEET))
            with self.assertRaises(ValueError):
                st.run(args, self.root)
            self.assertEqual(self.events, st.read_table(self.root / "data/events.csv", st.EVENTS))
        target.write_bytes(st.as_csv(filled, st.SHEET))
        with contextlib.redirect_stdout(StringIO()):
            st.run(args, self.root)
        self.assertIn("可用 6", self.command("find TestPart"))
        with self.assertRaises(ValueError):
            st.run(args, self.root)

    def test_ambiguous_identity_blocks_usage(self):
        self.parts[-1]["识别"] = "待核"
        (self.root / 'data/parts.csv').write_bytes(st.as_csv(self.parts, st.PARTS))
        self.command("receive TestPart LotY 4 --id a")
        self.assertIn("暂不抵扣", self.command("need TestPart 1"))
        with self.assertRaises(ValueError):
            self.command("use TestPart LotY 2 --id b")

    def test_reclassification_does_not_invalidate_prior_usage(self):
        self.command("receive TestPart A 5 --id a")
        self.command("use TestPart A 3 --id b")
        self.command("return TestPart A 1 --id c")
        self.parts[-1]["识别"] = "待核"
        (self.root / "data/parts.csv").write_bytes(st.as_csv(self.parts, st.PARTS))
        self.command("build")
        self.command("check")
        self.assertIn("可用 0", self.command("need TestPart 1"))
        for cmd in ("use", "return"):
            with self.assertRaisesRegex(ValueError, "型号待核"):
                self.command(f"{cmd} TestPart A 1 --id d")
        self.command("count TestPart A 3 --id e")
        self.parts[-1]["识别"] = "精确"
        (self.root / "data/parts.csv").write_bytes(st.as_csv(self.parts, st.PARTS))
        self.assertIn("可用 3", self.command("find TestPart"))

    def test_bad_source_and_stale_views(self):
        self.command("receive TestPart LotA 1 --id a")
        for name in ("index.html", "inventory.csv", "inspection.csv", "pending.csv"):
            file = self.root / name
            data = file.read_bytes()
            file.write_bytes(data + b"x")
            with self.assertRaises(ValueError):
                self.command("check")
            self.command("build")
            self.assertEqual(file.read_bytes(), data)
        for field, text in (("品名", "=1+1"), ("参考资料", "javascript:alert(1)"),
                            ("品牌", "Q" + ":/" + "example"), ("物料ID", "Bad ID")):
            rows = deepcopy(self.parts)
            rows[-1][field] = text
            with self.assertRaises(ValueError):
                st.validate_row(rows[-1], st.PARTS)
                st.compute(rows, self.photos, st.read_table(self.root / "data/events.csv", st.EVENTS))

    def test_standalone_page_escapes_user_text(self):
        payload = [{"标题": "</script><script>bad()</script>"}]
        with self.assertRaises(ValueError):
            st.validate_row({"照片编号":"bad/name"},["照片编号"])
        self.parts[-1]["规格"] = payload[0]["标题"]
        (self.root / "data/parts.csv").write_bytes(st.as_csv(self.parts, st.PARTS))
        self.command("receive TestPart LotX 6 --id a")
        self.assertNotIn(payload[0]["标题"], (self.root / "index.html").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
