"""Export a standalone consumer analysis workbook using the existing tools' Python stack."""

from __future__ import annotations

import argparse
import os
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties

from analysis import CONCENTRATION_FIELDS, LABELS, analyze, comparison_insights, spend_values, stats
from fetch_data import (ROOT, batch_lock, checkpoint_records, collect, digest, find_resume_paths,
                        load_config, output_paths, parse_date, paths_from_manifest, read_json,
                        save_json, validate_analysis)


SHEETS = ["分析汇总", "每日消费趋势", "每周消费变化", "用户消费汇总", "高消费用户追踪",
          "消费用户迁移", "消费变化用户", "消费金额分布", "国家消费分析", "国家每周变化", "消费集中度趋势"]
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


def money(tokens: Any, rate: Decimal, denominator: int = 1, *, precision: int = 4) -> float | str:
    if tokens is None:
        return "无数据"
    if denominator == 0:
        return "无分母"
    return float((Decimal(tokens) / rate / denominator).quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP))


def metric_values(stat: dict[str, Any], metric: int, rate: Decimal, *, precision=4) -> dict[str, Any]:
    values = stat["metrics"][metric]
    eighty_count = values["eighty_percent_user_count"]
    eighty_label = (f"{eighty_count:,}人（{ratio(eighty_count, values['consumers']):.2%}）"
                    if eighty_count is not None else "无消费")
    return {"metric": LABELS[metric], "active": stat["active_count"], "consumers": values["consumers"],
            "amount": money(values["tokens"], rate, precision=precision), "consumer_rate": ratio(values["consumers"], stat["active_count"]),
            "active_average": money(values["tokens"], rate, stat["active_count"], precision=precision),
            "consumer_average": money(values["tokens"], rate, values["consumers"], precision=precision),
            "median": money(values["median_tokens"], rate, precision=precision), "p90": money(values["p90_tokens"], rate, precision=precision),
            "p99": money(values["p99_tokens"], rate, precision=precision), "top_share": ratio(values["top_tokens"], values["tokens"]),
            "top_one_percent_count": values["top_one_percent_count"],
            "top_one_percent_share": ratio(values["top_one_percent_tokens"], values["tokens"]),
            "eighty_count": eighty_count if eighty_count is not None else "无消费",
            "eighty_share": ratio(eighty_count or 0, values["consumers"]), "eighty_label": eighty_label}


def common_columns():
    return [("metric", "消费项目", 20, "text"), ("active", "活跃人数", 14, "count"),
            ("consumers", "消费人数", 14, "count"), ("consumer_rate", "消费用户占比", 18, "percent"),
            ("amount", "消费金额($)", 21, "money"), ("active_average", "活跃用户人均($)", 23, "money"),
            ("consumer_average", "消费用户人均($)", 23, "money")]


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
            for letter, width in zip("BCDEFGH", (42, 23, 23, 23, 21, 21, 23)):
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
            self.append([None] + [row.get(column[0]) for column in columns], kinds,
                        table_row=True, stripe=index % 2 == 1)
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


def last_comparison(data):
    weeks = {row["week"]: row for row in data["weekly"]}
    comparable = [row for row in data["weekly"] if row["previous_week"]]
    if not comparable:
        return None, None
    current = comparable[-1]
    return weeks[current["previous_week"]], current


def comparison_values(previous, current, metric: int, rate: Decimal):
    before, after = previous["metrics"][metric], current["metrics"][metric]
    return {"metric": LABELS[metric], "before": money(before["tokens"], rate),
            "after": money(after["tokens"], rate), "delta": money(after["tokens"] - before["tokens"], rate),
            "growth": ratio(after["tokens"] - before["tokens"], before["tokens"]),
            "previous_consumers": before["consumers"], "current_consumers": after["consumers"],
            "consumer_delta": after["consumers"] - before["consumers"],
            "consumer_growth": ratio(after["consumers"] - before["consumers"], before["consumers"])}


def week_label(week: str) -> str:
    start = parse_date(week)
    return f"{start}至{start + timedelta(days=6)}"


def change_phrase(value: int, unit: str, rate: Decimal | None = None) -> str:
    if value == 0:
        return "持平"
    direction = "增加" if value > 0 else "减少"
    if rate:
        rounded = money(abs(value), rate, precision=2)
        amount = f"{rounded:,.2f}" if rounded else "不足0.01"
    else:
        amount = f"{abs(value):,}"
    return f"{direction}{amount}{unit}"


def core_change_rows(previous, current, rate):
    before, after = previous["metrics"][0], current["metrics"][0]
    rows = []
    for label, prior, now, kind, delta_kind in (
        ("总消费金额($)", money(before["tokens"], rate, precision=2), money(after["tokens"], rate, precision=2), "money2", "money_delta2"),
        ("消费人数", before["consumers"], after["consumers"], "count", "count_delta"),
        ("活跃人数", previous["active_count"], current["active_count"], "count", "count_delta")):
        raw_before = before["tokens"] if label == "总消费金额($)" else prior
        raw_after = after["tokens"] if label == "总消费金额($)" else now
        delta = money(raw_after - raw_before, rate, precision=2) if kind == "money2" else now - prior
        rows.append({"metric": label, "before": prior, "after": now, "delta": delta,
                     "growth": ratio(raw_after - raw_before, raw_before),
                     "_formats": {"before": kind, "after": kind, "delta": delta_kind}})
    prior_average = Decimal(before["tokens"]) / before["consumers"] if before["consumers"] else None
    now_average = Decimal(after["tokens"]) / after["consumers"] if after["consumers"] else None
    rows.append({"metric": "消费用户人均($)", "before": money(before["tokens"], rate, before["consumers"], precision=2),
                 "after": money(after["tokens"], rate, after["consumers"], precision=2),
                 "delta": money(now_average - prior_average, rate, precision=2) if prior_average is not None and now_average is not None else "无分母",
                 "growth": ratio(now_average - prior_average, prior_average) if prior_average is not None and now_average is not None else "无分母",
                 "_formats": {"before": "money2", "after": "money2", "delta": "money_delta2"}})
    prior_rate = Decimal(before["consumers"]) / previous["active_count"] if previous["active_count"] else None
    now_rate = Decimal(after["consumers"]) / current["active_count"] if current["active_count"] else None
    rows.append({"metric": "活跃用户中消费比例", "before": ratio(before["consumers"], previous["active_count"]),
                 "after": ratio(after["consumers"], current["active_count"]),
                 "delta": float((now_rate - prior_rate) * 100) if prior_rate is not None and now_rate is not None else "无分母",
                 "growth": "差值以百分点表示", "_formats": {"before": "percent", "after": "percent", "delta": "pp_delta"}})
    return rows


def share_point_change(previous_value, previous_total, current_value, current_total):
    if not previous_total or not current_total:
        return "无分母"
    return float((Decimal(current_value) / current_total - Decimal(previous_value) / previous_total) * 100)


def concentration_rows(previous, current, top_n):
    rows = []
    for label, key, denominator in ((f"Top {top_n}贡献金额占比", "top_tokens", "tokens"),
                                    ("前1%消费者贡献占比", "top_one_percent_tokens", "tokens")):
        rows.append({"metric": label, "before": ratio(previous[key], previous[denominator]),
                     "after": ratio(current[key], current[denominator]),
                     "delta": share_point_change(previous[key], previous[denominator], current[key], current[denominator])})
    before, after = previous["eighty_percent_user_count"], current["eighty_percent_user_count"]
    rows.append({"metric": "贡献80%金额所需人数", "before": before if before is not None else "无消费",
                 "after": after if after is not None else "无消费",
                 "delta": after - before if before is not None and after is not None else "不可比较",
                 "_formats": {"before": "count", "after": "count", "delta": "count_numeric_delta"}})
    rows.append({"metric": "上述人数占消费人数比例", "before": ratio(before or 0, previous["consumers"]),
                 "after": ratio(after or 0, current["consumers"]),
                 "delta": share_point_change(before or 0, previous["consumers"], after or 0, current["consumers"])})
    return rows


def concentration_facts(previous, current, top_n):
    if not previous["tokens"] or not current["tokens"]:
        return "两期存在零消费金额，相应占比及80%金额人数的可比值见下表。"
    return (f"Top {top_n}贡献占比由{ratio(previous['top_tokens'], previous['tokens']):.2%}至{ratio(current['top_tokens'], current['tokens']):.2%}，"
            f"前1%贡献占比由{ratio(previous['top_one_percent_tokens'], previous['tokens']):.2%}至{ratio(current['top_one_percent_tokens'], current['tokens']):.2%}，"
            f"贡献80%金额所需人数由{previous['eighty_percent_user_count']:,}人至{current['eighty_percent_user_count']:,}人。")


def write_change_rankings(writer, insights, rate):
    for source, label in (("users", "用户"), ("countries", "国家")):
        id_columns = [("user_id", "用户ID", 17, "text"), ("country_code", "国家代码", 16, "text")]
        if source == "countries":
            id_columns = [("country_code", "国家代码", 16, "text"), ("country_name", "国家名称", 26, "text")]
        columns = [("rank", "变化排名", 15, "count")] + id_columns
        columns += [("before", "上期金额($)", 23, "money2"), ("after", "本期金额($)", 23, "money2"),
                    ("delta", "金额增减($)", 23, "money_delta2"),
                    ("status", "消费状态" if source == "users" else "金额变化率", 25, "text" if source == "users" else "percent_delta")]
        for decreases, direction in ((True, "减少"), (False, "增加")):
            writer.section(f"消费{direction}最多的5个{label}（按金额增减排序）")
            selected = [row for row in insights[source] if row["delta_tokens"] < 0] if decreases else [row for row in insights[source] if row["delta_tokens"] > 0]
            selected.sort(key=lambda row: (row["delta_tokens"] if decreases else -row["delta_tokens"],
                                          row.get("user_id", row["country_code"])))
            rows = []
            for rank, row in enumerate(selected[:5], 1):
                rows.append({**row, "rank": rank, "user_id": str(row.get("user_id", "")),
                             "before": money(row["previous_tokens"], rate, precision=2),
                             "after": money(row["current_tokens"], rate, precision=2),
                             "delta": money(row["delta_tokens"], rate, precision=2),
                             "status": row["status"] if source == "users" else ratio(row["delta_tokens"], row["previous_tokens"])})
            writer.table(columns, rows, filtering=False)
            if not rows:
                writer.note(f"本次比较没有消费{direction}的{label}。")


def write_summary(workbook, data, rate):
    meta, totals = data["meta"], data["totals"]
    previous, current = last_comparison(data)
    columns = [("metric", "核心指标", 42, "text"), ("before", "上期", 23, "money2"),
               ("after", "本期", 23, "money2"), ("delta", "增减", 23, "money_delta2"),
               ("growth", "变化幅度", 21, "percent_delta")]
    scope = f"本期 {week_label(current['week'])}，对比上期 {week_label(previous['week'])}。" if current else "所选范围没有两个相邻完整周，暂无法生成周变化结论。"
    writer = SheetWriter(workbook, SHEETS[0], scope, columns, summary=True)
    writer.sheet.sheet_properties.tabColor = "17324D"
    if current:
        insights = comparison_insights(data, previous, current)
        before, after = previous["metrics"][0], current["metrics"][0]
        membership, exits = insights["membership"], insights["top_exits"]
        writer.section("核心变化（三类消费总额）")
        amount_change, count_change = after["tokens"] - before["tokens"], after["consumers"] - before["consumers"]
        amount_rate = f"（{ratio(amount_change, before['tokens']):+.2%}）" if before["tokens"] else ""
        count_rate = f"（{ratio(count_change, before['consumers']):+.2%}）" if before["consumers"] else ""
        writer.note(f"总消费{change_phrase(amount_change, '美元', rate)}{amount_rate}，消费人数{change_phrase(count_change, '人')}{count_rate}。", emphasis=True)
        writer.note(concentration_facts(before, after, meta["top_n"]), emphasis=True)
        changes = [(i, current["metrics"][i]["tokens"] - previous["metrics"][i]["tokens"]) for i in (1, 2, 3)]
        driver, delta = min(changes, key=lambda item: (item[1], item[0]))
        positives = sum(value for _, value in changes if value > 0)
        if delta < 0:
            writer.note(f"消费降幅最大的项目是{LABELS[driver]}，{change_phrase(delta, '美元', rate)}。增长项目合计增加{money(positives, rate, precision=2):,.2f}美元。")
        elif positives:
            driver, delta = max(changes, key=lambda item: (item[1], -item[0]))
            writer.note(f"三类消费均未下降，增幅最大的项目是{LABELS[driver]}，{change_phrase(delta, '美元', rate)}。")
        else:
            writer.note("普通礼物、幸运礼物和游戏消费金额均与上期持平。")
        original, others = insights["fixed_cohorts"]
        writer.note(f"上期Top {meta['top_n']}这批原有用户的消费{change_phrase(original['delta_tokens'], '美元', rate)}，其他用户{change_phrase(others['delta_tokens'], '美元', rate)}。")
        writer.note(f"Top {meta['top_n']}名单保留{membership['top_retained']}人，新进入{membership['top_entered']}人，退出{membership['top_exited']}人。退出者中{exits['still_consuming']}人仍有消费、{exits['active_zero']}人活跃零消费、{exits['inactive']}人未活跃。")
        net_change = "持平" if count_change == 0 else "净" + change_phrase(count_change, "人")
        writer.note(f"首次观察到消费或恢复消费共{insights['entered_consumers']:,}人，停止消费共{insights['stopped_consumers']:,}人，消费人数{net_change}。")
        writer.table(columns, core_change_rows(previous, current, rate), filtering=False)

        writer.section("消费集中度数值对比")
        concentration_columns = [("metric", "集中度指标", 42, "text"), ("before", "上期", 23, "percent"),
                                 ("after", "本期", 23, "percent"), ("delta", "增减", 23, "pp_numeric")]
        writer.table(concentration_columns, concentration_rows(before, after, meta["top_n"]), filtering=False)
        writer.note(f"前1%按正消费人数向上取整，上期{before['top_one_percent_count']}人、本期{after['top_one_percent_count']}人。各期重新排名，固定原Top人群变化在后面单列。")

        writer.section("哪类消费带来增减")
        category_columns = [("metric", "消费项目", 42, "text"), ("before", "上期金额($)", 23, "money2"),
                            ("after", "本期金额($)", 23, "money2"), ("delta", "金额增减($)", 23, "money_delta2"),
                            ("growth", "金额变化率", 21, "percent_delta"), ("consumer_delta", "消费人数增减", 21, "count_delta"),
                            ("consumer_growth", "人数变化率", 23, "percent_delta")]
        writer.table(category_columns, (comparison_values(previous, current, i, rate) for i in range(5)), filtering=False)

        writer.section("消费用户从哪里增加、从哪里减少")
        migration_columns = [("status", "用户类别", 42, "text"), ("count", "人数", 23, "count"),
                             ("before", "上期金额($)", 23, "money2"), ("after", "本期金额($)", 23, "money2"),
                             ("delta", "金额变化贡献($)", 23, "money_delta2")]
        rows = [{**row, "before": money(row["previous_tokens"], rate, precision=2),
                 "after": money(row["current_tokens"], rate, precision=2),
                 "delta": money(row["delta_tokens"], rate, precision=2)} for row in insights["migration"]]
        writer.table(migration_columns, rows, filtering=False)

        writer.section("原来那批核心消费者，现在消费了多少")
        fixed_columns = [("group", "固定用户人群", 42, "text"), ("before", "上期金额($)", 23, "money2"),
                         ("after", "本期金额($)", 23, "money2"), ("delta", "金额增减($)", 23, "money_delta2"),
                         ("growth", "金额变化率", 21, "percent_delta")]
        writer.table(fixed_columns, ({**row, "before": money(row["previous_tokens"], rate, precision=2),
                                     "after": money(row["current_tokens"], rate, precision=2),
                                     "delta": money(row["delta_tokens"], rate, precision=2),
                                     "growth": ratio(row["delta_tokens"], row["previous_tokens"])}
                                    for row in insights["fixed_cohorts"]), filtering=False)
        member_columns = [("group", "核心用户定义", 42, "text"), ("before", "上期人数", 23, "count"),
                          ("after", "本期人数", 23, "count"), ("retained", "两期都在", 23, "count"),
                          ("entered", "本期新进入", 21, "count"), ("exited", "本期退出", 21, "count"),
                          ("retention", "上期用户保留比例", 23, "percent")]
        rows = []
        for flag, label, key in (("top", f"消费前{meta['top_n']}名", "top_count"),
                                 ("high", f"周消费≥{meta['high_consumer_weekly_usd']}美元", "high_count")):
            rows.append({"group": label, "before": previous[key], "after": current[key],
                         "retained": membership[flag + "_retained"], "entered": membership[flag + "_entered"],
                         "exited": membership[flag + "_exited"], "retention": ratio(membership[flag + "_retained"], previous[key])})
        writer.table(member_columns, rows, filtering=False)
        core = data["core"]
        writer.note(f"在{core['full_week_count']}个完整周中，{core['top_union']}人曾进入Top {meta['top_n']}，{core['top_intersection']}人每个完整周都在名单中。")
        write_change_rankings(writer, insights, rate)

    writer.section("完整周趋势（总额与集中度）")
    trend_columns = [("week", "完整周范围", 42, "text"), ("amount", "消费金额($)", 23, "money2"),
                     ("consumers", "消费人数", 23, "count"), ("consumer_average", "消费用户人均($)", 23, "money2"),
                     ("top_share", f"Top {meta['top_n']}金额占比", 21, "percent"),
                     ("top_one_percent_share", "前1%金额占比", 21, "percent"),
                     ("eighty_label", "80%金额人数（占比）", 23, "text")]
    writer.table(trend_columns, ({**metric_values(week, 0, rate, precision=2), "week": week_label(week["week"])}
                                for week in data["weekly"] if week["complete"]), filtering=False)
    writer.section("整个所选期间的消费概况")
    writer.note(f"所选期间 {meta['start']}至{parse_date(meta['end']) - timedelta(days=1)}，共{totals['active_count']:,}名活跃用户、{data['source']['rows']:,}条用户日记录。")
    if data["source"]["missing_days"]:
        writer.note(f"有{len(data['source']['missing_days'])}个日期无记录，期间金额仅反映已采集记录，具体日期见每日消费趋势。", emphasis=True)
    period_columns = [("metric", "消费项目", 42, "text"), ("amount", "期间金额($)", 23, "money2"),
                      ("consumers", "期间消费人数", 23, "count"), ("consumer_rate", "消费用户占比", 23, "percent"),
                      ("active_average", "活跃用户人均($)", 21, "money2"),
                      ("consumer_average", "消费用户人均($)", 21, "money2"), ("daily_average", "日均消费金额($)", 23, "money2")]
    days = (parse_date(meta["end"]) - parse_date(meta["start"])).days
    writer.table(period_columns, ({**metric_values(totals, i, rate, precision=2),
                                  "daily_average": "存在无记录日" if data["source"]["missing_days"]
                                  else money(totals["metrics"][i]["tokens"], rate, days, precision=2)}
                                 for i in range(5)), filtering=False)
    writer.section("消费分布与集中度（整个所选期间）")
    distribution_columns = [("metric", "消费项目", 42, "text"), ("median", "消费用户中位数($)", 23, "money2"),
                            ("p90", "消费用户P90($)", 23, "money2"), ("p99", "消费用户P99($)", 23, "money2"),
                            ("top_share", f"本类Top {meta['top_n']}金额占比", 21, "percent")]
    writer.table(distribution_columns, (metric_values(totals, i, rate, precision=2) for i in range(5)), filtering=False)
    writer.section("期间集中度（整个所选期间）")
    period_concentration_columns = [("metric", "消费项目", 42, "text"), ("consumers", "消费人数", 23, "count"),
                                    ("top_share", f"Top {meta['top_n']}金额占比", 23, "percent"),
                                    ("top_one_percent_count", "前1%人数", 23, "count"),
                                    ("top_one_percent_share", "前1%金额占比", 21, "percent"),
                                    ("eighty_count", "80%金额所需人数", 21, "count"),
                                    ("eighty_share", "上述人数占比", 23, "percent")]
    writer.table(period_concentration_columns, (metric_values(totals, i, rate, precision=2) for i in range(5)), filtering=False)
    writer.section("返奖单列（整个所选期间）")
    refund_columns = [("metric", "返奖项目", 42, "text"), ("amount", "返奖金额($)", 23, "money2")]
    writer.table(refund_columns, ({"metric": label, "amount": money(value, rate, precision=2)}
                                 for label, value in zip(("幸运礼物普通返奖", "游戏普通返奖", "幸运礼物Jackpot", "游戏Jackpot"), totals["tokens"][4:])), filtering=False)
    writer.section("口径")
    for note in (f"总额=普通礼物+幸运礼物+游戏，道具单列。{meta['coin_tokens_per_usd']}金币=1美元。NULL金额按0处理。",
                 "变化比较使用最近两个相邻完整周，日期范围见页首。完整周为周一至周日，七天均有记录且已结束。",
                 "首次消费仅指观察期内首次观察到消费。停止消费包括活跃零消费及未活跃用户，均仅指本期状态。",
                 "金额按原始金币计算，汇总2位、明细4位小数。比例差额按未舍入值计算，以百分点展示。分位数仅针对正消费用户。",
                 "集中度按每期、本类正消费用户重新排名。前1%人数向上取整，80%人数为累计金额达到80%所需的最少人数。",
                 "集中度与消费金额、消费人数、人均消费并列展示。零消费期的占比和80%金额人数使用缺失标记。",
                 "增长、下降分别按原始金额排序。变化榜列出影响最大的5个用户和国家，其余记录见明细。"):
        writer.note(note)
    return writer


def write_details(workbook, data, rate):
    meta, totals = data["meta"], data["totals"]
    previous_comparison, current_comparison = last_comparison(data)
    common = common_columns()
    daily_columns = [("day", "日期", 15, "date"), ("status", "日期状态", 22, "text")] + common
    daily_columns += [("ordinary_return", "本类普通返奖($)", 24, "money"), ("jackpot", "本类Jackpot($)", 24, "money")]
    writer = SheetWriter(workbook, SHEETS[1], "每个日期分五类展示，活跃人数为当日去重人数。返奖仅在幸运礼物、游戏行显示。", daily_columns, freeze_at="E8")

    def daily_rows():
        for day in data["daily"]:
            for metric, amount in enumerate(spend_values(day["tokens"])):
                active, consumers = day["active_count"], day["consumers"][metric]
                unavailable = day["status"] == "无记录，待核实"
                yield {"day": parse_date(day["day"]), "status": day["status"], "metric": LABELS[metric],
                       "active": "无记录" if unavailable else active, "consumers": "无记录" if unavailable else consumers,
                       "consumer_rate": ratio(consumers, active), "amount": "无记录" if unavailable else money(amount, rate),
                       "active_average": money(amount, rate, active), "consumer_average": money(amount, rate, consumers),
                       "ordinary_return": money(day["tokens"][metric + 2], rate) if metric in (2, 3) and not unavailable else None,
                       "jackpot": money(day["tokens"][metric + 4], rate) if metric in (2, 3) and not unavailable else None}
    writer.table(daily_columns, daily_rows())

    weekly_columns = [("week", "周开始日", 15, "date"), ("status", "周状态", 20, "text")] + common
    weekly_columns += [("amount_delta", "较上周金额变化($)", 25, "money"), ("growth", "金额变化率", 18, "percent"),
                       ("consumer_delta", "消费人数变化", 19, "count"), ("consumer_growth", "消费人数变化率", 21, "percent"),
                       ("top_share", f"Top {meta['top_n']}金额占比", 23, "percent"),
                       ("top_overlap", "总额Top重合人数", 21, "count"), ("high_count", "总额周消费达标人数", 25, "count")]
    writer = SheetWriter(workbook, SHEETS[2], "同一周用户去重。环比仅比较相邻完整周。Top重合人数和周消费达标人数仅在三类总额行显示。", weekly_columns, freeze_at="E8")
    by_week = {row["week"]: row for row in data["weekly"]}

    def weekly_rows():
        for week in data["weekly"]:
            for metric in range(5):
                row = {"week": parse_date(week["week"]), "status": "完整周" if week["complete"] else "不足整周或缺失日",
                       **metric_values(week, metric, rate), "top_overlap": week["top_overlap"] if metric == 0 else None,
                       "high_count": week["high_count"] if metric == 0 and week["complete"] else None,
                       "amount_delta": "不可比较", "growth": "不可比较", "consumer_delta": "不可比较", "consumer_growth": "不可比较"}
                if week["previous_week"]:
                    change = comparison_values(by_week[week["previous_week"]], week, metric, rate)
                    row.update(amount_delta=change["delta"], growth=change["growth"],
                               consumer_delta=change["consumer_delta"], consumer_growth=change["consumer_growth"])
                yield row
    writer.table(weekly_columns, weekly_rows())

    user_columns = [("rank", "总额排名", 13, "count"), ("user_id", "用户ID", 17, "text"),
                    ("country_code", "国家代码", 15, "text"), ("active_days", "活跃天数", 14, "count"),
                    ("consume_days", "三类总额消费天数", 23, "count")]
    user_columns += [(f"amount{i}", label + "($)", 23, "money") for i, label in enumerate(LABELS)]
    user_columns += [("active_day_average", "活跃日均三类消费($)", 26, "money"),
                     ("consume_day_average", "消费日均三类消费($)", 26, "money")]
    user_columns += [(f"days{i}", LABELS[i] + "消费天数", 23, "count") for i in range(1, 5)]
    user_columns += [(f"return{i}", label + "($)", 26, "money") for i, label in enumerate(
        ("幸运礼物普通返奖", "游戏普通返奖", "幸运礼物Jackpot", "游戏Jackpot"))]
    writer = SheetWriter(workbook, SHEETS[3], "包含零消费活跃用户，按期间三类消费总额降序，同金额按用户ID升序。活跃日均与消费日均分别计算。", user_columns, freeze_at="E8")

    def user_rows():
        rank = 0
        for user in data["users"]:
            amounts = spend_values(user["tokens"])
            if amounts[0] > 0:
                rank += 1
            yield {**user, "user_id": str(user["user_id"]), "rank": rank if amounts[0] > 0 else None,
                   "consume_days": user["consume_days"][0],
                   "active_day_average": money(amounts[0], rate, user["active_days"]),
                   "consume_day_average": money(amounts[0], rate, user["consume_days"][0]),
                   **{f"amount{i}": money(value, rate) for i, value in enumerate(amounts)},
                   **{f"days{i}": user["consume_days"][i] for i in range(1, 5)},
                   **{f"return{i}": money(value, rate) for i, value in enumerate(user["tokens"][4:])}}
    writer.table(user_columns, user_rows())

    high_columns = [("user_id", "用户ID", 17, "text"), ("country_code", "国家代码", 15, "text")]
    high_changes = {}
    if current_comparison:
        high_columns += [("previous_amount", "最近比较上期金额($)", 27, "money"),
                         ("current_amount", "最近比较本期金额($)", 27, "money"),
                         ("amount_delta", "最近比较金额增减($)", 27, "money"),
                         ("rank_status", "最近比较Top名单变化", 28, "text")]
        for user in data["high_users"]:
            weeks = {week["week"]: week for week in user["weeks"]}
            prior, now = weeks[previous_comparison["week"]], weeks[current_comparison["week"]]
            if prior["top"] and now["top"]:
                status = "两期都在Top"
            elif now["top"]:
                status = "新进入Top"
            elif prior["top"]:
                status = "退出Top"
            else:
                status = "两期均未进Top"
            high_changes[user["user_id"]] = {"previous_amount": money(prior["tokens"], rate),
                                             "current_amount": money(now["tokens"], rate),
                                             "amount_delta": money(now["tokens"] - prior["tokens"], rate),
                                             "raw_delta": now["tokens"] - prior["tokens"], "rank_status": status}
    high_columns += [("top_weeks", "进入Top周数", 18, "count"), ("high_weeks", "消费达标周数", 19, "count"),
                     ("max_top_streak", "最长连续Top周数", 23, "count"), ("max_high_streak", "最长连续达标周数", 24, "count")]
    for week in data["full_weeks"]:
        high_columns += [(f"{week}_amount", f"{week} 金额($)", 25, "money"),
                         (f"{week}_rank", f"{week} 排名", 22, "count"),
                         (f"{week}_status", f"{week} 状态", 24, "text")]
    description = f"完整周曾进入Top {meta['top_n']}或周消费≥${meta['high_consumer_weekly_usd']}的用户。"
    if current_comparison:
        description += f"比较本期{week_label(current_comparison['week'])}与上期{week_label(previous_comparison['week'])}，按金额增减绝对值排序。"
    writer = SheetWriter(workbook, SHEETS[4], description, high_columns)

    def high_rows():
        ordered = data["high_users"]
        if current_comparison:
            ordered = sorted(ordered, key=lambda user: (-abs(high_changes[user["user_id"]]["raw_delta"]), user["user_id"]))
        for user in ordered:
            row = {**user, **high_changes.get(user["user_id"], {}), "user_id": str(user["user_id"])}
            for week in user["weeks"]:
                status = "未活跃" if not week["active"] else "活跃零消费" if not week["tokens"] else "有消费"
                if week["top"] or week["high"]:
                    status = "/".join(label for label, enabled in (("Top", week["top"]), ("达标", week["high"])) if enabled)
                row.update({f"{week['week']}_amount": money(week["tokens"], rate),
                            f"{week['week']}_rank": week["rank"], f"{week['week']}_status": status})
            yield row
    writer.table(high_columns, high_rows())

    migration_columns = [("previous_week", "上周开始日", 17, "date"), ("week", "本周开始日", 17, "date"),
                         ("metric", "消费项目", 20, "text"), ("status", "用户类别", 25, "text"),
                         ("count", "人数", 14, "count"), ("before", "上周金额($)", 21, "money"),
                         ("after", "本周金额($)", 21, "money"), ("delta", "金额变化贡献($)", 25, "money")]
    writer = SheetWriter(workbook, SHEETS[5], "各消费项目独立划分人群。五类变化贡献之和等于本周减上周金额。首次消费仅指观察期内首次。", migration_columns, freeze_at="F8")
    writer.table(migration_columns, ({**row, "previous_week": parse_date(row["previous_week"]), "week": parse_date(row["week"]),
                                     "metric": LABELS[row["metric"]], "before": money(row["previous_tokens"], rate),
                                     "after": money(row["current_tokens"], rate), "delta": money(row["delta_tokens"], rate)}
                                    for row in data["migrations"]))

    detail_columns = [("previous_week", "上周开始日", 17, "date"), ("week", "本周开始日", 17, "date"),
                      ("user_id", "用户ID", 17, "text"), ("country_code", "国家代码", 15, "text"),
                      ("status", "用户类别", 25, "text"), ("before", "上周三类总额($)", 23, "money"),
                      ("after", "本周三类总额($)", 23, "money"), ("delta", "金额变化($)", 21, "money"),
                      ("direction", "变化方向", 18, "text")]
    writer = SheetWriter(workbook, SHEETS[6], "最近比较周优先，同一比较周按金额变化绝对值降序。包含持续、首次、恢复及停止消费用户。", detail_columns, freeze_at="G8")
    ordered_changes = sorted(data["migration_users"], key=lambda row: (-parse_date(row["week"]).toordinal(), -abs(row["delta_tokens"]), row["user_id"]))
    writer.table(detail_columns, ({**row, "previous_week": parse_date(row["previous_week"]), "week": parse_date(row["week"]),
                                  "user_id": str(row["user_id"]), "before": money(row["previous_tokens"], rate),
                                  "after": money(row["current_tokens"], rate), "delta": money(row["delta_tokens"], rate),
                                  "direction": "增加" if row["delta_tokens"] > 0 else "减少" if row["delta_tokens"] < 0 else "持平"}
                                 for row in ordered_changes))

    band_columns = [("metric", "消费项目", 20, "text"), ("band", "期间美元消费档位", 28, "text"),
                    ("count", "人数", 15, "count"), ("active_share", "占活跃用户", 18, "percent"),
                    ("consumer_share", "占本类消费用户", 21, "percent"), ("amount", "消费金额($)", 21, "money"),
                    ("amount_share", "占本类消费金额", 21, "percent")]
    writer = SheetWriter(workbook, SHEETS[7], "先按用户累计整个所选期间的消费，再分档。零消费独立一档，边界为左闭右开，最后一档无上限。", band_columns)
    writer.table(band_columns, ({**row, "metric": LABELS[row["metric"]], "amount": money(row["tokens"], rate),
                                "active_share": ratio(row["count"], totals["active_count"]),
                                "consumer_share": ratio(row["count"], totals["metrics"][row["metric"]]["consumers"]) if row["band"] != "零消费" else None,
                                "amount_share": ratio(row["tokens"], totals["metrics"][row["metric"]]["tokens"])}
                               for row in data["bands"]))

    country_columns = [("country_code", "国家代码", 16, "text"), ("country_name", "国家名称", 28, "text")] + common
    country_columns += [("active_share", "占全平台活跃人数", 23, "percent"),
                        ("consumer_share", "占本类全平台消费人数", 27, "percent"),
                        ("share", "占本类全平台金额", 23, "percent"), ("median", "消费用户中位数($)", 24, "money"),
                        ("p90", "消费用户P90($)", 23, "money"), ("p99", "消费用户P99($)", 23, "money")]
    writer = SheetWriter(workbook, SHEETS[8], "国家使用日表country_code，每国人数在整个期间去重。各类金额占比使用同类全平台金额作为分母。", country_columns, freeze_at="E8")
    country_order = sorted(data["countries"], key=lambda row: (-row["metrics"][0]["tokens"], row["country_code"]))
    writer.table(country_columns, ({**country, **metric_values(country, metric, rate),
                                   "active_share": ratio(country["active_count"], totals["active_count"]),
                                   "consumer_share": ratio(country["metrics"][metric]["consumers"], totals["metrics"][metric]["consumers"]),
                                   "share": ratio(country["metrics"][metric]["tokens"], totals["metrics"][metric]["tokens"])}
                                  for country in country_order for metric in range(5)))

    country_week_columns = [("week", "周开始日", 17, "date"), ("status", "周状态", 23, "text")] + country_columns[:2] + common
    country_week_columns += [("delta", "较上周金额变化($)", 25, "money"), ("growth", "金额变化率", 18, "percent"),
                             ("consumer_delta", "消费人数变化", 20, "count")]
    writer = SheetWriter(workbook, SHEETS[9], "可比较周优先、日期倒序。各周国家按三类消费金额变化绝对值排序。无活跃用户的国家仍保留零值行。", country_week_columns, freeze_at="G8")
    lookup = {(row["week"], row["country_code"]): row for row in data["country_weeks"]}
    empty = stats((), meta["top_n"])

    def country_week_rows():
        ordered_weeks = sorted(data["weekly"], key=lambda week: (bool(week["previous_week"]), week["week"]), reverse=True)
        for week in ordered_weeks:
            def country_impact(country):
                current = lookup.get((week["week"], country["country_code"]), empty)["metrics"][0]["tokens"]
                previous = lookup.get((week["previous_week"], country["country_code"]), empty)["metrics"][0]["tokens"]
                return (-abs(current - previous) if week["previous_week"] else -current, country["country_code"])
            for country in sorted(country_order, key=country_impact):
                current = lookup.get((week["week"], country["country_code"]), empty)
                previous = lookup.get((week["previous_week"], country["country_code"]), empty)
                for metric in range(5):
                    change = comparison_values(previous, current, metric, rate)
                    yield {"week": parse_date(week["week"]), "status": "完整周" if week["complete"] else "不足整周或缺失日",
                           "country_code": country["country_code"], "country_name": country["country_name"],
                           **metric_values(current, metric, rate),
                           "delta": change["delta"] if week["previous_week"] else "不可比较",
                           "growth": change["growth"] if week["previous_week"] else "不可比较",
                           "consumer_delta": change["consumer_delta"] if week["previous_week"] else "不可比较"}
    writer.table(country_week_columns, country_week_rows())


def write_concentration(workbook, data, rate):
    meta = data["meta"]
    columns = [("metric", "消费项目", 22, "text"), ("week", "完整周范围", 34, "text"),
               ("consumers", "消费人数", 15, "count"), ("amount", "消费金额($)", 22, "money"),
               ("consumer_average", "消费用户人均($)", 24, "money"),
               ("top_share", f"Top {meta['top_n']}金额占比", 22, "percent"),
               ("top_one_percent_count", "前1%消费者人数", 22, "count"),
               ("top_one_percent_share", "前1%金额占比", 22, "percent"),
               ("eighty_count", "80%金额所需人数", 24, "count"),
               ("eighty_share", "上述人数占消费人数", 26, "percent"),
               ("top_one_point_delta", "前1%占比较上期增减", 29, "pp_numeric")]
    description = "按消费项目分组，完整周按时间递增。按本类正消费用户重新排名，前1%人数向上取整。"
    if not data["full_weeks"]:
        description = "所选范围暂无完整周。整个所选期间的集中度见分析汇总。"
    writer = SheetWriter(workbook, SHEETS[10], description, columns)
    lookup = {week["week"]: week for week in data["weekly"]}

    def rows():
        for metric in range(5):
            for week in data["weekly"]:
                if not week["complete"]:
                    continue
                point_delta = "无相邻可比周"
                if week["previous_week"]:
                    previous = lookup[week["previous_week"]]["metrics"][metric]
                    current = week["metrics"][metric]
                    point_delta = share_point_change(previous["top_one_percent_tokens"], previous["tokens"],
                                                     current["top_one_percent_tokens"], current["tokens"])
                yield {**metric_values(week, metric, rate), "week": week_label(week["week"]), "top_one_point_delta": point_delta}
    writer.table(columns, rows())


def create_workbook(data: dict[str, Any], output: Path, *, before_publish=None):
    if data.get("schema_version") != 2:
        raise ValueError("聚合数据需重算集中度，请用 --rebuild-from-checkpoints 重建")
    validate_analysis(data["meta"], check_today=False)
    if output.exists():
        raise ValueError(f"报表已存在，拒绝覆盖：{output}")
    workbook = Workbook(write_only=True)
    workbook.calculation = CalcProperties(calcMode="autoNoTable", iterate=True, iterateCount=100, iterateDelta=0.001)
    descriptor, name = tempfile.mkstemp(prefix=".consumer-report-", suffix=".part.xlsx", dir=output.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        rate = Decimal(data["meta"]["coin_tokens_per_usd"])
        write_summary(workbook, data, rate)
        write_details(workbook, data, rate)
        write_concentration(workbook, data, rate)
        workbook.active = 0
        workbook.save(temporary)
        checked = load_workbook(temporary, read_only=True, data_only=False)
        try:
            if checked.sheetnames != SHEETS:
                raise ValueError("导出工作表缺失或顺序错误")
            # Streaming XLSX files can omit dimension metadata, so count saved user rows explicitly.
            user_rows = sum(1 for _ in checked[SHEETS[3]].iter_rows(min_row=8, values_only=True))
            if user_rows != len(data["users"]):
                raise ValueError("保存后的用户明细行数不一致")
        finally:
            checked.close()
        if before_publish is not None:
            before_publish(digest(temporary))
        # Atomic publication without replacing a report created by another process.
        os.link(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
        workbook.close()


def aggregate(paths, manifest):
    if digest(paths["dictionary"]) != manifest.get("dictionary_sha256"):
        raise ValueError("国家字典快照校验失败")
    return analyze(checkpoint_records(paths, manifest), manifest["identity"]["analysis"],
                   country_names=read_json(paths["dictionary"])["countries"],
                   capture_day=parse_date(manifest["capture_day"]))


def verify_saved_aggregate(data: dict[str, Any], saved: dict[str, Any]) -> None:
    """Keep validating every legacy value when new derived metrics are added."""
    if saved.get("schema_version") not in {1, 2}:
        raise ValueError("不支持的聚合 JSON 版本")
    comparable = data
    if saved["schema_version"] == 1:
        def legacy_stat(stat):
            return {**stat, "metrics": [{key: value for key, value in metric.items() if key not in CONCENTRATION_FIELDS}
                                       for metric in stat["metrics"]]}
        comparable = {**data, "schema_version": 1, "totals": legacy_stat(data["totals"])}
        for collection in ("weekly", "countries", "country_weeks"):
            comparable[collection] = [legacy_stat(row) for row in data[collection]]
    if comparable != saved:
        raise ValueError("检查点重算与已保存聚合 JSON 不一致")


def rebuild_from_checkpoints(manifest_path: Path) -> Path:
    paths = paths_from_manifest(manifest_path)
    with batch_lock(paths["lock"]):
        manifest = read_json(paths["manifest"])
        if manifest.get("stage") not in {"json_complete", "report_complete"}:
            raise ValueError("批次尚未采集完成，请先续跑")
        if digest(paths["data"]) != manifest.get("data_sha256"):
            raise ValueError("最终聚合 JSON 校验失败")
        data = aggregate(paths, manifest)
        verify_saved_aggregate(data, read_json(paths["data"]))
        output = paths["report"].with_name(paths["report"].stem + "-重建-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".xlsx")
        create_workbook(data, output)
        return output


def main():
    parser = argparse.ArgumentParser(description="从活跃用户日表只读采集消费，导出消费者分析Excel")
    parser.add_argument("--mysql-config", type=Path, default=ROOT / "mysql-config.json")
    parser.add_argument("--analysis-config", type=Path, default=ROOT / "analysis-config.json")
    parser.add_argument("--output-dir", type=Path, default=ROOT)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--resume", action="store_true")
    modes.add_argument("--resume-manifest", type=Path)
    modes.add_argument("--rebuild-from-checkpoints", type=Path)
    args = parser.parse_args()
    if args.rebuild_from_checkpoints:
        print(f"已重建：{rebuild_from_checkpoints(args.rebuild_from_checkpoints)}")
        return
    config = load_config(args.mysql_config, args.analysis_config)
    root = args.output_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.resume_manifest:
        paths, resume = paths_from_manifest(args.resume_manifest), True
    elif args.resume:
        paths, resume = find_resume_paths(config, root), True
    else:
        paths, resume = output_paths(datetime.now().strftime("%Y%m%d-%H%M%S-%f"), root), False
    with batch_lock(paths["lock"]):
        manifest = collect(config, paths, resume=resume)
        if manifest["stage"] == "json_complete":
            # Verify checkpoints even when collection finished before an earlier export failure.
            data = aggregate(paths, manifest)
            verify_saved_aggregate(data, read_json(paths["data"]))
        else:
            data = aggregate(paths, manifest)
            save_json(paths["data"], data)
            manifest.update(stage="json_complete", data_sha256=digest(paths["data"]))
            save_json(paths["manifest"], manifest)
        if paths["report"].exists():
            # Only accept a report whose pre-publication checksum was durably committed.
            if digest(paths["report"]) != manifest.get("pending_report_sha256"):
                raise ValueError("同批次报表已存在但哈希未通过，请使用离线重建另存新报表")
        else:
            def record_prepared_report(checksum):
                manifest["pending_report_sha256"] = checksum
                save_json(paths["manifest"], manifest)
            create_workbook(data, paths["report"], before_publish=record_prepared_report)
        manifest.update(stage="report_complete", report_sha256=digest(paths["report"]))
        save_json(paths["manifest"], manifest)
    print(f"分析报表：{paths['report']}")
    print(f"聚合 JSON：{paths['data']}")
    print(f"查询 SQL：{paths['sql']}")


if __name__ == "__main__":
    main()
