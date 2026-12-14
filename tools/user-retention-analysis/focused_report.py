"""Portable seven-sheet focused report. All inputs are the already loaded local analysis."""
from __future__ import annotations

from datetime import date, timedelta

from analysis import CATEGORIES, add_months, month_start, week_start

FORMAL_START = date(2026, 2, 8)


def caption(start, end):
    return f"{start} 至 {end[5:] if start[:4] == end[:4] else end}"


def state_text(value):
    if value.startswith("注册范围"):
        return value
    if value == "部分可计算":
        return "部分到期"
    for phrase in ("未到期", "未覆盖", "数据缺失"):
        if phrase in value:
            return phrase
    return value


def rate(row, numerator="retained", denominator="eligible"):
    if row["status"] != "可计算":
        return state_text(row["status"])
    return row[numerator] / row[denominator] if row[denominator] else "n.a."


def delta(current, previous, key="rate"):
    if current and previous and isinstance(current.get(key), (int, float)) and isinstance(previous.get(key), (int, float)):
        return (current[key] - previous[key]) * 100
    return None


def latest(rows, denominator="baseline"):
    valid = [row for row in rows if row["status"] == "可计算" and row.get(denominator)]
    return (valid[-1] if valid else None, valid[-2] if len(valid) > 1 else None)


def focus_view(data):
    """Select three completed registration months and eight completed base weeks without I/O."""
    config = data["analysis"]
    end = date.fromisoformat(config["observation_end"])
    reg_end = month_start(end)
    reg_start = add_months(reg_end, -3)
    week_end = week_start(end)
    week_begin = week_end - timedelta(weeks=8)
    registry = {(row["cohort"], row["horizon"]): row for row in data["registration_month"]}
    source_start, source_end = date.fromisoformat(config["cohort_start"]), date.fromisoformat(config["cohort_end"])

    def registration(month, horizon):
        source = registry.get((str(month), horizon))
        if source is None:
            status = "未配置该留存窗口" if int(horizon[1:]) not in config["retention_days"] else "注册范围未覆盖"
            row = {"registered": None, "eligible": None, "retained": None, "status": status}
        else:
            row = dict(source)
            required_start = max(month, FORMAL_START) if month == month_start(FORMAL_START) else month
            if source_start > required_start or source_end < add_months(month, 1):
                row["status"] = "注册范围未覆盖完整月"
        row.update(month=str(month)[:7], cohort=str(month), horizon=horizon)
        row["rate"] = rate(row)
        return row

    recent = {h: [registration(add_months(reg_start, index), h) for index in range(3)] for h in ("D1", "D7", "D30")}

    def weeks(table, category=None):
        source = {row["base"]: row for row in data[table] if row["offset"] == 1
                  and (category is None or row.get("category") == category)}
        result = []
        for index in range(8):
            base = week_begin + timedelta(weeks=index)
            target = base + timedelta(weeks=1)
            row = dict(source[str(base)]) if str(base) in source else {
                "base": str(base), "base_end": str(base + timedelta(days=6)), "target": str(target),
                "target_end": str(target + timedelta(days=6)), "baseline": None, "retained": None,
                "later_active": None, "later_consumer": None,
                "status": "未配置周偏移1" if 1 not in config["weekly_offsets"] else "观察范围未覆盖"}
            row["period"] = caption(row["base"], row["base_end"])
            row["target_period"] = caption(row["target"], row["target_end"])
            if category:
                row["active_no_consume"] = row["later_active"] - row["later_consumer"] if row["status"] == "可计算" else None
                row["not_active"] = row["baseline"] - row["later_active"] if row["status"] == "可计算" else None
                row["rate"] = rate(row, "later_consumer", "baseline")
            else:
                row["rate"] = rate(row, "retained", "baseline")
            row["delta"] = delta(row, result[-1] if result else None)
            result.append(row)
        return result

    active, consumer = weeks("active_week"), weeks("consumer_week", "总消费")
    current, previous = latest(consumer)
    categories = []
    if current:
        for category in CATEGORIES[1:]:
            source = next((row for row in data["consumer_week"] if row["base"] == current["base"]
                           and row["offset"] == 1 and row["category"] == category), None)
            if source:
                row = dict(source)
                row.update(active_no_consume=row["later_active"] - row["later_consumer"] if row["status"] == "可计算" else None,
                           not_active=row["baseline"] - row["later_active"] if row["status"] == "可计算" else None)
                row["rate"] = rate(row, "later_consumer", "baseline")
                categories.append(row)
    long_term = []
    month = month_start(FORMAL_START)
    while month < reg_start:
        long_term.append((registration(month, "D90"), registration(month, "D180")))
        month = add_months(month, 1)
    return {"cutoff": str(end - timedelta(days=1)), "reg_start": str(reg_start), "reg_end": str(reg_end),
            "week_start": str(week_begin), "week_end": str(week_end - timedelta(days=1)), "recent": recent,
            "registered": sum(row["registered"] or 0 for row in recent["D7"]),
            "recent_excluded": sum(str(reg_start) <= row["created_at"][:10] < str(reg_end) for row in data["anomalies"]),
            "active": active, "consumer": consumer, "categories": categories, "long_term": long_term,
            "consumer_current": current, "consumer_previous": previous}


REG = [("month", "注册月份", 21, "text"), ("registered", "纳入注册人数", 20, "count"),
       ("eligible", "可计算人数（分母）", 23, "count"), ("retained", "留存人数", 20, "count"),
       ("rate", "留存率 / 状态", 25, "percent"), ("delta", "较前月（百分点）", 23, "pp_numeric"),
       ("status", "计算状态", 34, "text")]
ACTIVE = [("period", "基期周（含首尾）", 28, "text"), ("baseline", "基期活跃人数", 20, "count"),
          ("target_period", "下一周（含首尾）", 28, "text"), ("retained", "下一周回访人数", 23, "count"),
          ("rate", "回访率 / 状态", 25, "percent"), ("delta", "较前组（百分点）", 23, "pp_numeric"),
          ("status", "计算状态", 42, "text")]
DESTINATIONS = [("label", "后续状态", 30, "text"), ("count", "本组人数", 20, "count"),
                ("share", "本组占比", 20, "percent"), ("previous_count", "前组人数", 20, "count"),
                ("previous_share", "前组占比", 20, "percent"), ("delta", "占比差（百分点）", 23, "pp_numeric"),
                ("context", "目标周判断", 36, "text")]


def destinations(current, previous):
    output = []
    for key, label, context in (("later_consumer", "继续消费", "目标周仍有三类消费"),
                                ("active_no_consume", "仍活跃，但没有消费", "目标周活跃，三类消费为0"),
                                ("not_active", "没有活跃记录", "目标周未见活跃记录")):
        share = current[key] / current["baseline"] if current else None
        before = previous[key] / previous["baseline"] if previous else None
        output.append({"label": label, "count": current[key] if current else None, "share": share,
                       "previous_count": previous[key] if previous else None, "previous_share": before,
                       "delta": (share - before) * 100 if current and previous else None, "context": context})
    return output


def write_focus_report(workbook, data, Writer):
    view = focus_view(data)
    current, previous = view["consumer_current"], view["consumer_previous"]
    breakdown = destinations(current, previous)
    reg_label = f"{view['reg_start']} 至 {date.fromisoformat(view['reg_end']) - timedelta(days=1)}"
    week_label = f"{view['week_start']} 至 {view['week_end']}"

    sheet = Writer(workbook, "核心概览", "三类分开看：新注册用户是否回来、原有活跃用户是否继续使用、原有消费者下一周去了哪里。", [], summary=True)
    sheet.note(f"观察截止 {view['cutoff']}；注册人群 {reg_label}，共{view['registered']:,}人；活跃和消费基期为最近8个完整周 {week_label}。")
    sheet.section("01 注册用户留存：近期新用户留下多少？")
    columns = [("label", "指标 / 分组", 28, "text"), ("month", "注册月份", 22, "text"),
               ("eligible", "注册人数（分母）", 22, "count"), ("retained", "留存人数", 20, "count"),
               ("rate", "留存率", 22, "percent"), ("delta", "较前组（百分点）", 23, "pp_numeric"),
               ("context", "判断窗口", 35, "text")]
    rows = []
    for horizon in ("D7", "D30"):
        now, before = latest(view["recent"][horizon], "eligible")
        for row, label in ((now, "最近完整月"), (before, "前一个月")):
            rows.append({**(row or {}), "label": f"{horizon} {label}", "delta": delta(now, before) if label == "最近完整月" else None,
                         "context": f"注册后第{horizon[1:]}天当天" if row else "暂无完整可计算注册月 / 未配置该窗口"})
    sheet.table(columns, rows, filtering=False)
    sheet.note("只比较完整覆盖且全部可计算的注册月；部分到期率不混入完整月比较，详见“注册用户留存”。")
    sheet.section("02 活跃用户留存：原有使用者下一周回来多少？")
    now, before = latest(view["active"])
    active_summary = [("label", "比较组", 28, "text"), ("period", "基期周", 27, "text"),
                      ("baseline", "基期活跃人数", 22, "count"), ("retained", "下一周回访人数", 23, "count"),
                      ("rate", "回访率", 20, "percent"), ("delta", "较前组（百分点）", 23, "pp_numeric"),
                      ("target_period", "下一周观察区间", 34, "text")]
    sheet.table(active_summary, [{**(row or {}), "delta": delta(now, before) if index == 0 else None,
                                 "label": "本组" if index == 0 and row else "前组" if row else "暂无完整可计算周"}
                                for index, row in enumerate((now, before))], filtering=False)
    sheet.note("按近期活跃行为选人，不限注册时间；8个完整基期周中，尚未完整结束的下一周不当成0%。")
    sheet.section("03 消费用户留存：原来的消费者下一周去了哪里？")
    for row, label in ((current, "本组"), (previous, "前组")):
        sheet.note(f"{label}：基期 {row['period']} 消费的 {row['baseline']:,} 人，观察 {row['target_period']}。" if row else f"{label}：暂无完整可计算消费周。")
    sheet.table(DESTINATIONS, breakdown, filtering=False)
    sheet.note("三类人数合计等于各自基期消费者人数，不包括目标周新增消费者。总消费=普通礼物+幸运礼物+游戏，道具独立。")
    sheet.note("长期注册对照单独展示同一D90、D180；未到期、部分到期均保留状态，不直接判定改善或恶化。")

    sheet = Writer(workbook, "注册用户留存", f"注册范围 {reg_label}；观察到 {view['cutoff']}；包括未活跃注册用户，已排除{view['recent_excluded']}名日期异常账号。", REG)
    for horizon in ("D7", "D30", "D1"):
        sheet.section(f"{horizon}：注册后第{horizon[1:]}天当天活跃")
        rows = view["recent"][horizon]
        sheet.table(REG, [{**row, "delta": delta(row, rows[index-1]) if index else None} for index, row in enumerate(rows)], filtering=False)
    sheet.note("部分到期保留可计算人数与留存人数，但不显示可比较的率。数据范围未完整覆盖注册月时，也不进入完整月比较。")

    sheet = Writer(workbook, "活跃用户留存", f"近期8个完整基期周 {week_label}；按活跃行为选人，不限注册月份。", ACTIVE)
    sheet.table(ACTIVE, view["active"])
    sheet.note("每周固定同一批人，观察下一自然周是否活跃。各周人群重叠，不能相加；最后一组下一周尚未结束时保留未到期状态。")

    columns = [("period", "基期周", 28, "text"), ("baseline", "基期消费人数", 20, "count"),
               ("later_consumer", "继续消费人数", 21, "count"), ("active_no_consume", "仍活跃但没有消费", 25, "count"),
               ("not_active", "没有活跃记录", 22, "count"), ("rate", "继续消费比例 / 状态", 25, "percent"),
               ("delta", "较前组（百分点）", 23, "pp_numeric"), ("target_period", "下一周", 28, "text"), ("status", "计算状态", 44, "text")]
    sheet = Writer(workbook, "消费用户留存", f"近期8个完整基期周 {week_label}；三类总消费>0的用户，不限注册月份，道具独立。", columns)
    sheet.table(columns, view["consumer"])
    sheet.section("最近可比较一组的消费者去向")
    sheet.table(DESTINATIONS, breakdown, filtering=False)
    sheet.section("同一基期的消费分类补充")
    fields = [("category", "消费类别", 22, "text")] + columns[1:6] + [("context", "说明", 40, "text")]
    sheet.table(fields, [{**row, "context": "道具独立，注意实际样本人数" if row["category"] == "道具" else "按该类基期消费者追踪"} for row in view["categories"]], filtering=False)
    sheet.note("继续消费+仍活跃但没有消费+无活跃记录=基期人数。不同类别人群可能重叠，不能相加。无活跃记录不代表永久流失。")

    columns = [("month", "注册月份", 20, "text"), ("registered", "纳入注册人数", 21, "count"),
               ("d90_retained", "D90留存人数", 22, "count"), ("d90_rate", "D90留存率 / 状态", 27, "percent"),
               ("d90_status", "D90状态", 32, "text"), ("d180_eligible", "D180可计算人数", 23, "count"),
               ("d180_retained", "D180留存人数", 23, "count"), ("d180_rate", "D180留存率 / 状态", 27, "percent"), ("d180_status", "D180状态", 34, "text")]
    sheet = Writer(workbook, "长期注册留存", f"长期对照：正式上线{FORMAL_START}至近期三个月之前注册的用户；只比较完整可计算的同一个Dn。", columns)
    sheet.table(columns, [{"month": a["month"], "registered": a["registered"], "d90_retained": a["retained"], "d90_rate": a["rate"], "d90_status": a["status"],
                           "d180_eligible": b["eligible"], "d180_retained": b["retained"], "d180_rate": b["rate"], "d180_status": b["status"]} for a,b in view["long_term"]])
    sheet.note("部分到期、未到期和未采集分别标注。原快照未覆盖的人群或未配置的留存窗口，不自动补查数据库。")

    columns = [("uid", "用户ID", 18, "text"), ("created_at", "用户表注册时间", 25, "text"), ("country", "国家", 15, "text"),
               ("first_pre_active", "首次早于注册的活跃日", 27, "text"), ("last_pre_active", "最后早于注册的活跃日", 27, "text"),
               ("active_days", "原观察期排除活跃记录", 27, "count"), ("recent", "是否属于近期注册分析", 29, "text")]
    sheet = Writer(workbook, "异常用户", f"沿用原批次{data['excluded_user_count']}人异常排除结果；其中{view['recent_excluded']}人在近期注册范围。记录数为原始全观察范围。", columns)
    sheet.table(columns, [{**row, "recent": "是" if view["reg_start"] <= row["created_at"][:10] < view["reg_end"] else "否"} for row in data["anomalies"]])

    columns = [("item", "项目", 32, "text"), ("value", "范围 / 规则", 78, "text")]
    sheet = Writer(workbook, "口径与范围", "固定人群，观察后续；同一个人可能同时属于三类，三类人数不能相加。", columns)
    definitions = [
        ("注册用户留存", f"最近3个完整注册月 {reg_label}，观察到 {view['cutoff']}，D7/D30只比较完整到期组。"),
        ("活跃用户留存", f"最近8个完整基期周 {week_label}，追踪基期用户在下一周是否活跃，不限注册时间。"),
        ("消费用户留存", "同上8周按消费行为选人，分为继续消费、仍活跃但未消费、无活跃记录。"),
        ("长期注册留存", "正式上线日起至近期三个月之前的注册月；未采集月份或未配置窗口不补查数据库。"),
        ("观察截止", view["cutoff"]),
        ("活跃与消费", "日表有记录即活跃。总消费为普通礼物+幸运礼物+游戏；道具独立，消费不等于充值。"),
        ("状态说明", "未到期、部分到期、未覆盖分别标注，均不当成0%；n.a.为没有可计算分母。"),
        ("数据来源", "本批次固定的本地分析快照；离线重导出不连接数据库。"),
        ("原采集时间", f"{data['capture_start']} 至 {data['capture_end']}"),
        ("原始范围", f"注册 [{data['analysis']['cohort_start']}, {data['analysis']['cohort_end']})；观察 [{data['analysis']['observation_start']}, {data['analysis']['observation_end']})"),
        ("异常排除", "整用户排除，不改变原数据库数据，也不直接断定为测试账号。"),
    ]
    sheet.table(columns, [{"item": key, "value": value, "_wrap": True} for key,value in definitions])
