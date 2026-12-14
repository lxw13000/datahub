"""Export registration, activity and consumer retention reports."""
from __future__ import annotations
import argparse
import os
import re
import tempfile
from xml.etree import ElementTree
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties
from openpyxl.writer.theme import theme_xml
from analysis import load_analysis
from fetch_data import (ROOT, batch_lock, collect, digest, find_resume_paths, load_config,
                        output_paths, paths_from_manifest, read_json, save_json)

FORMATS = {"money": '#,##0.0000;[Red](#,##0.0000)', "percent": "0.00%",
           "count": "#,##0", "text": "@", "date": "yyyy-mm-dd",
           "money2": '#,##0.00;[Red]-#,##0.00', "money_delta2": '+#,##0.00;[Red]-#,##0.00;0.00',
           "count_delta": '+#,##0;[Red]-#,##0;0', "percent_delta": '+0.00%;[Red]-0.00%;0.00%',
           "pp_delta": '+0.00"个百分点";[Red]-0.00"个百分点";0.00"个百分点"',
           "pp_numeric": '+0.00"个百分点";-0.00"个百分点";0.00"个百分点"',
           "count_numeric_delta": '+#,##0;-#,##0;0'}
FONT = Font(name="Arial", size=10, color="263746")
HEADER_FONT = Font(name="Arial", size=10, bold=True, color="FFFFFF")
TITLE_FONT = Font(name="Arial", size=14, bold=True, color="17324D")
HEADER_FILL = PatternFill("solid", fgColor="17324D")
SECTION_FILL = PatternFill("solid", fgColor="E8EFF5")
LINE = Side(style="thin", color="AAB9C5")
ROW_LINE = Side(style="dashed", color="CCD6DF")
BODY_BORDER = Border(left=LINE, right=LINE, top=ROW_LINE, bottom=ROW_LINE)
HEADER_BORDER = Border(left=LINE, right=LINE, top=LINE, bottom=LINE)
STRIPE_FILL = PatternFill("solid", fgColor="F3F7FA")
EMPHASIS_FONT = Font(name="Arial", size=10, bold=True, color="17324D")


def ratio(numerator: int | Decimal, denominator: int | Decimal) -> float | str:
    return float(Decimal(numerator) / Decimal(denominator)) if denominator else "无分母"


class SheetWriter:
    def __init__(self, workbook, name: str, description: str, columns: list[tuple], *, summary=False, freeze_at="D8"):
        self.sheet = workbook.create_sheet(name)
        self.summary = summary
        self.content_columns = len(columns)
        self.sheet.sheet_view.showGridLines = False
        self.sheet.column_dimensions["A"].width = 2
        for index, (_, _, width, _) in enumerate(columns, 2):
            self.sheet.column_dimensions[get_column_letter(index)].width = width
        if summary:
            self.content_columns = 7
            self.sheet.freeze_panes = "C8"
            for letter, width in zip("BCDEFGH", (42, 27, 22, 22, 20, 22, 34)):
                self.sheet.column_dimensions[letter].width = width
        else:
            self.sheet.freeze_panes = freeze_at
            self.sheet.print_title_rows = "1:7"
        self.sheet.sheet_properties.pageSetUpPr.fitToPage = True
        self.sheet.page_setup.orientation = "landscape"
        self.sheet.page_setup.fitToWidth = 1
        self.sheet.page_setup.fitToHeight = 0
        self.sheet.page_margins.left = self.sheet.page_margins.right = 0.25
        self.sheet.page_margins.top = self.sheet.page_margins.bottom = 0.25
        self.row = 0
        self.append([])
        self.append([None, name] + [None] * (self.content_columns - 1), title=True)
        self.append([None, name])
        self.append([])
        self.append([None, description])
        self.append([])

    def append(self, values: list, kinds: list[str] | None = None, *, header=False, title=False,
               section=False, table_row=False, stripe=False, note=False, emphasis=False):
        self.row += 1
        cells = []
        for index, value in enumerate(values):
            cell = WriteOnlyCell(self.sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"
            kind = kinds[index] if kinds else "text"
            if self.summary and kind == "money":
                kind = "money2"
            cell.font = TITLE_FONT if title else HEADER_FONT if header else EMPHASIS_FONT if emphasis else FONT
            cell.number_format = FORMATS[kind]
            cell.alignment = Alignment(horizontal="center" if header else "left" if kind == "text" else "right",
                                       vertical="center", wrap_text=header or note,
                                       indent=1 if kind == "text" and not (header or title) else 0)
            if index > 0:
                if header:
                    cell.fill = HEADER_FILL
                    cell.border = HEADER_BORDER
                elif table_row:
                    cell.border = BODY_BORDER
                    if stripe:
                        cell.fill = STRIPE_FILL
                elif section:
                    cell.fill = SECTION_FILL
                    cell.font = EMPHASIS_FONT
                    cell.border = HEADER_BORDER
                elif note:
                    cell.border = Border(top=ROW_LINE, bottom=ROW_LINE,
                                         left=LINE if index == 1 else None,
                                         right=LINE if index == len(values) - 1 else None)
                elif title:
                    cell.border = Border(bottom=LINE)
            cells.append(cell)
        self.sheet.row_dimensions[self.row].height = 20 if title or section else 30 if header or note else 14
        self.sheet.append(cells)

    def table(self, columns: list[tuple], rows: Iterable[dict], *, filtering=True):
        header_row = self.row + 1
        self.append([None] + [column[1] for column in columns], header=True)
        for index, row in enumerate(rows):
            if self.row >= 1_048_576:
                raise ValueError("明细超过 Excel 单表行数限制，请缩短统计范围")
            formats = row.get("_formats", {})
            kinds = ["text"] + [formats.get(column[0], column[3]) for column in columns]
            values = []
            for column in columns:
                key, value = column[0], row.get(column[0])
                if key == "uid" and value is not None:
                    value = str(value)
                    kinds[len(values) + 1] = "text"
                elif key in {"base", "base_end", "previous_base", "target", "target_end", "cohort", "registered", "day", "first_active", "last_active", "first_pre_active", "last_pre_active", "from", "until"} and isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    value = date.fromisoformat(value)
                    kinds[len(values) + 1] = "date"
                values.append(value)
            self.append([None] + values, kinds,
                        table_row=True, stripe=index % 2 == 1, note=bool(row.get("_wrap")))
        if filtering:
            self.sheet.auto_filter.ref = f"B{header_row}:{get_column_letter(len(columns) + 1)}{self.row}"
        return self.row

    def section(self, title: str):
        self.append([])
        self.note(title, section=True)

    def note(self, text: str, *, section=False, emphasis=False):
        row = self.row + 1
        self.sheet.merged_cells.add(f"B{row}:{get_column_letter(self.content_columns + 1)}{row}")
        self.append([None, text] + [None] * (self.content_columns - 1),
                    section=section, note=True, emphasis=emphasis)


REG_COLUMNS = [("cohort", "注册日期 / 分组起日", 23, "text"), ("horizon", "留存窗口", 13, "text"),
               ("registered", "注册用户数", 16, "count"), ("eligible", "可计算人数（分母）", 22, "count"),
               ("retained", "留存人数（分子）", 21, "count"), ("rate", "留存率", 15, "percent"),
               ("not_due", "未到期人数", 17, "count"), ("uncovered", "未覆盖人数", 17, "count"),
               ("missing", "数据缺失待核实人数", 24, "count"), ("status", "计算状态", 35, "text"),
               ("target", "目标日期（含首尾）", 44, "text")]
PERIOD_COLUMNS = [("base", "基期起日", 16, "text"), ("base_end", "基期止日", 16, "text"),
                  ("offset", "后第 N 周 / 月", 17, "count"), ("target", "目标期起日", 16, "text"),
                  ("target_end", "目标期止日", 16, "text"), ("baseline", "基期人数（分母）", 22, "count")]
SUMMARY_COLUMNS = [("metric", "指标 / 窗口", 42, "text"), ("current", "本组数值", 23, "count"),
                   ("previous", "前组数值", 23, "count"), ("delta", "差值", 23, "count_numeric_delta"),
                   ("current_base", "本组分母", 21, "count"), ("previous_base", "前组分母", 21, "count"),
                   ("context", "说明", 23, "text")]


def period_label(start, end):
    return f"{start} 至 {end[5:] if start[:4] == end[:4] else end}"


def latest_pair(rows, denominator="baseline"):
    valid = [row for row in rows if row["status"] == "可计算" and row[denominator]]
    valid.sort(key=lambda row: row.get("base", row.get("cohort")))
    return (valid[-1] if valid else None, valid[-2] if len(valid) > 1 else None)


def consumer_destination(row):
    if row is None:
        return [None] * 3
    return [row["later_consumer"], row["later_active"] - row["later_consumer"], row["baseline"] - row["later_active"]]


def write_summary(workbook, data):
    cfg = data["analysis"]
    cutoff = date.fromisoformat(cfg["observation_end"]) - timedelta(days=1)
    sheet = SheetWriter(workbook, "分析汇总", "先看用户当前状态，再看新用户留存变化、原有活跃用户回访和消费者去向。", [], summary=True)
    sheet.note(f"注册范围：{cfg['cohort_start']} 至 {date.fromisoformat(cfg['cohort_end']) - timedelta(days=1)}；观察范围：{cfg['observation_start']} 至 {cutoff}；纳入注册用户 {data['registered_count']:,} 人。")
    sheet.section("01 所选注册用户现在还有多少活跃？")
    sheet.note("以下分组互不重叠，人数合计等于纳入注册用户数；分类按观察到的最后活跃日判断，不将暂未活跃认定为永久流失。")
    columns = [("state", "当前活跃分组", 42, "text"), ("count", "人数", 27, "count"), ("share", "占纳入注册用户", 22, "percent"),
               ("from", "最后活跃区间起日", 22, "text"), ("until", "最后活跃区间止日", 20, "text")]
    sheet.table(columns, data["current_states"], filtering=False)
    sheet.note("“观察范围内无活跃记录”只描述本次观察范围。观察起日较晚或数据有缺口时，不能据此认定历史从未活跃。")

    sheet.section("02 最近注册的新用户，留下来的情况有什么变化？")
    sheet.note("同一个Dn比较最近两组完整、全部可计算的注册周；当前组减前组。分组日期可能不连续，未到期不参与比较。")
    columns = [("metric", "窗口 / 分组", 42, "text"), ("period", "注册日期（含首尾）", 27, "text"),
               ("eligible", "注册人数（分母）", 22, "count"), ("retained", "留存人数", 22, "count"),
               ("rate", "留存率", 20, "percent"), ("delta", "较前组（百分点）", 22, "pp_numeric"), ("context", "留存定义", 34, "text")]
    horizons = [n for n in (1, 7, 30) if n in cfg["retention_days"]] or cfg["retention_days"][:2]
    rows = []
    for n in horizons:
        valid = [row for row in data["registration_week"] if row["horizon"] == f"D{n}"
                 and date.fromisoformat(row["cohort"]) >= date.fromisoformat(cfg["cohort_start"])
                 and date.fromisoformat(row["cohort"]) + timedelta(days=7) <= date.fromisoformat(cfg["cohort_end"])]
        current, previous = latest_pair(valid, "eligible")
        for item, label in ((current, "本组"), (previous, "前组")):
            if item is None:
                rows.append({"metric": f"D{n} {label}", "context": "暂无完整可计算注册周"})
                continue
            last = date.fromisoformat(item["cohort"]) + timedelta(days=6)
            rows.append({**item, "metric": f"D{n} {label}", "period": period_label(item["cohort"], str(last)),
                         "delta": (current["rate"] - previous["rate"]) * 100 if label == "本组" and previous else None,
                         "context": f"每位用户注册后第{n}日当天活跃"})
    sheet.table(columns, rows, filtering=False)

    sheet.section("03 原有活跃用户，下一周回来了多少？")
    current, previous = latest_pair([row for row in data["active_week"] if row["offset"] == 1])
    columns = [("metric", "比较分组", 42, "text"), ("period", "基期（含首尾）", 27, "text"),
               ("baseline", "基期活跃人数", 22, "count"), ("retained", "下一周仍活跃", 22, "count"),
               ("rate", "回访率", 20, "percent"), ("delta", "较前组（百分点）", 22, "pp_numeric"), ("target_period", "回访目标期（含首尾）", 34, "text")]
    rows = []
    for item, label in ((current, "本组"), (previous, "前组")):
        if item:
            rows.append({**item, "metric": label, "period": period_label(item["base"], item["base_end"]),
                         "target_period": period_label(item["target"], item["target_end"]),
                         "delta": (current["rate"] - previous["rate"]) * 100 if label == "本组" and previous else None})
        else:
            rows.append({"metric": label, "target_period": "暂无完整可计算周 / 未配置周偏移1"})
    sheet.table(columns, rows, filtering=False)

    sheet.section("04 原来的消费者，是继续消费、停止消费，还是未活跃？")
    current, previous = latest_pair([row for row in data["consumer_week"] if row["offset"] == 1 and row["category"] == "总消费"])
    for item, label in ((current, "本组"), (previous, "前组")):
        sheet.note(f"{label}：基期 {period_label(item['base'], item['base_end'])} 消费的 {item['baseline']:,} 人，观察目标期 {period_label(item['target'], item['target_end'])}。" if item else f"{label}：暂无完整可计算消费周 / 未配置周偏移1。")
    sheet.note("总消费=普通礼物+幸运礼物+游戏，道具独立。每组只追踪自身基期的同一批消费者，不代表目标周全平台新增或全部消费者。")
    columns = [("state", "基期消费者的后续状态", 42, "text"), ("count", "本组人数", 27, "count"),
               ("share", "本组占比", 22, "percent"), ("previous_count", "前组人数", 22, "count"),
               ("previous_share", "前组占比", 20, "percent"), ("delta", "占比差（百分点）", 22, "pp_numeric"), ("context", "目标期判断", 34, "text")]
    now, before = consumer_destination(current), consumer_destination(previous)
    rows = []
    for index, (label, context) in enumerate((("继续消费", "仍有三类消费"), ("仍活跃，但没有消费", "有活跃记录，三类消费为0"), ("没有活跃记录", "目标周未见活跃记录"))):
        share = now[index] / current["baseline"] if current else None
        previous_share = before[index] / previous["baseline"] if previous else None
        rows.append({"state": label, "count": now[index], "share": share, "previous_count": before[index],
                     "previous_share": previous_share, "delta": (share - previous_share) * 100 if current and previous else None, "context": context})
    sheet.table(columns, rows, filtering=False)

    sheet.section("05 长期表现与明细到哪里看？")
    sheet.note("下一张“长期留存矩阵”按注册月份横向对齐相同Dn；只有整组全部可计算才显示留存率，部分可计算或未到期直接显示状态。")
    sheet.note("Dn看注册后第n日当天，不能把D90留存率理解为当前仍在使用的用户比例。分类消费与自然月去向见消费用户周/月留存。")
    sheet.note(f"异常用户排除 {data['excluded_user_count']:,} 人、活跃记录 {data['excluded_activity_rows']:,} 条，详见“异常用户”；数据覆盖与原始/纳入人数见“数据覆盖”。")


def write_retention_matrix(workbook, data):
    from openpyxl.formatting.rule import ColorScaleRule
    horizons = data["analysis"]["retention_days"]
    columns = [("cohort", "注册月份（起日）", 23, "text"), ("registered", "该月纳入注册用户", 23, "count")]
    columns += [(f"D{n}", f"D{n}留存率 / 状态", 22, "percent") for n in horizons]
    grouped = {}
    for row in data["registration_month"]:
        item = grouped.setdefault(row["cohort"], {"cohort": row["cohort"], "registered": row["registered"], "_formats": {}})
        item[row["horizon"]] = row["rate"] if row["status"] == "可计算" else row["status"]
        if row["status"] != "可计算":
            item["_formats"][row["horizon"]] = "text"
    sheet = SheetWriter(workbook, "长期留存矩阵", "按相同Dn纵向比较注册月份；仅整组全部可计算时显示率。部分可计算的分子、分母见“注册月留存”；边界月仅含所选注册日期。", columns)
    sheet.table(columns, list(grouped.values()))
    if grouped:
        right = get_column_letter(len(columns) + 1)
        sheet.sheet.conditional_formatting.add(f"D8:{right}{sheet.row}", ColorScaleRule(start_type="num", start_value=0,
            start_color="FFFFFF", end_type="num", end_value=1, end_color="BDD7EE"))


def new_workbook():
    workbook = Workbook(write_only=True)
    workbook._fonts[0] = Font(name="Arial", size=10)
    workbook._alignments[0] = Alignment(vertical="center")
    theme = ElementTree.fromstring(theme_xml)
    for node in theme.findall(".//{http://schemas.openxmlformats.org/drawingml/2006/main}latin"):
        node.set("typeface", "Arial")
    workbook.loaded_theme = ElementTree.tostring(theme, encoding="utf-8")
    workbook.calculation = CalcProperties(calcId=191029, calcMode="autoNoTable", iterate=True,
                                         iterateCount=100, iterateDelta=0.001, fullCalcOnLoad=False)
    return workbook


def create_full_workbook(data, destination):
    workbook = new_workbook()
    write_summary(workbook, data)
    write_retention_matrix(workbook, data)
    names = [("注册日留存", "registration_day", "D0为注册日；Dn仅看注册后第n日是否有活跃记录。"),
             ("注册周留存", "registration_week", "以注册周一分组；Dn仍按每个用户自身注册日计算，分子分母加总后计算率。"),
             ("注册月留存", "registration_month", "按注册自然月分组；Dn按用户自身注册日计算，非各日留存率平均。"),
             ("注册后周窗口留存", "registration_week_window", "Wn：注册后D(7n-6)至D(7n)，窗口任一天活跃即留存，排除注册日。"),
             ("注册月窗口留存", "registration_month_window", "Mn：注册所在自然月之后第n个完整自然月；非滚动30天。")]
    for title, key, description in names:
        SheetWriter(workbook, title, description, REG_COLUMNS).table(REG_COLUMNS, data[key])
    for unit, title in (("week", "周"), ("month", "月")):
        columns = PERIOD_COLUMNS + [("retained", "目标期活跃人数", 21, "count"), ("rate", "活跃留存率", 17, "percent"), ("status", "计算状态", 55, "text")]
        SheetWriter(workbook, f"活跃用户{title}留存", f"同一批基期活跃用户在后第N个自然{title}是否仍活跃；基期及目标期必须完整覆盖。", columns).table(columns, data[f"active_{unit}"])
    for unit, title in (("week", "周"), ("month", "月")):
        columns = PERIOD_COLUMNS[:5] + [("category", "消费类别", 16, "text")] + PERIOD_COLUMNS[5:] + [
            ("later_active", "目标期仍活跃人数", 22, "count"), ("active_rate", "活跃留存率", 17, "percent"),
            ("later_consumer", "目标期同类消费人数", 24, "count"), ("consumer_rate", "同类消费留存率", 20, "percent"), ("status", "计算状态", 55, "text")]
        columns = columns[:-1] + [("active_no_consume", "仍活跃但无同类消费", 25, "count"), ("not_active", "目标期无活跃记录", 24, "count")] + columns[-1:]
        def destinations(rows):
            for row in rows:
                yield {**row, "active_no_consume": row["later_active"] - row["later_consumer"] if row["status"] == "可计算" else None,
                       "not_active": row["baseline"] - row["later_active"] if row["status"] == "可计算" else None}
        SheetWriter(workbook, f"消费用户{title}留存", "基期该类消费>0的同一批用户：继续同类消费+仍活跃但无同类消费+无活跃记录=基期人数；道具独立于总消费。", columns, freeze_at="H8").table(columns, destinations(data[f"consumer_{unit}"]))
    countries = data["reference"]["countries"]
    country_rows = [{**row, "country_name": countries.get(row["cohort"], "") or "未匹配名称"} for row in data["country"]]
    columns = [("cohort", "国家编码", 16, "text"), ("country_name", "国家名称", 22, "text")] + REG_COLUMNS[1:]
    SheetWriter(workbook, "国家注册留存", "按注册用户country_code分组；每个Dn分母仅包含可计算的注册用户。", columns).table(columns, country_rows)
    columns = [("uid", "用户ID", 18, "count"), ("created_at", "注册时间", 25, "text"), ("registered", "注册日期", 17, "text"),
               ("country", "国家编码", 15, "text"), ("active_days", "观察期活跃天数", 21, "count"),
               ("first_active", "观察期首个活跃日", 22, "text"), ("last_active", "观察期最后活跃日", 23, "text")]
    columns += [(f"D{n}", f"D{n}活跃（1/0）或状态", 24, "count") for n in data["analysis"]["retention_days"]]
    columns += [("activity_state", "当前活跃分组", 42, "text")]
    SheetWriter(workbook, "注册用户明细", "只含所选注册范围用户；首末活跃日与天数均限观察期。1=目标日活跃，0=目标日未活跃。", columns).table(columns, data["users"])
    columns = [("day", "日期", 16, "text"), ("registered", "纳入注册人数", 19, "count"), ("active", "纳入活跃人数", 19, "count"),
               ("total", "总消费人数", 18, "count"), ("normal", "普通礼物消费人数", 23, "count"), ("lucky", "幸运礼物消费人数", 23, "count"),
               ("game", "游戏消费人数", 20, "count"), ("shop", "道具消费人数", 20, "count"), ("status", "活跃数据覆盖状态", 25, "text"),
               ("captured_at", "该日活跃数据采集时间", 28, "text"),
               ("raw_registered", "原始注册人数", 19, "count"), ("excluded_registered", "排除注册人数", 19, "count"),
               ("raw_active", "原始活跃人数", 19, "count"), ("excluded_active", "排除活跃人数", 19, "count")]
    SheetWriter(workbook, "数据覆盖", "原始=纳入+排除；覆盖状态按原始活跃记录判断，异常用户从常规人数中排除；未采集不作0。", columns).table(columns, data["coverage"])
    columns = [("uid", "用户ID", 18, "text"), ("created_at", "用户表注册时间", 25, "text"),
               ("country", "国家编码", 15, "text"), ("first_pre_active", "首次早于注册的活跃日", 27, "text"),
               ("last_pre_active", "最后早于注册的活跃日", 27, "text"), ("pre_active_days", "注册前活跃记录数", 24, "count"),
               ("first_active", "观察期首个活跃日", 24, "text"), ("last_active", "观察期最后活跃日", 24, "text"),
               ("active_days", "排除的全部活跃记录数", 28, "count"), ("reason", "异常原因", 29, "text"),
               ("handling", "处理方式", 52, "text")]
    SheetWriter(workbook, "异常用户", "仅检查所选注册用户在观察范围内的日期矛盾；每人一行，整用户排除常规统计，不直接认定为测试账号。", columns).table(columns, data["anomalies"])
    workbook.save(destination)


def create_workbook(data, destination, *, profile="full"):
    if profile == "full":
        create_full_workbook(data, destination)
    elif profile == "recent":
        from focused_report import write_focus_report
        workbook = new_workbook()
        write_focus_report(workbook, data, SheetWriter)
        workbook.save(destination)
    else:
        raise ValueError("未知报表类型")


def export_atomic(data, destination, paths=None, manifest=None, *, profile="full"):
    descriptor, name = tempfile.mkstemp(prefix=".retention-report-", suffix=".xlsx", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        create_workbook(data, temporary, profile=profile)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        report_hash = digest(temporary)
        if manifest is not None:
            manifest["pending_report_sha256"] = report_hash
            manifest["report_profile"] = profile
            save_json(paths["manifest"], manifest)
        if destination.exists():
            raise ValueError(f"拒绝覆盖已有报表：{destination}")
        temporary.replace(destination)
        if manifest is not None:
            manifest.update(stage="report_complete", report_sha256=report_hash)
            manifest.pop("pending_report_sha256", None)
            save_json(paths["manifest"], manifest)
    finally:
        temporary.unlink(missing_ok=True)


def recover_report(paths, manifest):
    if not paths["report"].exists():
        return False
    expected = manifest.get("pending_report_sha256") or manifest.get("report_sha256")
    if not expected or digest(paths["report"]) != expected:
        raise ValueError("已有报表未通过哈希校验，拒绝覆盖")
    manifest.update(stage="report_complete", report_sha256=expected)
    manifest.pop("pending_report_sha256", None)
    save_json(paths["manifest"], manifest)
    return True


def main():
    parser = argparse.ArgumentParser(description="只读查询注册与活跃日数据，输出用户留存Excel报告")
    parser.add_argument("--mysql-config", type=Path, default=ROOT / "mysql-config.json")
    parser.add_argument("--analysis-config", type=Path, default=ROOT / "analysis-config.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", action="store_true", help="继续唯一匹配的未完成批次")
    group.add_argument("--resume-manifest", type=Path, help="继续指定批次，配置必须一致")
    group.add_argument("--from-manifest", type=Path, help="离线重导出，优先复用已校验的本地分析快照，不连接数据库")
    parser.add_argument("--recompute", action="store_true", help="配合--from-manifest使用：忽略分析缓存，从本地原始检查点重算")
    parser.add_argument("--output-dir", type=Path, help="输出目录；离线重导出默认写入原批次目录")
    parser.add_argument("--report-profile", choices=("recent", "full"), default="recent",
                        help="recent（默认）：近期三类人群7张表；full：全量概要及明细15张表")
    args = parser.parse_args()
    if args.recompute and not args.from_manifest:
        parser.error("--recompute 需要同时指定 --from-manifest")
    tag = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if args.from_manifest:
        paths = paths_from_manifest(args.from_manifest)
        with batch_lock(paths["lock"]):
            manifest = read_json(paths["manifest"])
            data = load_analysis(paths, manifest, recompute=args.recompute)
            output = args.output_dir.resolve() if args.output_dir else paths["report"].parent
            if not output.exists():
                output.mkdir(parents=True, exist_ok=True)
            label = "近期三类" if args.report_profile == "recent" else "全量"
            destination = output / f"用户留存分析-{label}-重导出-{tag}.xlsx"
            export_atomic(data, destination, profile=args.report_profile)
        print(destination)
        return
    config = load_config(args.mysql_config, args.analysis_config)
    output = args.output_dir.resolve() if args.output_dir else ROOT
    if not output.exists():
        output.mkdir(parents=True, exist_ok=True)
    paths = paths_from_manifest(args.resume_manifest) if args.resume_manifest else find_resume_paths(config, output) if args.resume else output_paths(tag, output) if args.output_dir else output_paths(tag)
    with batch_lock(paths["lock"]):
        manifest = collect(config, paths, resume=args.resume or bool(args.resume_manifest))
        if not recover_report(paths, manifest):
            data = load_analysis(paths, manifest)
            save_json(paths["data"], data)
            manifest.update(stage="json_complete", data_sha256=digest(paths["data"]))
            save_json(paths["manifest"], manifest)
            export_atomic(data, paths["report"], paths, manifest, profile=args.report_profile)
    print(paths["report"])


if __name__ == "__main__":
    main()
