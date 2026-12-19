"""纯领域测试。输入均为脚本构造的快照，不启动模型或者文件服务。"""

import json
from unittest import TestCase

from core.domain.artifacts import ArtifactError
from core.domain.result_query import ResultDocument


class ResultQueryTests(TestCase):
    def test_tail_record_is_selected_before_pagination(self):
        rows = [{"id": i, "days": i % 7} for i in range(10_000)] + [{"id": 10_000, "days": 45}]
        doc = ResultDocument.parse(json.dumps({"ok": True, "orders": rows}))
        self.assertEqual((doc.kind, doc.total_rows, doc.columns), ("table", 10_001, ["id", "days"]))
        preview = doc.preview()
        self.assertTrue(preview["partial"])
        self.assertNotIn(rows[-1], preview["rows"])
        self.assertEqual(doc.read(offset=10_000, fields=["days"])["rows"], [{"days": 45}])
        self.assertEqual(doc.query(order_by="days", descending=True, limit=1)["rows"], rows[-1:])
        filtered = doc.query(filters=[{"field": "days", "operator": "gt", "value": 10}], fields=["id"])
        self.assertEqual(filtered["rows"], [{"id": 10_000}])
        stats = doc.query(metrics=[{"function": "count"}, {"function": "max", "field": "days"}])
        self.assertEqual(stats["rows"], [{"count": 10_001, "max_days": 45}])

    def test_grouping_filters_and_aggregate_sort_on_nested_path(self):
        rows = [
            {"team": "A", "hours": 5}, {"team": "B", "hours": 9}, {"team": "A", "hours": 2},
            {"team": "A", "hours": None}, {"team": "B", "hours": 1},
        ]
        doc = ResultDocument.parse(json.dumps({"payload": {"items": rows, "more": []}}))
        self.assertEqual(doc.kind, "json")
        path = "payload.items"
        options = dict(
            path=path, filters=[{"field": "hours", "operator": "gte", "value": 2}],
            group_by=["team"], metrics=[{"function": "count"}] + [
                {"function": fn, "field": "hours"} for fn in ["sum", "avg", "min", "max"]
            ], order_by="sum_hours", descending=True, limit=1,
        )
        first = doc.query(**options)
        self.assertEqual((first["matched"], first["total_rows"], first["next_offset"]), (3, 2, 1))
        self.assertEqual(first["rows"][0]["team"], "B")
        second = doc.query(**options, offset=first["next_offset"])
        self.assertEqual(second["rows"], [
            {"team": "A", "count": 2, "sum_hours": 7, "avg_hours": 3.5, "min_hours": 2, "max_hours": 5},
        ])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(doc.read(path=path, search="B", fields=["hours"])["rows"], [{"hours": 9}, {"hours": 1}])
        self.assertEqual(doc.read(path="payload.items.1.hours")["rows"], [9])
        self.assertEqual(doc.query(path=path, group_by=["team"])["rows"],
                         [{"team": "A", "count": 3}, {"team": "B", "count": 2}])
        doc.preview()["rows"][0]["payload"]["items"].clear()
        doc.read(path=path)["rows"][0]["hours"] = -1
        self.assertEqual(doc.read(path="payload.items.0.hours")["rows"], [5])

    def test_multi_array_requires_explicit_path_and_empty_aggregation_is_defined(self):
        doc = ResultDocument.parse('{"a":[],"b":[{"x":1}]}')
        with self.assertRaises(ArtifactError):
            doc.query()
        self.assertEqual(doc.query(path="a", metrics=[{"function": "count"}])["rows"], [{"count": 0}])
        result = doc.query(path="b", filters=[{"field": "x", "operator": "gt", "value": 5}],
                           metrics=[{"function": "avg", "field": "x"}])
        self.assertEqual(result["rows"], [{"avg_x": None}])

    def test_large_pages_remain_valid_json_and_keep_all_rows(self):
        rows = [{"id": n, "notes": "多行\n" * 42} for n in range(120)]
        doc = ResultDocument.parse(json.dumps(rows, ensure_ascii=False))
        self.assertLessEqual(len(json.dumps(doc.preview())), 1200)
        read, offset = [], 0
        while offset is not None:
            page = doc.read(offset=offset, limit=100)
            self.assertLessEqual(len(json.dumps(page)), 6000)
            self.assertTrue(page["rows"])
            read.extend(page["rows"])
            self.assertIn(page["next_offset"], (None, len(read)))
            offset = page["next_offset"]
        self.assertEqual(read, rows)

    def test_text_search_pagination_and_raw_character_offsets(self):
        doc = ResultDocument.parse("line 1\n中文 2\nline 3")
        self.assertEqual(doc.read(search="line", offset=1)["rows"], ["line 3"])
        self.assertEqual(doc.read(path="$", search="中文", limit=4)["rows"], ["中文 2"])
        raw = "中🌊" * 5000
        doc = ResultDocument.parse(raw)
        preview = doc.preview()
        self.assertTrue(raw.startswith(preview["prefix"]))
        self.assertLessEqual(len(json.dumps(preview)), 1200)
        self.assertEqual(doc.read(limit=10)["rows"], [raw[:10]])
        offset, parts = 0, []
        while offset is not None:
            page = doc.read(path=preview["read_path"], offset=offset, limit=4000)
            self.assertLessEqual(len(json.dumps(page)), 6000)
            self.assertGreater(len(page["rows"][0]), 0)
            parts.extend(page["rows"])
            offset = page["next_offset"]
        self.assertEqual("".join(parts), raw)

    def test_oversized_cell_is_accessible_by_path_without_breaking_a_row(self):
        record = {"id": 3, "notes": "A" * 8000 + "END"}
        doc = ResultDocument.parse(json.dumps([record]))
        with self.assertRaisesRegex(ArtifactError, "fields"):
            doc.query()
        self.assertEqual(doc.query(fields=["id"])["rows"], [{"id": 3}])
        page = doc.read(path="0.notes", search="END")
        self.assertEqual((page["unit"], page["offset"], page["rows"]), ("character", 8000, ["END"]))
        self.assertIsNone(page["next_offset"])

    def test_masking_precedes_preview_search_and_raw_reads(self):
        text = '[ { "key" : "secret" } ]'
        public = ResultDocument.parse(text, transform=lambda rows: [{"key": "***"}])
        for value in (public.preview(), public.read(path="$", limit=4000), public.query()):
            self.assertNotIn("secret", json.dumps(value))
        self.assertEqual(public.read(search="secret")["matched"], 0)
        unchanged = ResultDocument.parse(text, transform=lambda rows: rows)
        self.assertEqual(unchanged.read(path="$", limit=4000)["rows"], [text])

    def test_invalid_json_and_ambiguous_numbers_never_produce_statistics(self):
        for raw in ('[{"x":1,"x":2}]', '[{"x":NaN}]', '[{"x":Infinity}]', '[{"x":1e999}]', '[{"x":1}'):
            with self.subTest(raw=raw):
                doc = ResultDocument.parse(raw)
                self.assertEqual(doc.kind, "text")
                self.assertEqual(doc.read(path="$", limit=200)["rows"], [raw])
                with self.assertRaises(ArtifactError):
                    doc.query(metrics=[{"function": "count"}])

    def test_invalid_parameters_are_rejected_without_echoing_input(self):
        doc = ResultDocument.parse('[{"x":1,"ok":true},{"x":"one","ok":false}]')
        for params in (
            {"path": "../secret"}, {"path": "0.private"}, {"limit": 0}, {"limit": 101},
            {"offset": -1}, {"offset": True}, {"fields": "secret"}, {"fields": ["x", "x"]},
            {"fields": ["secret"]}, {"fields": [{}]},
        ):
            with self.subTest(params=params), self.assertRaises(ArtifactError) as error:
                doc.read(**params)
            self.assertNotIn("secret", str(error.exception))
        for params in (
            {"filters": "secret"}, {"filters": [{"field": "x", "operator": "exec", "value": "secret"}]},
            {"filters": [{"field": "x", "operator": "eq", "value": float("nan")}]},
            {"order_by": "x"}, {"descending": 1}, {"group_by": ["secret"]},
            {"metrics": [{"function": "sum", "field": "ok"}]},
            {"metrics": [{"function": "count", "alias": "secret"}]},
            {"metrics": [{"function": "count"}] * 17}, {"metrics": [{"function": "secret"}]},
        ):
            with self.subTest(params=params), self.assertRaises(ArtifactError) as error:
                doc.query(**params)
            self.assertNotIn("secret", str(error.exception))
