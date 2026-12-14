"""Exact user, country and complete-week consumption analysis in integer coins."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
from typing import Any, Iterable

from fetch_data import FIELDS, dates, parse_date, validate_analysis


METRICS = ("total", "normal", "lucky", "game", "shop")
LABELS = ("三类消费总额", "普通礼物", "幸运礼物", "游戏", "道具")
STATUSES = ("持续消费", "观察期内首次消费", "恢复消费", "活跃但停止消费", "本周未活跃")
CONCENTRATION_FIELDS = {"top_one_percent_count", "top_one_percent_tokens", "eighty_percent_user_count"}


def spend_values(tokens: list[int]) -> list[int]:
    return [sum(tokens[:3]), *tokens[:4]]


def new_user(user_id: int, country: str) -> dict[str, Any]:
    return {"user_id": user_id, "country_code": country, "active_days": 0,
            "consume_days": [0] * 5, "tokens": [0] * 8, "first_consume": [None] * 5}


def add_record(user: dict[str, Any], tokens: list[int], day: date) -> None:
    user["active_days"] += 1
    for i, amount in enumerate(tokens):
        user["tokens"][i] += amount
    for i, amount in enumerate(spend_values(tokens)):
        if amount > 0:
            user["consume_days"][i] += 1
            if user["first_consume"][i] is None:
                user["first_consume"][i] = day.isoformat()


def stats(users: Iterable[dict[str, Any]], top_n: int) -> dict[str, Any]:
    result = {"active_count": 0, "tokens": [0] * 8, "metrics": []}
    amounts = [[] for _ in METRICS]
    for user in users:
        result["active_count"] += 1
        for i, value in enumerate(user["tokens"]):
            result["tokens"][i] += value
        for i, amount in enumerate(spend_values(user["tokens"])):
            if amount > 0:
                amounts[i].append(amount)
    for values in amounts:
        values.sort(reverse=True)
        ascending = list(reversed(values))
        count = len(values)
        total = sum(values)
        top_one_percent_count = (count + 99) // 100
        cumulative, eighty_percent_count = 0, None
        for index, amount in enumerate(values, 1):
            cumulative += amount
            if cumulative * 5 >= total * 4:
                eighty_percent_count = index
                break
        # Median uses the average of the two middle observations for even populations.
        median = None
        if count:
            median = str((Decimal(ascending[(count - 1) // 2]) + ascending[count // 2]) / 2)
        result["metrics"].append({"tokens": total, "consumers": count, "median_tokens": median,
                                  "p90_tokens": ascending[ceil(count * 0.90) - 1] if count else None,
                                  "p99_tokens": ascending[ceil(count * 0.99) - 1] if count else None,
                                  "top_tokens": sum(values[:top_n]), "top_count": min(count, top_n),
                                  "top_one_percent_count": top_one_percent_count,
                                  "top_one_percent_tokens": sum(values[:top_one_percent_count]),
                                  "eighty_percent_user_count": eighty_percent_count})
    return result


def ranked_users(group: dict[int, dict[str, Any]]) -> list[int]:
    return sorted((uid for uid, user in group.items() if sum(user["tokens"][:3]) > 0),
                  key=lambda uid: (-sum(group[uid]["tokens"][:3]), uid))


def migration(previous, current, all_users, previous_week: str, week: str):
    summaries, details = [], []
    for metric in range(5):
        prior = {uid: spend_values(user["tokens"])[metric] for uid, user in previous.items()
                 if spend_values(user["tokens"])[metric] > 0}
        now = {uid: spend_values(user["tokens"])[metric] for uid, user in current.items()
               if spend_values(user["tokens"])[metric] > 0}
        groups = {status: {"count": 0, "previous_tokens": 0, "current_tokens": 0} for status in STATUSES}
        for uid in sorted(prior.keys() | now.keys()):
            before, after = prior.get(uid, 0), now.get(uid, 0)
            if before and after:
                status = STATUSES[0]
            elif after:
                status = STATUSES[1] if all_users[uid]["first_consume"][metric] >= week else STATUSES[2]
            else:
                status = STATUSES[3] if uid in current else STATUSES[4]
            group = groups[status]
            group["count"] += 1
            group["previous_tokens"] += before
            group["current_tokens"] += after
            if metric == 0:
                details.append({"previous_week": previous_week, "week": week, "user_id": uid,
                                "country_code": all_users[uid]["country_code"], "status": status,
                                "previous_tokens": before, "current_tokens": after, "delta_tokens": after - before})
        for status, group in groups.items():
            summaries.append({"previous_week": previous_week, "week": week, "metric": metric,
                              "status": status, **group,
                              "delta_tokens": group["current_tokens"] - group["previous_tokens"]})
        if (sum(group["previous_tokens"] for group in groups.values()) != sum(prior.values())
                or sum(group["current_tokens"] for group in groups.values()) != sum(now.values())
                or len(prior) != groups[STATUSES[0]]["count"] + groups[STATUSES[3]]["count"] + groups[STATUSES[4]]["count"]
                or len(now) != groups[STATUSES[0]]["count"] + groups[STATUSES[1]]["count"] + groups[STATUSES[2]]["count"]):
            raise ValueError("消费用户迁移人数或金额未对平")
    return summaries, details


def distributions(users: dict[int, dict[str, Any]], analysis: dict[str, Any]):
    rate = Decimal(analysis["coin_tokens_per_usd"])
    edges = [Decimal(value) for value in analysis["spend_band_edges_usd"]]
    labels = ["零消费", f"0 < 金额 < {edges[0]}"]
    labels += [f"{lower} ≤ 金额 < {upper}" for lower, upper in zip(edges, edges[1:])]
    labels.append(f"金额 ≥ {edges[-1]}")
    result = []
    for metric in range(5):
        buckets = [{"metric": metric, "band": label, "count": 0, "tokens": 0} for label in labels]
        for user in users.values():
            amount = spend_values(user["tokens"])[metric]
            index = 0 if amount == 0 else bisect_right(edges, Decimal(amount) / rate) + 1
            buckets[index]["count"] += 1
            buckets[index]["tokens"] += amount
        if sum(row["count"] for row in buckets) != len(users):
            raise ValueError("消费档位人数未对平")
        result.extend(buckets)
    return result


def comparison_insights(data: dict[str, Any], previous: dict, current: dict) -> dict[str, Any]:
    """Explain one comparison using fixed cohorts and reconcile every contribution."""
    before = previous["metrics"][0]["tokens"]
    after = current["metrics"][0]["tokens"]
    original_top_before, original_top_after, original_top_count = 0, 0, 0
    exits = {"still_consuming": 0, "active_zero": 0, "inactive": 0}
    membership = {"top_retained": 0, "top_entered": 0, "top_exited": 0,
                  "high_retained": 0, "high_entered": 0, "high_exited": 0}
    for user in data["high_users"]:
        weeks = {week["week"]: week for week in user["weeks"]}
        prior, now = weeks[previous["week"]], weeks[current["week"]]
        for flag in ("top", "high"):
            membership[flag + "_retained"] += prior[flag] and now[flag]
            membership[flag + "_entered"] += not prior[flag] and now[flag]
            membership[flag + "_exited"] += prior[flag] and not now[flag]
        if prior["top"]:
            original_top_count += 1
            original_top_before += prior["tokens"]
            original_top_after += now["tokens"]
            if not now["top"]:
                state = "still_consuming" if now["tokens"] else "active_zero" if now["active"] else "inactive"
                exits[state] += 1
    if (original_top_count != previous["top_count"]
            or original_top_before != previous["metrics"][0]["top_tokens"]
            or membership["top_retained"] + membership["top_entered"] != current["top_count"]
            or membership["high_retained"] + membership["high_exited"] != previous["high_count"]
            or membership["high_retained"] + membership["high_entered"] != current["high_count"]):
        raise ValueError("固定核心用户人群与周汇总未对平")
    fixed_cohorts = [
        {"group": f"上期Top {data['meta']['top_n']}原有用户（{original_top_count}人）",
         "previous_tokens": original_top_before, "current_tokens": original_top_after,
         "delta_tokens": original_top_after - original_top_before},
        {"group": "其他所有用户", "previous_tokens": before - original_top_before,
         "current_tokens": after - original_top_after,
         "delta_tokens": (after - original_top_after) - (before - original_top_before)}]
    migration_rows = [row for row in data["migrations"] if row["week"] == current["week"] and row["metric"] == 0]
    by_status = {row["status"]: row for row in migration_rows}
    entered = by_status[STATUSES[1]]["count"] + by_status[STATUSES[2]]["count"]
    stopped = by_status[STATUSES[3]]["count"] + by_status[STATUSES[4]]["count"]
    users = [row for row in data["migration_users"] if row["week"] == current["week"]]
    country_lookup = {(row["week"], row["country_code"]): row for row in data["country_weeks"]}
    countries = []
    for country in data["countries"]:
        code = country["country_code"]
        prior = country_lookup.get((previous["week"], code))
        now = country_lookup.get((current["week"], code))
        prior_tokens = prior["metrics"][0]["tokens"] if prior else 0
        current_tokens = now["metrics"][0]["tokens"] if now else 0
        countries.append({"country_code": code, "country_name": country["country_name"],
                          "previous_tokens": prior_tokens, "current_tokens": current_tokens,
                          "delta_tokens": current_tokens - prior_tokens})
    if (sum(row["delta_tokens"] for row in users) != after - before
            or sum(row["delta_tokens"] for row in countries) != after - before
            or sum(row["delta_tokens"] for row in fixed_cohorts) != after - before
            or entered - stopped != current["metrics"][0]["consumers"] - previous["metrics"][0]["consumers"]):
        raise ValueError("变化说明中的人数或金额贡献未对平")
    return {"fixed_cohorts": fixed_cohorts, "membership": membership, "top_exits": exits,
            "entered_consumers": entered, "stopped_consumers": stopped,
            "migration": migration_rows, "users": users, "countries": countries}


def analyze(records: Iterable[tuple[date, list]], source: dict[str, Any], *,
            country_names: dict[str, str] | None = None, capture_day: date | None = None) -> dict[str, Any]:
    analysis = validate_analysis(source, check_today=False)
    start, end = parse_date(analysis["start"]), parse_date(analysis["end"])
    capture_day = capture_day or end
    names = country_names or {}
    top_n = analysis["top_n"]
    high_tokens = Decimal(analysis["high_consumer_weekly_usd"]) * Decimal(analysis["coin_tokens_per_usd"])
    users, weekly_users, daily = {}, defaultdict(dict), {}
    countries, country_weeks = defaultdict(dict), defaultdict(dict)
    previous_key = None
    null_country_rows = 0
    for day, row in records:
        if not start <= day < end:
            raise ValueError("源记录超出配置的日期范围")
        uid, country, *tokens = row
        key = (day, uid)
        if previous_key is not None and key <= previous_key:
            raise ValueError("记录必须按日期、用户 ID 递增且不能重复")
        previous_key = key
        if len(tokens) != 8 or any(type(value) is not int or value < 0 for value in tokens):
            raise ValueError("消费及返奖必须是八个非负整数金币字段")
        if uid not in users:
            users[uid] = new_user(uid, country)
        if users[uid]["country_code"] != country:
            raise ValueError(f"用户 {uid} 的 country_code 跨日变化，请核对冗余国家字段后重采")
        add_record(users[uid], tokens, day)
        null_country_rows += not bool(country)
        week = (day - timedelta(days=day.weekday())).isoformat()
        group = weekly_users[week]
        if uid not in group:
            group[uid] = new_user(uid, country)
        add_record(group[uid], tokens, day)
        country_group = countries[country]
        country_group[uid] = users[uid]
        country_weeks[(week, country)][uid] = group[uid]
        if day not in daily:
            daily[day] = {"rows": 0, "tokens": [0] * 8, "consumers": [0] * 5}
        current = daily[day]
        current["rows"] += 1
        for i, value in enumerate(tokens):
            current["tokens"][i] += value
        for i, value in enumerate(spend_values(tokens)):
            current["consumers"][i] += value > 0

    totals = stats(users.values(), top_n)
    day_rows = []
    for day in dates(analysis):
        raw = daily.get(day, {"rows": 0, "tokens": [0] * 8, "consumers": [0] * 5})
        status = "未结束日" if day >= capture_day else "完整日" if raw["rows"] else "无记录，待核实"
        day_rows.append({"day": day.isoformat(), "status": status, "active_count": raw["rows"],
                         "tokens": raw["tokens"], "consumers": raw["consumers"]})

    weeks, full_weeks, top_sets, high_sets, rank_maps = [], [], [], [], {}
    week_date = start - timedelta(days=start.weekday())
    previous_full = None
    while week_date < end:
        week = week_date.isoformat()
        next_week = week_date + timedelta(days=7)
        observed_days = sum(day in daily for day in (week_date + timedelta(days=i) for i in range(7)))
        complete = start <= week_date and next_week <= end and next_week <= capture_day and observed_days == 7
        group = weekly_users.get(week, {})
        result = {"week": week, "end": next_week.isoformat(), "complete": complete,
                  "observed_days": observed_days, **stats(group.values(), top_n)}
        ranking = ranked_users(group)
        top = set(ranking[:top_n])
        high = {uid for uid in ranking if sum(group[uid]["tokens"][:3]) >= high_tokens}
        result.update({"top_count": len(top), "high_count": len(high), "previous_week": None,
                       "top_overlap": None, "top_previous_count": None, "high_overlap": None,
                       "high_previous_count": None, "high_tokens": sum(sum(group[uid]["tokens"][:3]) for uid in high)})
        if complete:
            if previous_full and parse_date(previous_full) + timedelta(days=7) == week_date:
                result.update({"previous_week": previous_full, "top_overlap": len(top & top_sets[-1]),
                               "top_previous_count": len(top_sets[-1]), "high_overlap": len(high & high_sets[-1]),
                               "high_previous_count": len(high_sets[-1])})
            full_weeks.append(week)
            top_sets.append(top)
            high_sets.append(high)
            rank_maps[week] = {uid: rank for rank, uid in enumerate(ranking, 1)}
            previous_full = week
        weeks.append(result)
        week_date = next_week

    migrations, migration_users = [], []
    for previous, current in zip(full_weeks, full_weeks[1:]):
        if parse_date(previous) + timedelta(days=7) != parse_date(current):
            continue
        summary, details = migration(weekly_users[previous], weekly_users[current], users, previous, current)
        migrations.extend(summary)
        migration_users.extend(details)

    high_users = []
    cohort = set().union(*top_sets, *high_sets) if full_weeks else set()
    for uid in sorted(cohort, key=lambda value: (-sum(users[value]["tokens"][:3]), value)):
        row = {"user_id": uid, "country_code": users[uid]["country_code"], "weeks": [],
               "top_weeks": 0, "high_weeks": 0, "max_top_streak": 0, "max_high_streak": 0}
        top_streak, high_streak, previous = 0, 0, None
        for week, top, high in zip(full_weeks, top_sets, high_sets):
            user = weekly_users[week].get(uid)
            adjacent = previous is None or parse_date(previous) + timedelta(days=7) == parse_date(week)
            top_streak = top_streak + 1 if adjacent and uid in top else int(uid in top)
            high_streak = high_streak + 1 if adjacent and uid in high else int(uid in high)
            row["top_weeks"] += uid in top
            row["high_weeks"] += uid in high
            row["max_top_streak"] = max(row["max_top_streak"], top_streak)
            row["max_high_streak"] = max(row["max_high_streak"], high_streak)
            row["weeks"].append({"week": week, "tokens": sum(user["tokens"][:3]) if user else 0,
                                 "rank": rank_maps[week].get(uid), "active": user is not None,
                                 "top": uid in top, "high": uid in high})
            previous = week
        high_users.append(row)

    country_rows = [{"country_code": code, "country_name": names.get(code, code or "未知国家"),
                     **stats(group.values(), top_n)} for code, group in sorted(countries.items())]
    country_week_rows = [{"week": week, "country_code": code, "country_name": names.get(code, code or "未知国家"),
                          **stats(group.values(), top_n)} for (week, code), group in sorted(country_weeks.items())]
    if (sum(row["active_count"] for row in country_rows) != totals["active_count"]
            or any(sum(row["metrics"][i]["consumers"] for row in country_rows) != totals["metrics"][i]["consumers"]
                   for i in range(5))):
        raise ValueError("国家活跃人数或消费人数与总体未对平")
    bands = distributions(users, analysis)
    for collection in (day_rows, weeks, country_rows):
        if any(sum(row["tokens"][i] for row in collection) != totals["tokens"][i] for i in range(8)):
            raise ValueError("每日、每周或国家金额与总体金额未对平")
    for metric in range(5):
        if sum(row["tokens"] for row in bands if row["metric"] == metric) != totals["metrics"][metric]["tokens"]:
            raise ValueError("消费分档金额未对平")
    return {"schema_version": 2, "meta": analysis, "capture_day": capture_day.isoformat(),
            "source": {"rows": sum(row["active_count"] for row in day_rows), "fields": list(FIELDS),
                       "missing_days": [row["day"] for row in day_rows if row["status"] == "无记录，待核实"],
                       "unknown_country_rows": null_country_rows},
            "totals": totals, "daily": day_rows, "weekly": weeks, "full_weeks": full_weeks,
            "users": [users[uid] for uid in sorted(users, key=lambda value: (-sum(users[value]["tokens"][:3]), value))],
            "bands": bands, "countries": country_rows, "country_weeks": country_week_rows,
            "high_users": high_users, "migrations": migrations, "migration_users": migration_users,
            "core": {"top_union": len(set().union(*top_sets)) if top_sets else 0,
                     "top_intersection": len(set.intersection(*top_sets)) if top_sets else 0,
                     "full_week_count": len(full_weeks)}}
