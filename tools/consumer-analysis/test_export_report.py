from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from analysis import CONCENTRATION_FIELDS, STATUSES, analyze, comparison_insights, stats
from export_report import (SHEETS, aggregate, change_phrase, concentration_facts, concentration_rows,
                           create_workbook, main, rebuild_from_checkpoints, verify_saved_aggregate)
from fetch_data import (DAY_SQL, FIELDS, batch_lock, checkpoint_records, collect, digest,
                        normalized_row, output_paths, read_json, save_json, validate_analysis)


def configuration(**changes):
    return validate_analysis({"start": "2026-11-16", "end": "2026-12-07", "top_n": 2,
                              "high_consumer_weekly_usd": "0.05", "spend_band_edges_usd": ["0.1", "1", "10"],
                              "include_country_names": False, **changes})


def records():
    result = []
    for offset in range(21):
        day, week = date(2026, 11, 16) + timedelta(days=offset), offset // 7
        for uid in range(1, 7):
            if uid == 3 and week > 0:
                continue
            normal = 100 if uid == 1 or uid == 2 and week != 1 or uid == 3 else 0
            lucky = 200 if uid == 4 and week == 1 else 0
            game = 300 if uid == 6 and week == 2 else 0
            shop = 999 if uid == 5 else 0
            country = "US" if uid == 3 else "BR" if uid == 6 else "PH"
            result.append((day, [uid, country, normal, lucky, game, shop, 1, 2, 3, 4]))
    return result


def legacy_data(data):
    saved = copy.deepcopy(data)
    saved["schema_version"] = 1
    groups = [saved["totals"], *saved["weekly"], *saved["countries"], *saved["country_weeks"]]
    for group in groups:
        for metric in group["metrics"]:
            for field in CONCENTRATION_FIELDS:
                del metric[field]
    return saved


def metric_for_amounts(amounts, top_n=2):
    return stats(({"tokens": [amount, 0, 0, 0, 0, 0, 0, 0]} for amount in amounts), top_n)["metrics"][0]


class FakeReader:
    def __init__(self, source, fail_day=None):
        self.source, self.fail_day, self.calls = source, fail_day, []

    def query(self, sql, parameters=()):
        if sql != DAY_SQL:
            raise AssertionError("unexpected SQL")
        self.calls.append(parameters[0])
        for day, values in self.source:
            if int(day.strftime("%Y%m%d")) != parameters[0]:
                continue
            uid, country, *amounts = values
            yield {"user_id": uid, "country_code": country, **dict(zip(FIELDS, amounts))}
            if parameters[0] == self.fail_day:
                raise ValueError("simulated interruption")

    def close(self):
        pass


class AnalysisTests(unittest.TestCase):
    def test_concentration_exact_coverage_rounding_and_zero_consumption(self):
        metric = metric_for_amounts([80, 10, 10, 0])
        self.assertEqual(metric["consumers"], 3)
        self.assertEqual(metric["top_one_percent_count"], 1)
        self.assertEqual(metric["top_one_percent_tokens"], 80)
        self.assertEqual(metric["eighty_percent_user_count"], 1)
        self.assertEqual(metric_for_amounts([79, 11, 10])["eighty_percent_user_count"], 2)
        metric = metric_for_amounts([1] * 101)
        self.assertEqual(metric["top_one_percent_count"], 2)
        self.assertEqual(metric["eighty_percent_user_count"], 81)
        large = 2**53 + 1
        metric = metric_for_amounts([large, large, 1])
        self.assertEqual(metric["top_one_percent_tokens"], large)
        self.assertEqual(metric["tokens"], large * 2 + 1)
        self.assertEqual(metric["eighty_percent_user_count"], 2)
        empty = metric_for_amounts([0, 0])
        self.assertIsNone(empty["eighty_percent_user_count"])
        rows = concentration_rows(empty, metric, 2)
        self.assertEqual(rows[0]["before"], "无分母")
        self.assertEqual(rows[2]["before"], "无消费")
        self.assertEqual(rows[2]["delta"], "不可比较")

    def test_concentration_values_with_constant_total_and_population_changes(self):
        concentrated = metric_for_amounts([80, 5, 5, 5, 5])
        dispersed = metric_for_amounts([10] * 10)
        self.assertEqual(concentrated["tokens"], dispersed["tokens"])
        rows = concentration_rows(concentrated, dispersed, 2)
        self.assertEqual((rows[0]["before"], rows[0]["after"], rows[0]["delta"]), (0.85, 0.2, -65.0))
        self.assertEqual(rows[1]["delta"], -70.0)
        self.assertEqual((rows[2]["before"], rows[2]["after"], rows[2]["delta"]), (1, 8, 7))
        self.assertEqual(rows[3]["delta"], 60.0)
        self.assertIn("80.00%至10.00%", concentration_facts(concentrated, dispersed, 2))
        self.assertEqual(concentration_rows(dispersed, concentrated, 2)[0]["delta"], 65.0)
        self.assertTrue(all(row["delta"] == 0 for row in concentration_rows(dispersed, dispersed, 2)))
        previous, current = metric_for_amounts([45, 45, 10]), metric_for_amounts([50, 25, 25])
        rows = concentration_rows(previous, current, 2)
        self.assertEqual(rows[0]["delta"], -15.0)
        self.assertEqual(rows[1]["delta"], 5.0)
        self.assertTrue(all("direction" not in row and "judgment" not in row for row in rows))

    def test_legacy_comparison_still_checks_all_original_values(self):
        data = analyze(records(), configuration())
        self.assertEqual(data["schema_version"], 2)
        saved = legacy_data(data)
        verify_saved_aggregate(data, saved)
        saved["totals"]["metrics"][0]["tokens"] += 1
        with self.assertRaisesRegex(ValueError, "不一致"):
            verify_saved_aggregate(data, saved)
        saved = copy.deepcopy(data)
        saved["weekly"][0]["metrics"][0]["eighty_percent_user_count"] += 1
        with self.assertRaisesRegex(ValueError, "不一致"):
            verify_saved_aggregate(data, saved)

    def test_independent_metrics_and_exact_migration(self):
        data = analyze(records(), configuration())
        self.assertEqual(data["totals"]["active_count"], 6)
        self.assertEqual(data["totals"]["metrics"][0]["consumers"], 5)
        self.assertEqual(data["totals"]["metrics"][4]["consumers"], 1)
        self.assertEqual(data["totals"]["metrics"][4]["tokens"], 999 * 21)
        self.assertEqual(len(data["full_weeks"]), 3)
        latest = {row["status"]: row for row in data["migrations"] if row["week"] == "2026-11-30" and row["metric"] == 0}
        self.assertEqual({key: value["count"] for key, value in latest.items()},
                         dict(zip(STATUSES, [1, 1, 1, 1, 0])))
        previous, current = data["weekly"][1:]
        self.assertEqual(sum(row["delta_tokens"] for row in latest.values()),
                         current["metrics"][0]["tokens"] - previous["metrics"][0]["tokens"])
        self.assertEqual(sum(row["tokens"][0] for row in data["users"]), data["totals"]["tokens"][0])

    def test_fixed_original_top_cohort_and_membership(self):
        data = analyze(records(), configuration())
        previous, current = data["weekly"][1:]
        insights = comparison_insights(data, previous, current)
        original, others = insights["fixed_cohorts"]
        self.assertEqual((original["previous_tokens"], original["current_tokens"], original["delta_tokens"]), (2100, 700, -1400))
        self.assertEqual(others["delta_tokens"], 2800)
        self.assertEqual(insights["membership"], {"top_retained": 1, "top_entered": 1, "top_exited": 1,
                                                  "high_retained": 1, "high_entered": 2, "high_exited": 1})
        self.assertEqual(insights["top_exits"], {"still_consuming": 0, "active_zero": 1, "inactive": 0})
        self.assertEqual((insights["entered_consumers"], insights["stopped_consumers"]), (2, 1))
        self.assertEqual(sum(row["delta_tokens"] for row in insights["countries"]), 1400)

    def test_missing_day_prevents_comparison_across_gap(self):
        data = analyze(((day, row) for day, row in records() if day != date(2026, 11, 24)), configuration())
        self.assertEqual(data["source"]["missing_days"], ["2026-11-24"])
        self.assertFalse(data["weekly"][1]["complete"])
        self.assertEqual(data["migrations"], [])
        self.assertIsNone(data["weekly"][2]["top_overlap"])
        self.assertEqual(next(row for row in data["high_users"] if row["user_id"] == 1)["max_high_streak"], 1)

    def test_band_boundaries_and_large_integer_precision(self):
        day = date(2026, 11, 16)
        values = [0, 999, 1000, 9999, 10000, 100000, 2**53 + 1]
        data = analyze([(day, [i + 1, "PH", value, 0, 0, 0, 0, 0, 0, 0]) for i, value in enumerate(values)], configuration())
        bands = [row for row in data["bands"] if row["metric"] == 0]
        self.assertEqual([row["count"] for row in bands], [1, 1, 2, 1, 2])
        self.assertEqual(data["totals"]["metrics"][0]["tokens"], sum(values))
        self.assertEqual(sum(row["tokens"] for row in bands), sum(values))

    def test_country_conflicts_and_duplicate_keys_fail(self):
        source = records()
        source[6][1][1] = "XX"
        with self.assertRaisesRegex(ValueError, "country_code"):
            analyze(source, configuration())
        with self.assertRaisesRegex(ValueError, "递增"):
            analyze([records()[0], records()[0]], configuration())

    def test_top_ranking_uses_positive_users_and_deterministic_ties(self):
        source = [(day, [uid, "PH", 10 if uid <= 3 else 0, 0, 0, 0, 0, 0, 0, 0])
                  for day in (date(2026, 11, 16) + timedelta(days=i) for i in range(7)) for uid in range(1, 5)]
        data = analyze(source, configuration(end="2026-11-23", high_consumer_weekly_usd="100"))
        self.assertEqual([row["user_id"] for row in data["high_users"]], [1, 2])
        self.assertEqual(data["weekly"][0]["top_count"], 2)
        self.assertEqual(data["weekly"][0]["metrics"][0]["consumers"], 3)

    def test_nulls_and_noninteger_amounts(self):
        row = {"user_id": 1, "country_code": " ph ", **dict.fromkeys(FIELDS)}
        values, nulls = normalized_row(row)
        self.assertEqual(values, [1, "PH", *([0] * 8)])
        self.assertEqual(nulls, 8)
        row[FIELDS[0]] = Decimal("1.1")
        with self.assertRaises(ValueError):
            normalized_row(row)

    def test_open_day_and_invalid_configuration(self):
        with self.assertRaises(ValueError):
            configuration(start="2999-01-01", end="2999-01-02")
        with self.assertRaises(ValueError):
            configuration(spend_band_edges_usd=["1", "1"])
        with self.assertRaises(ValueError):
            configuration(high_consumer_weekly_usd=0.5)
        data = analyze(records(), configuration(), capture_day=date(2026, 12, 6))
        self.assertFalse(data["weekly"][-1]["complete"])

    def test_empty_data_and_exported_text_types(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = analyze([], configuration())
            create_workbook(empty, Path(directory) / "empty.xlsx")
            data = analyze(records(), configuration(), country_names={"PH": "=1+1"})
            output = Path(directory) / "report.xlsx"
            create_workbook(data, output)
            workbook = load_workbook(output, read_only=False, data_only=False)
            try:
                self.assertEqual(workbook.sheetnames, SHEETS)
                self.assertEqual(workbook.active.title, "分析汇总")
                self.assertEqual(workbook["用户消费汇总"].max_row, 13)
                self.assertEqual(workbook["用户消费汇总"]["C8"].data_type, "s")
                names = [cell for row in workbook["国家消费分析"].iter_rows(min_row=8) for cell in row if cell.value == "=1+1"]
                self.assertTrue(names)
                self.assertTrue(all(cell.data_type == "s" for cell in names))
                summary = list(workbook["分析汇总"].iter_rows(values_only=True))
                period_header = next(i for i, row in enumerate(summary) if "期间金额($)" in row)
                expected = (Decimal(data["totals"]["metrics"][0]["tokens"]) / 10000).quantize(Decimal("0.01"))
                self.assertEqual(summary[period_header + 1][2], float(expected))
                self.assertIn("本期 2026-11-30至2026-12-06", workbook["分析汇总"]["B5"].value)
                self.assertTrue(any(isinstance(cell, str) and "总消费增加0.14美元" in cell for row in summary for cell in row))
                decreases = next(i for i, row in enumerate(summary) if "消费减少最多的5个用户（按金额增减排序）" in row)
                increases = next(i for i, row in enumerate(summary) if "消费增加最多的5个用户（按金额增减排序）" in row)
                self.assertEqual(summary[decreases + 2][2], "4")
                self.assertEqual(summary[increases + 2][2], "6")
                self.assertEqual(workbook["用户消费汇总"]["C8"].border.left.style, "thin")
                self.assertEqual(workbook["用户消费汇总"]["C8"].border.bottom.style, "dashed")
                self.assertEqual(workbook["用户消费汇总"]["C9"].fill.fgColor.rgb, "00F3F7FA")
                self.assertEqual(workbook["用户消费汇总"].freeze_panes, "E8")
                self.assertEqual(workbook["国家每周变化"].freeze_panes, "G8")
                self.assertEqual(workbook["消费集中度趋势"].max_row, 22)
                concentration = list(workbook["消费集中度趋势"].iter_rows(min_row=8, max_row=10, values_only=True))
                self.assertEqual([row[1] for row in concentration], ["三类消费总额"] * 3)
                self.assertEqual([row[9] for row in concentration], [3, 2, 2])
                self.assertTrue(any("消费集中度数值对比" in cell for row in summary for cell in row if isinstance(cell, str)))
                summary_text = [cell for row in summary for cell in row if isinstance(cell, str)]
                for word in ("改善", "加重", "更集中", "更分散", "依赖加深", "消费基础扩大"):
                    self.assertFalse(any(word in text for text in summary_text), word)
                self.assertEqual(workbook.calculation.calcMode, "autoNoTable")
                # A country with no users in the last week remains visible as a zero row.
                rows = list(workbook["国家每周变化"].iter_rows(min_row=8, values_only=True))
                self.assertTrue(any(row[1].date() == date(2026, 11, 30) and row[3] == "US"
                                    and row[5] == "三类消费总额" and row[9] == 0 for row in rows))
            finally:
                workbook.close()
            with self.assertRaises(ValueError):
                create_workbook(data, output)

    def test_decline_headline_and_no_comparable_period(self):
        source = records()
        for day, row in source:
            if day >= date(2026, 11, 30) and row[0] in (2, 6):
                row[2:6] = [0, 0, 0, 0]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "decline.xlsx"
            create_workbook(analyze(source, configuration()), output)
            workbook = load_workbook(output, read_only=True)
            try:
                texts = [cell for row in workbook["分析汇总"].iter_rows(values_only=True) for cell in row if isinstance(cell, str)]
                self.assertTrue(any("总消费减少0.14美元" in text for text in texts))
                self.assertTrue(any("消费人数净减少1人" in text for text in texts))
            finally:
                workbook.close()

    def test_small_changes_and_flat_period_are_explained(self):
        self.assertEqual(change_phrase(1, "美元", Decimal("10000")), "增加不足0.01美元")
        source = [(day, [1, "PH", 100, 0, 0, 0, 0, 0, 0, 0])
                  for day in (date(2026, 11, 16) + timedelta(days=i) for i in range(21))]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "flat.xlsx"
            create_workbook(analyze(source, configuration()), output)
            workbook = load_workbook(output, read_only=True)
            try:
                texts = [cell for row in workbook["分析汇总"].iter_rows(values_only=True) for cell in row if isinstance(cell, str)]
                self.assertTrue(any("游戏消费金额均与上期持平" in text for text in texts))
                self.assertTrue(any("消费人数持平" in text for text in texts))
            finally:
                workbook.close()
            output = Path(directory) / "empty.xlsx"
            create_workbook(analyze([], configuration()), output)
            workbook = load_workbook(output, read_only=True)
            try:
                self.assertIn("暂无法生成周变化结论", workbook["分析汇总"]["B5"].value)
            finally:
                workbook.close()


class CollectionTests(unittest.TestCase):
    def test_interrupted_day_resume_and_hash_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"mysql": {"host": "test", "database": "sano"},
                      "analysis": configuration(end="2026-11-19")}
            paths = output_paths("20261212-120000-000001", root)
            reader = FakeReader(records(), fail_day=20261117)
            with self.assertRaisesRegex(ValueError, "interruption"):
                collect(config, paths, reader=reader)
            manifest = read_json(paths["manifest"])
            self.assertEqual(list(manifest["days"]), ["2026-11-16"])
            self.assertFalse((paths["parts"] / "20261117.jsonl").exists())
            second = FakeReader(records())
            manifest = collect(config, paths, resume=True, reader=second)
            self.assertEqual(second.calls, [20261117, 20261118])
            self.assertEqual(len(list(checkpoint_records(paths, manifest))), 18)
            data = aggregate(paths, manifest)
            # A completed pre-concentration batch must rebuild with all new metrics.
            save_json(paths["data"], legacy_data(data))
            manifest.update(stage="json_complete", data_sha256=digest(paths["data"]))
            save_json(paths["manifest"], manifest)
            rebuilt = rebuild_from_checkpoints(paths["manifest"])
            self.assertTrue(rebuilt.is_file())
            (paths["parts"] / "20261116.jsonl").write_text("[]\n")
            with self.assertRaisesRegex(ValueError, "哈希"):
                rebuild_from_checkpoints(paths["manifest"])

    def test_network_retry_restarts_day_without_duplicate_commit(self):
        import pymysql

        class FlakyReader(FakeReader):
            failed = False

            def query(self, sql, parameters=()):
                for row in super().query(sql, parameters):
                    yield row
                    if not self.failed:
                        self.failed = True
                        raise pymysql.err.OperationalError(2013, "simulated disconnect")

        with tempfile.TemporaryDirectory() as directory:
            paths = output_paths("20261212-120000-000001", Path(directory))
            config = {"mysql": {"host": "test", "database": "sano"}, "analysis": configuration(end="2026-11-17")}
            with patch("fetch_data.time.sleep"):
                manifest = collect(config, paths, reader=FlakyReader(records()))
            self.assertEqual(manifest["days"]["2026-11-16"]["rows"], 6)
            self.assertEqual(len(list(checkpoint_records(paths, manifest))), 6)

    def test_normal_cli_entry_point(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_json(root / "mysql-config.json", {"host": "test", "database": "sano", "username": "select", "password": "test"})
            save_json(root / "analysis-config.json", configuration())
            argv = ["export_report.py", "--mysql-config", str(root / "mysql-config.json"),
                    "--analysis-config", str(root / "analysis-config.json"), "--output-dir", str(root)]
            with patch.object(sys, "argv", argv), patch("fetch_data.MySQLReader", return_value=FakeReader(records())):
                main()
            manifest_path = next(root.glob("consumer-analysis-manifest-*.json"))
            manifest = read_json(manifest_path)
            self.assertEqual(manifest["stage"], "report_complete")
            report = next(root.glob("消费者分析-*.xlsx"))
            self.assertEqual(digest(report), manifest["report_sha256"])

    def test_resume_after_report_published_before_final_manifest_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_json(root / "mysql-config.json", {"host": "test", "database": "sano", "username": "select", "password": "test"})
            save_json(root / "analysis-config.json", configuration(end="2026-11-17"))
            argv = ["export_report.py", "--mysql-config", str(root / "mysql-config.json"),
                    "--analysis-config", str(root / "analysis-config.json"), "--output-dir", str(root)]

            def interrupt_final_commit(path, value):
                if value.get("stage") == "report_complete":
                    raise RuntimeError("interrupted final commit")
                return save_json(path, value)

            with patch.object(sys, "argv", argv), patch("fetch_data.MySQLReader", return_value=FakeReader(records())), \
                    patch("export_report.save_json", side_effect=interrupt_final_commit):
                with self.assertRaisesRegex(RuntimeError, "final commit"):
                    main()
            report = next(root.glob("消费者分析-*.xlsx"))
            before = digest(report)
            with patch.object(sys, "argv", argv + ["--resume"]), patch("fetch_data.MySQLReader") as connection:
                main()
                connection.assert_not_called()
            self.assertEqual(before, digest(report))
            self.assertEqual(read_json(next(root.glob("consumer-analysis-manifest-*.json")))["stage"], "report_complete")

    def test_lock_prevents_concurrent_batch_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "batch.lock"
            with batch_lock(path):
                with self.assertRaises(ValueError):
                    with batch_lock(path):
                        pass
            with batch_lock(path):
                pass


if __name__ == "__main__":
    unittest.main()
