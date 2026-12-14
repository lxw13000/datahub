"""Deterministic local tests: fake SELECT reader only, never a live database."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from analysis import Observation, add_months, build_analysis, load_analysis, period_tables
from export_report import create_workbook, export_atomic, main, recover_report
from fetch_data import (ACTIVE_SQL, AUDIT_SQL, COUNTRY_SQL, REGISTER_SQL, MySQLReader, batch_lock,
                        collect, collect_day, date_range, digest, normalized_row, output_paths,
                        read_json, save_json, validate_analysis)


def config(**overrides):
    return {"mysql": {"host": "fake.invalid", "database": "fake", "username": "test", "password": "test"},
            "analysis": validate_analysis({"cohort_start": "2026-01-05", "cohort_end": "2026-01-08",
                "observation_start": "2026-01-05", "observation_end": "2026-01-26",
                "retention_days": [1, 3, 7, 30, 90], "weekly_offsets": [1, 2], "monthly_offsets": [1],
                "include_country_names": True, **overrides}, check_today=False)}


class FakeReader:
    def __init__(self, registrations=None, activity=None, missing=2):
        self.registrations = registrations if registrations is not None else {
            date(2026, 1, 5): [(1, "US"), (2, "US"), (3, "TR")], date(2026, 1, 7): [(4, "TR")]}
        self.activity, self.missing, self.calls = activity, missing, []

    def query(self, sql, parameters=()):
        self.calls.append((sql, parameters))
        if sql == AUDIT_SQL:
            yield {"missing_create_time": self.missing}
        elif sql == COUNTRY_SQL:
            yield {"country_code_small": "US", "country_name_remark": "美国"}
            yield {"country_code_small": "TR", "country_name_remark": "土耳其"}
        elif sql == REGISTER_SQL:
            for uid, country in self.registrations.get(parameters[0], []):
                yield {"id": uid, "create_time": datetime.combine(parameters[0], datetime.min.time()), "country_code": country}
        elif sql == ACTIVE_SQL:
            day = datetime.strptime(str(parameters[0]), "%Y%m%d").date()
            # A historical user ensures global day coverage even when the selected cohort is inactive.
            rows = self.activity.get(day, []) if self.activity is not None else [(1, 100, 0, 0, 0), (90, 0, 0, 0, 100)]
            for uid, normal, lucky, game, shop in rows:
                yield dict(zip(("user_id", "consume_luxurious", "consume_lucky", "consume_game", "consume_shop"), (uid, normal, lucky, game, shop)))
        else:
            raise AssertionError("Unexpected SQL")

    def close(self):
        pass


def fixture(root, cfg=None, reader=None):
    paths = output_paths("20261212-120000-000001", root)
    with contextlib.redirect_stdout(io.StringIO()):
        manifest = collect(cfg or config(), paths, reader=reader or FakeReader())
    return paths, manifest, build_analysis(paths, manifest)


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_registration_includes_never_active_and_weighted_denominator(self):
        _, _, data = fixture(self.root)
        row = next(row for row in data["registration_overall"] if row["horizon"] == "D1")
        self.assertEqual((row["registered"], row["eligible"], row["retained"], row["rate"]), (4, 4, 1, .25))
        self.assertEqual(data["registered_count"], len(data["users"]))
        never = next(row for row in data["users"] if row["uid"] == 2)
        self.assertEqual((never["active_days"], never["D1"], never["first_active"]), (0, 0, None))
        self.assertEqual(data["reference"]["missing_create_time"], 2)

    def test_day_n_is_exact_and_week_window_excludes_day_zero(self):
        activity = {day: [(90, 0, 0, 0, 0)] for day in date_range(date(2026, 1, 5), date(2026, 1, 26))}
        activity[date(2026, 1, 5)].insert(0, (1, 0, 0, 0, 0))
        activity[date(2026, 1, 7)].insert(0, (2, 0, 0, 0, 0))
        _, _, data = fixture(self.root, reader=FakeReader(activity=activity))
        d1 = next(r for r in data["registration_day"] if r["cohort"] == "2026-01-05" and r["horizon"] == "D1")
        week = next(r for r in data["registration_week_window"] if r["cohort"] == "2026-01-05" and r["horizon"] == "W1")
        self.assertEqual((d1["retained"], week["retained"]), (0, 1))
        self.assertEqual(week["target"], "2026-01-06 至 2026-01-12")

    def test_maturity_excludes_not_due_from_denominator(self):
        _, _, data = fixture(self.root, config(observation_end="2026-01-09", retention_days=[1, 3]))
        row = next(r for r in data["registration_overall"] if r["horizon"] == "D3")
        self.assertEqual((row["eligible"], row["not_due"], row["registered"], row["rate"]), (3, 1, 4, 1 / 3))
        for row in data["registration_overall"]:
            self.assertEqual(row["registered"], sum(row[key] for key in ("eligible", "not_due", "missing", "uncovered")))

    def test_missing_day_is_unavailable_not_zero_retention(self):
        activity = {day: [(90, 0, 0, 0, 0)] for day in date_range(date(2026, 1, 5), date(2026, 1, 26))}
        activity[date(2026, 1, 6)] = []
        _, _, data = fixture(self.root, reader=FakeReader(activity=activity))
        row = next(r for r in data["registration_day"] if r["cohort"] == "2026-01-05" and r["horizon"] == "D1")
        self.assertEqual((row["missing"], row["retained"], row["rate"]), (3, None, None))
        row = next(r for r in data["active_week"] if r["base"] == "2026-01-05" and r["offset"] == 1)
        self.assertIsNone(row["baseline"])
        self.assertIn("数据缺失", row["status"])

    def test_old_cohort_d90_needs_target_day_not_full_90_day_history(self):
        cfg = config(cohort_start="2026-01-01", cohort_end="2026-01-02", observation_start="2026-04-01", observation_end="2026-04-02")
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 1): [(1, "US")]}))
        d90 = next(r for r in data["registration_overall"] if r["horizon"] == "D90")
        d1 = next(r for r in data["registration_overall"] if r["horizon"] == "D1")
        self.assertEqual((d90["eligible"], d90["retained"], d90["rate"]), (1, 1, 1))
        self.assertEqual(d1["uncovered"], 1)

    def test_consumer_same_users_and_shop_excluded_from_total(self):
        activity = {}
        for day in date_range(date(2026, 1, 5), date(2026, 1, 26)):
            activity[day] = [(1, 100 if day < date(2026, 1, 12) else 0, 0, 0, 0), (90, 0, 0, 0, 100)]
        _, _, data = fixture(self.root, reader=FakeReader(activity=activity))
        rows = [r for r in data["consumer_week"] if r["base"] == "2026-01-05" and r["offset"] == 1]
        total = next(r for r in rows if r["category"] == "总消费")
        shop = next(r for r in rows if r["category"] == "道具")
        self.assertEqual((total["baseline"], total["later_active"], total["later_consumer"]), (1, 1, 0))
        self.assertEqual((shop["baseline"], shop["later_consumer"]), (1, 1))
        for row in data["consumer_week"] + data["consumer_month"]:
            if row["status"] == "可计算":
                self.assertLessEqual(row["later_consumer"], row["later_active"])
                self.assertLessEqual(row["later_active"], row["baseline"])

    def test_partial_calendar_periods_not_computable(self):
        start, end = date(2026, 1, 6), date(2026, 1, 26)
        obs = Observation(start, end, (1 << (end - start).days) - 1)
        active, _ = period_tables({1: [(1 << 20) - 1] * 6}, config()["analysis"], obs, "week")
        self.assertIn("未覆盖", active[0]["status"])
        self.assertIsNone(active[0]["rate"])
        self.assertTrue(any("未到期" in r["status"] for r in active))

    def test_calendar_month_and_leap_year(self):
        self.assertEqual(add_months(date(2024, 1, 31), 1), date(2024, 2, 1))
        cfg = config(cohort_start="2024-01-31", cohort_end="2024-02-01", observation_start="2024-02-01", observation_end="2024-03-01")
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2024, 1, 31): [(1, "US")]}))
        month = data["registration_month_window"][0]
        self.assertEqual((month["eligible"], month["retained"], month["rate"]), (1, 1, 1))
        self.assertEqual(month["target"], "2024-02-01 至 2024-02-29")

    def test_zero_registration_and_zero_denominator_rates(self):
        _, _, data = fixture(self.root, reader=FakeReader(registrations={}))
        self.assertEqual(data["registered_count"], 0)
        self.assertTrue(all(r["rate"] is None for r in data["registration_day"]))
        row = next(r for r in data["consumer_week"] if r["category"] == "游戏" and r["status"] == "可计算")
        self.assertEqual(row["baseline"], 0)
        self.assertIsNone(row["consumer_rate"])

    def test_fixed_readonly_sql_whitelist(self):
        reader = MySQLReader(config()["mysql"], self.root / "queries.sql")
        for sql in ("DELETE FROM sano_user", "SELECT 1", ACTIVE_SQL + "; DELETE FROM sano_user", "SET SESSION TRANSACTION READ ONLY"):
            with self.assertRaises(ValueError):
                list(reader.query(sql))
        self.assertIsNone(reader.connection)
        fake = FakeReader()
        fixture(self.root, reader=fake)
        self.assertEqual({sql for sql, _ in fake.calls}, {REGISTER_SQL, ACTIVE_SQL, COUNTRY_SQL, AUDIT_SQL})
        self.assertTrue(all(sql.startswith("SELECT ") for sql, _ in fake.calls))

    def test_null_and_invalid_consumption(self):
        row = {"user_id": 1, "consume_luxurious": None, "consume_lucky": Decimal(10), "consume_game": 0, "consume_shop": 0}
        self.assertEqual(normalized_row("activity", row, date(2026, 1, 1)), [1, 0, 10, 0, 0])
        for invalid in (-1, Decimal("0.1"), True, "1"):
            with self.assertRaises(ValueError):
                normalized_row("activity", {**row, "consume_game": invalid}, date(2026, 1, 1))

    def test_interrupted_day_is_not_committed(self):
        class Broken(FakeReader):
            def query(self, sql, parameters=()):
                yield {"user_id": 1, "consume_luxurious": 0}
                raise ConnectionError("broken stream")
        path = self.root / "day.jsonl"
        with self.assertRaises(ConnectionError):
            collect_day(Broken(), "activity", date(2026, 1, 1), path)
        self.assertFalse(path.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_duplicate_id_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "重复"):
            fixture(self.root, reader=FakeReader(registrations={date(2026, 1, 5): [(1, "US"), (1, "TR")]}))

    def test_anomaly_is_one_row_per_user_and_excludes_complete_history(self):
        cfg = config(cohort_start="2026-01-07", cohort_end="2026-01-08")
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 7): [(1, "US")]}))
        self.assertEqual((data["source_registered_count"], data["registered_count"], data["excluded_user_count"]), (1, 0, 1))
        self.assertEqual((data["source_observed_user_count"], data["observed_user_count"]), (2, 1))
        self.assertEqual(data["excluded_activity_rows"], 21)
        self.assertEqual(data["users"], [])
        self.assertEqual(len(data["anomalies"]), 1)
        row = data["anomalies"][0]
        self.assertEqual((row["uid"], row["country"], row["pre_active_days"], row["active_days"]), (1, "US", 2, 21))
        self.assertEqual((row["first_pre_active"], row["last_pre_active"]), ("2026-01-05", "2026-01-06"))
        self.assertEqual((row["first_active"], row["last_active"]), ("2026-01-05", "2026-01-25"))
        for row in data["coverage"]:
            if row["raw_active"] != "未采集":
                self.assertEqual((row["raw_active"], row["active"], row["excluded_active"], row["total"], row["shop"]), (2, 1, 1, 0, 1))
            if row["raw_registered"] != "未采集":
                self.assertEqual((row["raw_registered"], row["registered"], row["excluded_registered"]), (1, 0, 1))
        total = next(r for r in data["consumer_week"] if r["category"] == "总消费" and r["status"] == "可计算")
        self.assertEqual(total["baseline"], 0)
        report = self.root / "anomaly.xlsx"
        create_workbook(data, report)
        book = load_workbook(report)
        self.assertEqual(book["异常用户"]["B8"].value, "1")
        self.assertEqual(book["异常用户"]["G8"].value, 2)
        self.assertEqual(book["异常用户"]["J8"].value, 21)
        self.assertEqual(book["异常用户"]["B8"].border.bottom.style, "dashed")
        book.close()

    def test_excluded_only_day_keeps_source_coverage_and_valid_zero(self):
        cfg = config(cohort_start="2026-01-07", cohort_end="2026-01-08")
        activity = {day: [(1, 100, 0, 0, 0)] for day in date_range(date(2026, 1, 5), date(2026, 1, 26))}
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 7): [(1, "US")]}, activity=activity))
        self.assertEqual(data["observed_user_count"], 0)
        self.assertTrue(all(row["status"] == "有活跃记录" and row["active"] == 0 for row in data["coverage"]))
        self.assertTrue(any(row["status"] == "可计算" and row["baseline"] == 0 and row["rate"] is None for row in data["active_week"]))

    def test_normal_never_active_registrant_is_kept_when_another_is_excluded(self):
        cfg = config(cohort_start="2026-01-07", cohort_end="2026-01-08")
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 7): [(1, "US"), (2, "TR")]}))
        self.assertEqual((data["source_registered_count"], data["registered_count"]), (2, 1))
        self.assertEqual([row["uid"] for row in data["users"]], [2])
        d1 = next(row for row in data["registration_overall"] if row["horizon"] == "D1")
        self.assertEqual((d1["registered"], d1["eligible"], d1["retained"], d1["rate"]), (1, 1, 0, 0))
        self.assertEqual({row["cohort"] for row in data["country"]}, {"TR"})

    def test_same_registration_date_is_not_an_anomaly(self):
        activity = {day: [(90, 0, 0, 0, 0)] for day in date_range(date(2026, 1, 5), date(2026, 1, 26))}
        activity[date(2026, 1, 7)].insert(0, (1, 100, 0, 0, 0))
        cfg = config(cohort_start="2026-01-07", cohort_end="2026-01-08")
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 7): [(1, "US")]}, activity=activity))
        self.assertEqual((data["registered_count"], data["excluded_user_count"]), (1, 0))
        self.assertEqual(data["users"][0]["active_days"], 1)

    def test_fully_collected_anomalous_batch_resumes_without_any_select(self):
        cfg = config(cohort_start="2026-01-07", cohort_end="2026-01-08")
        paths, _, _ = fixture(self.root, cfg, FakeReader(registrations={date(2026, 1, 7): [(1, "US")]}))
        save_json(self.root / "mysql.json", cfg["mysql"])
        save_json(self.root / "analysis.json", cfg["analysis"])
        reader = FakeReader()
        with patch("sys.argv", ["export_report.py", "--mysql-config", str(self.root / "mysql.json"),
                               "--analysis-config", str(self.root / "analysis.json"), "--resume-manifest", str(paths["manifest"])]), \
             patch("fetch_data.MySQLReader", return_value=reader), contextlib.redirect_stdout(io.StringIO()):
            main()
        self.assertEqual(reader.calls, [])
        self.assertEqual(read_json(paths["manifest"])["stage"], "report_complete")
        self.assertEqual(read_json(paths["data"])["excluded_user_count"], 1)

    def test_resume_skips_completed_days_and_checks_hashes(self):
        class OnceBroken(FakeReader):
            def query(self, sql, parameters=()):
                if sql == ACTIVE_SQL and parameters == (20260106,):
                    raise ValueError("test stop")
                yield from super().query(sql, parameters)
        paths = output_paths("20261212-120000-000001", self.root)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "test stop"):
            collect(config(), paths, reader=OnceBroken())
        reader = FakeReader()
        with contextlib.redirect_stdout(io.StringIO()):
            manifest = collect(config(), paths, resume=True, reader=reader)
        self.assertNotIn((ACTIVE_SQL, (20260105,)), reader.calls)
        self.assertFalse(any(sql == REGISTER_SQL for sql, _ in reader.calls))
        self.assertEqual(build_analysis(paths, manifest)["registered_count"], 4)
        checkpoint = paths["parts"] / "activity" / "20260105.jsonl"
        checkpoint.write_text("[]\n")
        with self.assertRaises(ValueError):
            build_analysis(paths, manifest)

    def test_retry_network_day_then_continue(self):
        class Transient(FakeReader):
            failed = False
            def query(self, sql, parameters=()):
                if sql == ACTIVE_SQL and not self.failed:
                    self.failed = True
                    raise ConnectionError("once")
                yield from super().query(sql, parameters)
        with patch("fetch_data.time.sleep"):
            _, _, data = fixture(self.root, reader=Transient())
        self.assertEqual(data["registered_count"], 4)

    def test_workbook_layout_values_borders_and_literal_text(self):
        _, _, data = fixture(self.root)
        data["users"][0]["country"] = "=1+1"
        report = self.root / "result.xlsx"
        create_workbook(data, report)
        book = load_workbook(report)
        self.assertEqual(len(book.sheetnames), 15)
        self.assertEqual(book.sheetnames[1], "长期留存矩阵")
        self.assertEqual(book.sheetnames[-1], "异常用户")
        self.assertEqual(book.sheetnames[0], "分析汇总")
        self.assertLess(book.worksheets[0].max_row, 130)
        for sheet in book.worksheets:
            self.assertEqual(sheet["B2"].font.sz, 14)
            self.assertFalse(sheet.sheet_view.showGridLines)
            self.assertIsNotNone(sheet.freeze_panes)
        sheet = book["注册日留存"]
        self.assertEqual(sheet["B8"].border.bottom.style, "dashed")
        self.assertEqual(sheet["B8"].border.left.style, "thin")
        self.assertEqual(sheet["G8"].value, 1 / 3)
        self.assertEqual(book["注册用户明细"]["E8"].value, "=1+1")
        self.assertEqual(book["注册用户明细"]["E8"].data_type, "s")
        self.assertEqual(book.calculation.calcMode, "autoNoTable")
        book.close()

    def test_atomic_report_recovery_and_refuse_overwrite(self):
        paths, manifest, data = fixture(self.root)
        export_atomic(data, paths["report"], paths, manifest)
        self.assertEqual(read_json(paths["manifest"])["stage"], "report_complete")
        manifest["stage"] = "json_complete"
        manifest["pending_report_sha256"] = manifest.pop("report_sha256")
        self.assertTrue(recover_report(paths, manifest))
        with self.assertRaises(ValueError):
            export_atomic(data, paths["report"])
        paths["report"].write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            recover_report(paths, manifest)

    def test_offline_cli_does_not_load_mysql_config(self):
        paths, _, _ = fixture(self.root)
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("export_report.py")),
                                 "--from-manifest", str(paths["manifest"]), "--mysql-config", str(self.root / "nonexistent.json")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.root.glob("*重导出*.xlsx"))), 1)

    def test_normal_cli_collection_to_report_end_to_end(self):
        cfg = config()
        mysql_path, analysis_path = self.root / "mysql.json", self.root / "analysis.json"
        save_json(mysql_path, cfg["mysql"])
        save_json(analysis_path, cfg["analysis"])
        reader = FakeReader()
        with patch("sys.argv", ["export_report.py", "--mysql-config", str(mysql_path), "--analysis-config", str(analysis_path)]), \
             patch("fetch_data.MySQLReader", return_value=reader), \
             patch("export_report.output_paths", side_effect=lambda tag: output_paths(tag, self.root)), \
             contextlib.redirect_stdout(io.StringIO()):
            main()
        manifests = list(self.root.glob("user-retention-manifest-*.json"))
        self.assertEqual(len(manifests), 1)
        manifest = read_json(manifests[0])
        self.assertEqual(manifest["stage"], "report_complete")
        report = next(self.root.glob("用户留存分析-*.xlsx"))
        self.assertEqual(manifest["report_sha256"], digest(report))
        self.assertEqual(len(reader.calls), 26)

    def test_independent_set_intersection_for_period_retention(self):
        activity = {}
        for offset, day in enumerate(date_range(date(2026, 1, 5), date(2026, 1, 26))):
            activity[day] = [(uid, 100 if uid % 3 == offset % 3 else 0, 0, 0, 10 if uid % 2 else 0)
                             for uid in range(80, 95) if uid % 4 == offset % 4 or uid == 90]
        _, _, data = fixture(self.root, reader=FakeReader(registrations={}, activity=activity))
        def members(start, end, consume=False):
            return {row[0] for day, rows in activity.items() if start <= day < end for row in rows if not consume or sum(row[1:4]) > 0}
        for row in data["consumer_week"]:
            if row["status"] != "可计算" or row["category"] != "总消费":
                continue
            start, end = date.fromisoformat(row["base"]), date.fromisoformat(row["base_end"]) + timedelta(days=1)
            target, target_end = date.fromisoformat(row["target"]), date.fromisoformat(row["target_end"]) + timedelta(days=1)
            base = members(start, end, True)
            self.assertEqual((row["baseline"], row["later_active"], row["later_consumer"]),
                             (len(base), len(base & members(target, target_end)), len(base & members(target, target_end, True))))

    def test_invalid_config_ranges_and_horizons(self):
        for overrides in ({"retention_days": [7, 1]}, {"weekly_offsets": [0]}, {"monthly_offsets": [True]},
                          {"observation_end": "2026-01-07"}, {"day_timezone": "+99:00"}, {"unknown": 1}):
            with self.assertRaises(ValueError):
                config(**overrides)
        with self.assertRaises(ValueError):
            validate_analysis({**config()["analysis"], "observation_end": "2999-01-01"})

    def test_current_state_boundaries_are_mutually_exclusive(self):
        start, end = date(2026, 1, 1), date(2026, 4, 11)
        activity = {day: [(90, 0, 0, 0, 0)] for day in date_range(start, end)}
        for uid, distance in enumerate((1, 7, 8, 30, 31, 90, 91), 1):
            activity[end - timedelta(days=distance)].insert(0, (uid, 0, 0, 0, 0))
        for rows in activity.values():
            rows.sort()
        cfg = config(cohort_start=str(start), cohort_end="2026-01-02", observation_start=str(start), observation_end=str(end))
        _, _, data = fixture(self.root, cfg, FakeReader(registrations={start: [(uid, "US") for uid in range(1, 9)]}, activity=activity))
        self.assertEqual([row["count"] for row in data["current_states"]], [2, 2, 2, 1, 1, 0])
        self.assertEqual(sum(row["count"] for row in data["current_states"]), 8)
        self.assertEqual(sum(row["share"] for row in data["current_states"]), 1)
        self.assertEqual(data["users"][-1]["activity_state"], "观察范围内无活跃记录")

    def test_gap_after_last_activity_does_not_look_like_known_inactivity(self):
        cfg = config()
        activity = {day: [(90, 0, 0, 0, 0)] for day in date_range(date(2026, 1, 5), date(2026, 1, 26))}
        activity[date(2026, 1, 8)].insert(0, (1, 0, 0, 0, 0))
        activity[date(2026, 1, 25)].insert(0, (2, 0, 0, 0, 0))
        activity[date(2026, 1, 24)] = []
        _, _, data = fixture(self.root, cfg, FakeReader(activity=activity))
        states = {row["uid"]: row["activity_state"] for row in data["users"]}
        self.assertEqual(states[1], "数据缺口，当前状态待核实")
        self.assertEqual(states[2], "最近7天有活跃")

    def test_no_platform_records_are_unknown_instead_of_never_active(self):
        _, _, data = fixture(self.root, reader=FakeReader(activity={}))
        self.assertEqual(data["current_states"][-1]["count"], 4)
        self.assertEqual(data["current_states"][-2]["count"], 0)

    def test_raw_recompute_reads_each_checkpoint_once_and_never_connects(self):
        paths, manifest, _ = fixture(self.root)
        opened = Counter()
        original = Path.open
        def tracked(path, *args, **kwargs):
            if path.suffix == ".jsonl":
                opened[path] += 1
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", tracked), patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")):
            data = load_analysis(paths, manifest, recompute=True)
        self.assertEqual(len(opened), 24)
        self.assertEqual(set(opened.values()), {1})
        self.assertEqual(data["registered_count"], 4)

    def test_cached_schema_two_snapshot_is_read_once_without_raw_or_database(self):
        paths, manifest, data = fixture(self.root)
        data.pop("current_states")
        data["schema_version"] = 2
        for user in data["users"]:
            user.pop("activity_state")
        save_json(paths["data"], data)
        manifest.update(stage="report_complete", data_sha256=digest(paths["data"]))
        original = Path.read_bytes
        reads = Counter()
        def tracked(path):
            reads[path] += 1
            return original(path)
        with patch.object(Path, "read_bytes", tracked), \
             patch("analysis.checkpoint_records", side_effect=AssertionError("Raw data should not be read")), \
             patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")):
            result = load_analysis(paths, manifest)
        self.assertEqual(reads, {paths["data"]: 1})
        self.assertEqual(result["schema_version"], 3)
        self.assertEqual(sum(row["count"] for row in result["current_states"]), 4)
        # The explicit audit path still detects changed raw checkpoints.
        checkpoint = paths["parts"] / "activity" / "20260105.jsonl"
        checkpoint.write_text(checkpoint.read_text().replace("100", "200", 1))
        with self.assertRaisesRegex(ValueError, "哈希"):
            load_analysis(paths, manifest, recompute=True)

    def test_cache_corruption_is_rejected_without_silent_database_fallback(self):
        paths, manifest, data = fixture(self.root)
        save_json(paths["data"], data)
        manifest["data_sha256"] = digest(paths["data"])
        paths["data"].write_text("{}")
        with patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")), self.assertRaisesRegex(ValueError, "哈希"):
            load_analysis(paths, manifest)

    def test_offline_cached_cli_skips_mysql_config_and_all_raw_files(self):
        paths, manifest, data = fixture(self.root)
        save_json(paths["data"], data)
        manifest.update(stage="report_complete", data_sha256=digest(paths["data"]))
        save_json(paths["manifest"], manifest)
        destination = self.root / "reports"
        with patch("sys.argv", ["export_report.py", "--from-manifest", str(paths["manifest"]),
                               "--mysql-config", str(self.root / "absent-mysql.json"), "--output-dir", str(destination)]), \
             patch("analysis.checkpoint_records", side_effect=AssertionError("No raw reads")), \
             patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")), \
             contextlib.redirect_stdout(io.StringIO()):
            main()
        self.assertEqual(len(list(destination.glob("*重导出*.xlsx"))), 1)
        book = load_workbook(next(destination.glob("*重导出*.xlsx")))
        self.assertEqual(book.sheetnames, ["核心概览", "注册用户留存", "活跃用户留存", "消费用户留存", "长期注册留存", "异常用户", "口径与范围"])
        book.close()
        self.assertEqual(read_json(paths["manifest"])["data_sha256"], manifest["data_sha256"])

    def test_recent_profile_scope_and_maturity_are_selected_without_io(self):
        from focused_report import focus_view
        cfg = config(cohort_start="2026-02-08", cohort_end="2026-12-12", observation_start="2026-02-08", observation_end="2026-12-12")
        registrations = {date(2026,9,1): [(1,"US")], date(2026,10,1): [(2,"TR")], date(2026,11,25): [(3,"US")]}
        activity = {day: [(90,0,0,0,0)] for day in date_range(date(2026,2,8),date(2026,12,12))}
        for day in date_range(date(2026,9,1),date(2026,12,12)):
            activity[day].insert(0,(1,100,0,0,0))
        _, _, data = fixture(self.root, cfg, FakeReader(registrations=registrations, activity=activity))
        before = json.dumps(data, sort_keys=True)
        with patch("fetch_data.MySQLReader", side_effect=AssertionError("No database")), \
             patch("analysis.checkpoint_records", side_effect=AssertionError("No raw reads")):
            view = focus_view(data)
        self.assertEqual((view["reg_start"],view["reg_end"],view["week_start"],view["week_end"]),
                         ("2026-09-01","2026-12-01","2026-10-12","2026-12-06"))
        self.assertEqual((view["registered"],len(view["active"]),len(view["consumer"])),(3,8,8))
        self.assertEqual(sum(row["status"]=="可计算" for row in view["active"]),7)
        self.assertEqual(view["consumer"][-1]["rate"],"未到期")
        self.assertEqual(view["recent"]["D30"][-1]["rate"],"未到期")
        self.assertEqual(view["long_term"][0][1]["rate"],"未配置该留存窗口")
        self.assertEqual(json.dumps(data, sort_keys=True),before)
        for row in view["consumer"]:
            if row["status"]=="可计算":
                self.assertEqual(row["later_consumer"]+row["active_no_consume"]+row["not_active"],row["baseline"])

    def test_partial_registration_month_is_not_presented_as_complete_month(self):
        from focused_report import focus_view
        cfg = config(cohort_start="2026-09-15",cohort_end="2026-12-01",observation_start="2026-09-15",observation_end="2026-12-12")
        _,_,data = fixture(self.root,cfg,FakeReader(registrations={date(2026,9,15):[(1,"US")]}))
        row = focus_view(data)["recent"]["D7"][0]
        self.assertEqual(row["registered"],1)
        self.assertEqual(row["status"],"注册范围未覆盖完整月")
        self.assertEqual(row["rate"],"注册范围未覆盖完整月")

    def test_complete_collection_does_not_even_construct_database_reader(self):
        paths, _, _ = fixture(self.root)
        with patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")):
            result = collect(config(), paths, resume=True)
        self.assertEqual(len(result["activity"]), 21)

    def test_matrix_withholds_partial_cohort_rates_and_preserves_borders(self):
        _, _, data = fixture(self.root, config(observation_end="2026-01-09", retention_days=[1, 3]))
        report = self.root / "matrix.xlsx"
        create_workbook(data, report)
        book = load_workbook(report)
        sheet = book["长期留存矩阵"]
        self.assertEqual(sheet["C8"].value, 4)
        self.assertEqual(sheet["D8"].value, .25)
        self.assertEqual(sheet["E8"].value, "部分可计算")
        self.assertEqual(sheet["E8"].number_format, "@")
        self.assertEqual(sheet["D8"].border.bottom.style, "dashed")
        self.assertEqual(len(sheet.conditional_formatting), 1)
        book.close()

    def test_summary_splits_consumer_destinations_and_export_reads_no_sources(self):
        activity = {}
        for day in date_range(date(2026, 1, 5), date(2026, 1, 26)):
            activity[day] = [(1, 100 if day < date(2026, 1, 12) else 0, 0, 0, 0), (90, 0, 0, 0, 100)]
        _, _, data = fixture(self.root, reader=FakeReader(activity=activity))
        with patch("analysis.checkpoint_records", side_effect=AssertionError("No re-read")), \
             patch("fetch_data.MySQLReader", side_effect=AssertionError("Database forbidden")):
            report = self.root / "overview.xlsx"
            create_workbook(data, report)
        book = load_workbook(report)
        sheet = book["分析汇总"]
        matches = [row for row in sheet.iter_rows(values_only=True) if len(row) > 2 and row[1] == "仍活跃，但没有消费"]
        self.assertEqual(len(matches), 1)
        self.assertEqual((matches[0][2], matches[0][3]), (1, 1))
        self.assertLess(sheet.max_row, 65)
        book.close()


if __name__ == "__main__":
    unittest.main()
