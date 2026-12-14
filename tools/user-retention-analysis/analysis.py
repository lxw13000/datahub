"""Calendar-based retention, with explicit eligibility and missing-data states."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta

from fetch_data import checkpoint_records, date_range, parse_date, read_verified_json, registration_time, validate_analysis

CATEGORIES = ("总消费", "普通礼物", "幸运礼物", "游戏", "道具")
STATES = ("eligible", "not_due", "uncovered", "missing")
STATE_NAMES = {"eligible": "可计算", "not_due": "未到期", "uncovered": "未覆盖", "missing": "数据缺失/待核实"}
STATE_GROUPS = ("最近7天有活跃", "最近活跃在8—30天区间", "最近活跃在31—90天区间",
                "最近90天无活跃（有更早记录）", "观察范围内无活跃记录", "数据缺口，当前状态待核实")


def month_start(day):
    return day.replace(day=1)


def add_months(day, count):
    index = day.year * 12 + day.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def week_start(day):
    return day - timedelta(days=day.weekday())


def fraction(numerator, denominator):
    return numerator / denominator if denominator else None


class Observation:
    def __init__(self, start, end, coverage):
        self.start, self.end, self.coverage = start, end, coverage
        self.cache = {}

    def window(self, start, end):
        key = (start, end)
        if key not in self.cache:
            if end > self.end:
                result = ("not_due", 0)
            elif start < self.start:
                result = ("uncovered", 0)
            else:
                mask = ((1 << (end - start).days) - 1) << (start - self.start).days
                result = ("eligible", mask) if mask & self.coverage == mask else ("missing", 0)
            self.cache[key] = result
        return self.cache[key]


def new_registration_row(cohort, horizon, target):
    return {"cohort": cohort, "horizon": horizon, "target": target,
            "registered": 0, "eligible": 0, "retained": 0, "not_due": 0, "uncovered": 0, "missing": 0}


def finish_registration(row):
    row["rate"] = fraction(row["retained"], row["eligible"])
    if not row["registered"]:
        row["status"] = "无注册用户"
    elif row["eligible"] == row["registered"]:
        row["status"] = "可计算"
    elif row["eligible"]:
        row["status"] = "部分可计算"
    else:
        states = [STATE_NAMES[key] for key in STATES[1:] if row[key]]
        row["status"] = "、".join(states)
    if not row["eligible"]:
        row["retained"] = None
    return row


def aggregate_registration(rows, grouping, target="各注册日对应窗口；分母仅含可计算用户"):
    grouped = {}
    for row in rows:
        key = (grouping(row), row["horizon"])
        result = grouped.setdefault(key, new_registration_row(*key, target))
        for field in ("registered", *STATES, "retained"):
            result[field] += row[field] or 0
    return [finish_registration(value) for value in grouped.values()]


def registration_tables(registrations, users, analysis, observation):
    days = defaultdict(list)
    for uid, registered_at, country in registrations:
        days[registered_at.date()].append((uid, country))
    exact, relative, monthly, countries = [], [], [], {}
    for day in date_range(parse_date(analysis["cohort_start"]), parse_date(analysis["cohort_end"])):
        people = days[day]
        windows = []
        for n in analysis["retention_days"]:
            target = day + timedelta(days=n)
            windows.append((exact, f"D{n}", target, target + timedelta(days=1), True))
        for n in analysis["weekly_offsets"]:
            windows.append((relative, f"W{n}", day + timedelta(days=7 * n - 6), day + timedelta(days=7 * n + 1), False))
        for n in analysis["monthly_offsets"]:
            target = add_months(day, n)
            windows.append((monthly, f"M{n}", target, add_months(target, 1), False))
        for destination, horizon, start, end, is_exact in windows:
            state, mask = observation.window(start, end)
            row = new_registration_row(day.isoformat(), horizon, f"{start} 至 {end - timedelta(days=1)}")
            row["registered"] = row[state] = len(people)
            row["retained"] = sum(bool(users.get(uid, [0])[0] & mask) for uid, _ in people) if state == "eligible" else 0
            destination.append(finish_registration(row))
            if is_exact:
                for uid, country in people:
                    key = (country, horizon)
                    item = countries.setdefault(key, new_registration_row(country or "未设置", horizon, "各注册日 + N 天"))
                    item["registered"] += 1
                    item[state] += 1
                    item["retained"] += int(state == "eligible" and bool(users.get(uid, [0])[0] & mask))
    month_rows = aggregate_registration(monthly, lambda row: month_start(parse_date(row["cohort"])).isoformat())
    for row in month_rows:
        target = add_months(parse_date(row["cohort"]), int(row["horizon"][1:]))
        row["target"] = f"{target} 至 {add_months(target, 1) - timedelta(days=1)}"
    return {
        "registration_day": exact,
        "registration_week": aggregate_registration(exact, lambda row: week_start(parse_date(row["cohort"])).isoformat()),
        "registration_month": aggregate_registration(exact, lambda row: month_start(parse_date(row["cohort"])).isoformat()),
        "registration_week_window": relative,
        "registration_month_window": month_rows,
        "country": [finish_registration(value) for _, value in sorted(countries.items(), key=lambda item: (item[0][0], int(item[0][1][1:])))],
        "registration_overall": aggregate_registration(exact, lambda row: "全部所选注册用户"),
    }


def period_tables(users, analysis, observation, unit):
    weekly = unit == "week"
    base = week_start(observation.start) if weekly else month_start(observation.start)
    offsets = analysis["weekly_offsets" if weekly else "monthly_offsets"]
    active, consumers = [], []
    while base < observation.end:
        end = base + timedelta(days=7) if weekly else add_months(base, 1)
        base_state, base_mask = observation.window(base, end)
        members = [[uid for uid, masks in users.items() if masks[index] & base_mask] for index in range(6)]
        for n in offsets:
            target = base + timedelta(days=n * 7) if weekly else add_months(base, n)
            target_end = target + timedelta(days=7) if weekly else add_months(target, 1)
            target_state, target_mask = observation.window(target, target_end)
            computable = base_state == target_state == "eligible"
            common = {"base": base.isoformat(), "base_end": (end - timedelta(days=1)).isoformat(),
                      "offset": n, "target": target.isoformat(), "target_end": (target_end - timedelta(days=1)).isoformat(),
                      "status": "可计算" if computable else f"基期：{STATE_NAMES[base_state]}；目标期：{STATE_NAMES[target_state]}"}
            denominator = len(members[0]) if base_state == "eligible" else None
            retained = sum(bool(users[uid][0] & target_mask) for uid in members[0]) if computable else None
            active.append({**common, "baseline": denominator, "retained": retained,
                           "rate": fraction(retained, denominator) if computable else None})
            for index, category in enumerate(CATEGORIES, 1):
                denominator = len(members[index]) if base_state == "eligible" else None
                later_active = sum(bool(users[uid][0] & target_mask) for uid in members[index]) if computable else None
                later_consumer = sum(bool(users[uid][index] & target_mask) for uid in members[index]) if computable else None
                consumers.append({**common, "category": category, "baseline": denominator,
                                  "later_active": later_active, "later_consumer": later_consumer,
                                  "active_rate": fraction(later_active, denominator) if computable else None,
                                  "consumer_rate": fraction(later_consumer, denominator) if computable else None})
        base = end
    return active, consumers


def build_analysis(paths, manifest):
    analysis = validate_analysis(manifest["identity"]["analysis"], check_today=False)
    reference = read_verified_json(paths["reference"], manifest["reference_sha256"])
    registrations, registered_by_id = [], {}
    registration_counts, daily = Counter(), {}
    for day, values in checkpoint_records(paths, manifest, "registrations"):
        uid, timestamp, country = values
        if uid in registered_by_id:
            raise ValueError(f"注册用户重复：{uid}")
        registered_at = registration_time(timestamp)
        registered_by_id[uid] = registered_at
        registrations.append((uid, registered_at, country))
        registration_counts[day] += 1
    observed_start, observed_end = parse_date(analysis["observation_start"]), parse_date(analysis["observation_end"])
    users, coverage, anomalies = {}, 0, {}
    for day, values in checkpoint_records(paths, manifest, "activity"):
        uid, normal, lucky, game, shop = values
        if uid in registered_by_id and day < registered_by_id[uid].date():
            anomaly = anomalies.setdefault(uid, {"uid": uid, "created_at": str(registered_by_id[uid]),
                "first_pre_active": day.isoformat(), "last_pre_active": day.isoformat(), "pre_active_days": 0,
                "reason": "活跃日期早于注册日期", "handling": "整用户排除常规注册、活跃及消费留存统计"})
            anomaly["last_pre_active"] = day.isoformat()
            anomaly["pre_active_days"] += 1
        bit = 1 << (day - observed_start).days
        coverage |= bit
        masks = users.setdefault(uid, [0] * 6)
        masks[0] |= bit
        amounts = (normal + lucky + game, normal, lucky, game, shop)
        stats = daily.setdefault(day, [0] * 6)
        stats[0] += 1
        for index, amount in enumerate(amounts, 1):
            if amount > 0:
                masks[index] |= bit
                stats[index] += 1
    source_registered_count, source_observed_user_count = len(registrations), len(users)
    # Coverage reflects successfully collected source rows, even if all rows on a day are excluded.
    # Remove the user's complete observation history, including post-registration activity.
    for uid, anomaly in anomalies.items():
        masks = users.pop(uid)
        mask = masks[0]
        anomaly.update(active_days=mask.bit_count(),
                       first_active=(observed_start + timedelta(days=(mask & -mask).bit_length() - 1)).isoformat(),
                       last_active=(observed_start + timedelta(days=mask.bit_length() - 1)).isoformat())
        for index, bits in enumerate(masks):
            while bits:
                bit = bits & -bits
                day = observed_start + timedelta(days=bit.bit_length() - 1)
                daily[day][index] -= 1
                bits ^= bit
    included_registrations = []
    for uid, timestamp, country in registrations:
        if uid in anomalies:
            anomalies[uid]["country"] = country or "未设置"
            registration_counts[timestamp.date()] -= 1
        else:
            included_registrations.append((uid, timestamp, country))
    registrations = included_registrations
    observation = Observation(observed_start, observed_end, coverage)
    result = {"schema_version": 3, "analysis": analysis, "reference": reference,
              "registered_count": len(registrations), "observed_user_count": len(users),
              "source_registered_count": source_registered_count, "source_observed_user_count": source_observed_user_count,
              "excluded_user_count": len(anomalies), "excluded_activity_rows": sum(row["active_days"] for row in anomalies.values()),
              "anomalies": [anomalies[uid] for uid in sorted(anomalies)],
              "source_manifest": paths["manifest"].name,
              "capture_start": min(value["captured_at"] for kind in ("registrations", "activity") for value in manifest[kind].values()),
              "capture_end": max(value["captured_at"] for kind in ("registrations", "activity") for value in manifest[kind].values())}
    result.update(registration_tables(registrations, users, analysis, observation))
    for unit in ("week", "month"):
        result[f"active_{unit}"], result[f"consumer_{unit}"] = period_tables(users, analysis, observation, unit)
    detail = []
    for uid, timestamp, country in registrations:
        mask = users.get(uid, [0])[0]
        row = {"uid": uid, "created_at": str(timestamp), "registered": timestamp.date().isoformat(),
               "country": country or "未设置", "active_days": mask.bit_count(),
               "first_active": (observed_start + timedelta(days=(mask & -mask).bit_length() - 1)).isoformat() if mask else None,
               "last_active": (observed_start + timedelta(days=mask.bit_length() - 1)).isoformat() if mask else None}
        for n in analysis["retention_days"]:
            target = timestamp.date() + timedelta(days=n)
            state, target_mask = observation.window(target, target + timedelta(days=1))
            row[f"D{n}"] = int(bool(mask & target_mask)) if state == "eligible" else STATE_NAMES[state]
        detail.append(row)
    result["users"] = detail
    cohort_start, cohort_end = parse_date(analysis["cohort_start"]), parse_date(analysis["cohort_end"])
    coverage_rows = []
    for day in date_range(min(cohort_start, observed_start), max(cohort_end, observed_end)):
        observed = observed_start <= day < observed_end
        stats = daily.get(day, [0] * 6)
        row = {"day": day.isoformat(), "registered": registration_counts[day] if cohort_start <= day < cohort_end else "未采集",
               "status": "有活跃记录" if day in daily else "零记录/待核实" if observed else "未采集",
               "captured_at": manifest["activity"].get(day.isoformat(), {}).get("captured_at", "未采集")}
        row["raw_registered"] = manifest["registrations"].get(day.isoformat(), {}).get("rows", "未采集")
        row["excluded_registered"] = row["raw_registered"] - row["registered"] if type(row["registered"]) is int else "未采集"
        row["raw_active"] = manifest["activity"].get(day.isoformat(), {}).get("rows", "未采集")
        row["excluded_active"] = row["raw_active"] - stats[0] if observed else "未采集"
        row.update({key: stats[index] if observed else "未采集" for index, key in enumerate(("active", "total", "normal", "lucky", "game", "shop"))})
        coverage_rows.append(row)
    result["coverage"] = coverage_rows
    return refresh_views(result)


def refresh_views(data):
    """Derive reader-facing views from memory only, including previously saved schema-2 results."""
    cfg = data["analysis"]
    start, end = parse_date(cfg["observation_start"]), parse_date(cfg["observation_end"])
    coverage = sum(1 << (parse_date(row["day"]) - start).days for row in data["coverage"]
                   if start <= parse_date(row["day"]) < end and row["status"] == "有活跃记录")
    observation = Observation(start, end, coverage)
    counts = [0] * len(STATE_GROUPS)
    for user in data["users"]:
        last = parse_date(user["last_active"]) if user["last_active"] else None
        if last is None:
            observed_from = max(start, parse_date(user["registered"]))
            group = 4 if observation.window(observed_from, end)[0] == "eligible" else 5
        else:
            distance = (end - last).days
            group = 0 if distance <= 7 else 1 if distance <= 30 else 2 if distance <= 90 else 3
            if group and observation.window(last + timedelta(days=1), end)[0] != "eligible":
                group = 5
        user["activity_state"] = STATE_GROUPS[group]
        counts[group] += 1
    bounds = [(max(start, end - timedelta(days=7)), end),
              (max(start, end - timedelta(days=30)), end - timedelta(days=7)),
              (max(start, end - timedelta(days=90)), end - timedelta(days=30)),
              (start, end - timedelta(days=90)), (None, None), (None, None)]
    data["current_states"] = [{"state": label, "count": counts[index], "share": fraction(counts[index], data["registered_count"]),
        "from": left.isoformat() if left is not None and left < right else "观察范围未覆盖" if left is not None else None,
        "until": (right - timedelta(days=1)).isoformat() if left is not None and left < right else None}
        for index, (label, (left, right)) in enumerate(zip(STATE_GROUPS, bounds))]
    assert sum(counts) == data["registered_count"]
    data["schema_version"] = 3
    return data


def load_analysis(paths, manifest, *, recompute=False):
    """No database access: use a verified aggregate once, or stream each raw checkpoint once."""
    if not recompute and manifest.get("data_sha256") and paths["data"].is_file():
        print("读取并校验本地分析快照；不查询数据库、不重复读取原始日数据。", flush=True)
        data = read_verified_json(paths["data"], manifest["data_sha256"])
        if (data.get("analysis") != manifest["identity"]["analysis"]
                or data.get("source_manifest") != paths["manifest"].name):
            raise ValueError("本地分析快照与批次配置不一致")
        if data.get("schema_version") in (2, 3):
            return refresh_views(data)
    print("从本地检查点重算；每个日期文件单次流式读取并校验，不查询数据库。", flush=True)
    return build_analysis(paths, manifest)
