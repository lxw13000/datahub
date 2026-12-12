"""Read-only MySQL collection with atomic daily checkpoints."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator


ROOT = Path(__file__).resolve().parent
FIELDS = ("consume_luxurious", "consume_lucky", "consume_game", "consume_shop",
          "consume_lucky_return", "consume_game_return", "jackpot_lucky_send", "jackpot_game_send")
DAY_SQL = "SELECT user_id, country_code, " + ", ".join(FIELDS) + """
FROM sano_user_active
WHERE day_int = %s
ORDER BY user_id
"""
COUNTRY_SQL = "SELECT country_code_small, country_name_remark FROM sano_config_country"


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON 根节点必须是对象：{path}")
    return value


def parse_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("日期必须是 YYYY-MM-DD")
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError("日期必须是补零的 YYYY-MM-DD")
    return result


def decimal_value(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{name} 请使用十进制字符串")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{name} 不是有效数字") from error
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{name} 必须大于零")
    return number


def business_today(analysis: dict[str, Any]) -> date:
    offset = analysis.get("day_timezone", "+08:00")
    sign = 1 if offset[0] == "+" else -1
    minutes = sign * (int(offset[1:3]) * 60 + int(offset[4:6]))
    return datetime.now(timezone(timedelta(minutes=minutes))).date()


def validate_analysis(source: dict[str, Any], *, check_today: bool = True) -> dict[str, Any]:
    analysis = dict(source)
    allowed = {"start", "end", "day_timezone", "coin_tokens_per_usd", "high_consumer_weekly_usd",
               "top_n", "spend_band_edges_usd", "allow_open_day", "include_country_names"}
    if set(analysis) - allowed:
        raise ValueError(f"未知分析配置项：{', '.join(sorted(set(analysis) - allowed))}")
    start, end = parse_date(analysis.get("start")), parse_date(analysis.get("end"))
    if start >= end:
        raise ValueError("start 必须早于 end，start 包含、end 不包含")
    zone = analysis.setdefault("day_timezone", "+08:00")
    if not isinstance(zone, str) or not re.fullmatch(r"[+-](?:0\d|1[0-3]):[0-5]\d|[+-]14:00", zone):
        raise ValueError("day_timezone 必须是固定偏移，例如 +08:00")
    for name, default in (("coin_tokens_per_usd", "10000"), ("high_consumer_weekly_usd", "100")):
        analysis[name] = str(decimal_value(analysis.get(name, default), name))
    top_n = analysis.setdefault("top_n", 50)
    if type(top_n) is not int or not 1 <= top_n <= 10000:
        raise ValueError("top_n 必须为 1 至 10000 的整数")
    edges = analysis.setdefault("spend_band_edges_usd", ["1", "5", "10", "50", "100", "500", "1000", "5000"])
    if not isinstance(edges, list) or not edges:
        raise ValueError("spend_band_edges_usd 必须是非空数组")
    numbers = [decimal_value(edge, "消费档位") for edge in edges]
    if numbers != sorted(set(numbers)):
        raise ValueError("消费档位边界必须严格递增")
    analysis["spend_band_edges_usd"] = [str(number) for number in numbers]
    for name, default in (("allow_open_day", False), ("include_country_names", True)):
        if type(analysis.setdefault(name, default)) is not bool:
            raise ValueError(f"{name} 必须是布尔值")
    if check_today:
        today = business_today(analysis)
        limit = today + timedelta(days=1) if analysis["allow_open_day"] else today
        if end > limit:
            raise ValueError("默认仅允许已结束自然日。需要当天数据时设置 allow_open_day=true，仍不能查询未来日")
    return analysis


def load_config(mysql_path: Path, analysis_path: Path) -> dict[str, Any]:
    mysql = read_json(mysql_path)
    for name in ("host", "database", "username", "password"):
        if not isinstance(mysql.get(name), str) or not mysql[name].strip():
            raise ValueError(f"MySQL {name} 必须填写")
    if mysql["host"] == "your-mysql-host" or mysql["username"] == "readonly_user":
        raise ValueError("请填写真实的 MySQL 只读连接配置")
    for name, default, maximum in (("port", 3306, 65535), ("connect_timeout_seconds", 15, 3600),
                                   ("read_timeout_seconds", 300, 3600)):
        value = mysql.setdefault(name, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"MySQL {name} 必须在 1 至 {maximum} 之间")
    return {"mysql": mysql, "analysis": validate_analysis(read_json(analysis_path))}


def dates(analysis: dict[str, Any]) -> Iterator[date]:
    day = parse_date(analysis["start"])
    while day < parse_date(analysis["end"]):
        yield day
        day += timedelta(days=1)


def identity(config: dict[str, Any]) -> dict[str, Any]:
    mysql = config["mysql"]
    return {"schema_version": 1, "host": mysql["host"], "port": mysql.get("port", 3306),
            "database": mysql["database"], "analysis": config["analysis"]}


def output_paths(tag: str, root: Path = ROOT) -> dict[str, Path]:
    return {"manifest": root / f"consumer-analysis-manifest-{tag}.json",
            "dictionary": root / f"consumer-analysis-countries-{tag}.json",
            "data": root / f"consumer-analysis-{tag}.json",
            "report": root / f"消费者分析-{tag}.xlsx",
            "sql": root / f"consumer-analysis-sql-{tag}.sql",
            "parts": root / f".consumer-analysis-{tag}.parts",
            "lock": root / f".consumer-analysis-{tag}.lock"}


def paths_from_manifest(path: Path) -> dict[str, Path]:
    path = path.resolve()
    match = re.fullmatch(r"consumer-analysis-manifest-(\d{8}-\d{6}-\d{6})\.json", path.name)
    if not match:
        raise ValueError("请指定 consumer-analysis-manifest-批次.json")
    return output_paths(match[1], path.parent)


def find_resume_paths(config: dict[str, Any], root: Path = ROOT) -> dict[str, Path]:
    matches = []
    for path in root.glob("consumer-analysis-manifest-*.json"):
        manifest = read_json(path)
        if manifest.get("identity") == identity(config) and manifest.get("stage") != "report_complete":
            matches.append(paths_from_manifest(path))
    if len(matches) != 1:
        raise ValueError(f"相同配置的未完成批次为 {len(matches)} 个，请用 --resume-manifest 指定")
    return matches[0]


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def save_json(path: Path, value: dict[str, Any]) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def batch_lock(path: Path):
    """OS locks are released after a crash, including when the lock file remains."""
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("该批次正在由另一个进程处理") from error
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class MySQLReader:
    def __init__(self, config: dict[str, Any], sql_path: Path):
        self.config, self.sql_path, self.connection = config, sql_path, None

    def query(self, sql: str, parameters: tuple = ()) -> Iterator[dict[str, Any]]:
        # Restrict the reader to the two reviewed statements in this module.
        if sql not in {DAY_SQL, COUNTRY_SQL}:
            raise ValueError("只允许执行本工具固定的只读 SELECT")
        import pymysql
        if self.connection is None:
            config = self.config
            self.connection = pymysql.connect(
                host=config["host"], port=config.get("port", 3306), user=config["username"],
                password=config["password"], database=config["database"], charset="utf8mb4",
                autocommit=True, cursorclass=pymysql.cursors.SSDictCursor,
                connect_timeout=config.get("connect_timeout_seconds", 15),
                read_timeout=config.get("read_timeout_seconds", 300))
        with self.connection.cursor() as cursor:
            with self.sql_path.open("a", encoding="utf-8") as handle:
                handle.write(f"-- {datetime.now().isoformat(timespec='seconds')}\n")
                handle.write(cursor.mogrify(sql, parameters).strip() + ";\n\n")
            cursor.execute(sql, parameters)
            yield from cursor

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None


def is_retryable(error: Exception) -> bool:
    import pymysql
    return (isinstance(error, (TimeoutError, ConnectionError, OSError))
            or isinstance(error, pymysql.err.OperationalError) and error.args[0] in {1040, 1205, 2003, 2006, 2013})


def normalized_row(row: dict[str, Any]) -> tuple[list, int]:
    user_id = row.get("user_id")
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("日表存在无效 user_id")
    country = row.get("country_code")
    if country is not None and not isinstance(country, str):
        raise ValueError("日表 country_code 必须是文本")
    values, null_count = [], 0
    for field in FIELDS:
        value = row.get(field)
        null_count += value is None
        if value is None:
            value = 0
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
            raise ValueError(f"{user_id} 的 {field} 必须是整数金币或 NULL")
        if value < 0 or Decimal(value) != Decimal(value).to_integral_value():
            raise ValueError(f"{user_id} 的 {field} 包含负数或非整数")
        values.append(int(value))
    return [user_id, (country or "").strip().upper(), *values], null_count


def collect_day(reader, day: date, destination: Path) -> dict[str, Any]:
    descriptor, name = tempfile.mkstemp(prefix=f".{day:%Y%m%d}-", suffix=".part", dir=destination.parent)
    temporary = Path(name)
    count, previous, null_count = 0, 0, 0
    totals = [0] * len(FIELDS)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for row in reader.query(DAY_SQL, (int(day.strftime("%Y%m%d")),)):
                values, nulls = normalized_row(row)
                if values[0] <= previous:
                    raise ValueError("日表用户 ID 重复或未按主键递增")
                previous = values[0]
                totals = [a + b for a, b in zip(totals, values[2:])]
                null_count += nulls
                count += 1
                handle.write(json.dumps(values, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(destination)
        return {"sha256": digest(destination), "rows": count, "totals": totals, "null_values": null_count,
                "captured_at": datetime.now().isoformat(timespec="seconds")}
    finally:
        temporary.unlink(missing_ok=True)


def checkpoint_records(paths: dict[str, Path], manifest: dict[str, Any]) -> Iterator[tuple[date, list]]:
    analysis = validate_analysis(manifest["identity"]["analysis"], check_today=False)
    expected = {day.isoformat() for day in dates(analysis)}
    if set(manifest.get("days", {})) != expected:
        raise ValueError("日期检查点未全部完成或包含范围外日期")
    for day in dates(analysis):
        metadata = manifest["days"][day.isoformat()]
        path = paths["parts"] / f"{day:%Y%m%d}.jsonl"
        if not path.is_file() or digest(path) != metadata.get("sha256"):
            raise ValueError(f"{day} 检查点缺失或哈希不匹配")
        count, previous, totals = 0, 0, [0] * len(FIELDS)
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                values = json.loads(line)
                if (not isinstance(values, list) or len(values) != 10 or type(values[0]) is not int
                        or values[0] <= previous or not isinstance(values[1], str)
                        or any(type(value) is not int or value < 0 for value in values[2:])):
                    raise ValueError(f"{day} 检查点内容无效")
                count += 1
                previous = values[0]
                totals = [a + b for a, b in zip(totals, values[2:])]
                yield day, values
        if count != metadata.get("rows") or totals != metadata.get("totals"):
            raise ValueError(f"{day} 检查点记录数或金额不一致")


def collect(config: dict[str, Any], paths: dict[str, Path], *, resume: bool = False, reader=None) -> dict[str, Any]:
    if resume:
        manifest = read_json(paths["manifest"])
        if manifest.get("identity") != identity(config) or manifest.get("stage") == "report_complete":
            raise ValueError("续跑配置不一致或批次已经完成")
    else:
        if any(path.exists() for key, path in paths.items() if key != "lock"):
            raise ValueError("批次文件已存在，拒绝覆盖")
        paths["parts"].mkdir(parents=True)
        manifest = {"identity": identity(config), "stage": "in_progress", "days": {},
                    "capture_day": business_today(config["analysis"]).isoformat(),
                    "started_at": datetime.now().isoformat(timespec="seconds")}
        save_json(paths["manifest"], manifest)
    if manifest["stage"] == "json_complete":
        if digest(paths["data"]) != manifest.get("data_sha256"):
            raise ValueError("聚合 JSON 校验失败")
        return manifest
    database = reader or MySQLReader(config["mysql"], paths["sql"])
    try:
        if not manifest.get("dictionary_sha256"):
            countries = {}
            if config["analysis"]["include_country_names"]:
                for attempt in range(3):
                    try:
                        countries = {}
                        for row in database.query(COUNTRY_SQL):
                            code = str(row["country_code_small"] or "").strip().upper()
                            if code:
                                countries[code] = str(row["country_name_remark"] or code)
                        break
                    except Exception as error:
                        database.close()
                        if not is_retryable(error) or attempt == 2:
                            raise
                        time.sleep(attempt + 1)
            save_json(paths["dictionary"], {"countries": countries})
            manifest["dictionary_sha256"] = digest(paths["dictionary"])
            save_json(paths["manifest"], manifest)
        if digest(paths["dictionary"]) != manifest["dictionary_sha256"]:
            raise ValueError("国家字典快照校验失败")
        for day in dates(config["analysis"]):
            path = paths["parts"] / f"{day:%Y%m%d}.jsonl"
            saved = manifest["days"].get(day.isoformat())
            if saved:
                if not path.is_file() or digest(path) != saved["sha256"]:
                    raise ValueError(f"{day} 检查点缺失或哈希不匹配")
                print(f"跳过已完成日期 {day}：{saved['rows']:,} 条", flush=True)
                continue
            for attempt in range(3):
                try:
                    metadata = collect_day(database, day, path)
                    break
                except Exception as error:
                    database.close()
                    if not is_retryable(error) or attempt == 2:
                        raise
                    print(f"{day} 连接中断，重试当前日期（{attempt + 2}/3）", flush=True)
                    time.sleep(attempt + 1)
            manifest["days"][day.isoformat()] = metadata
            save_json(paths["manifest"], manifest)
            print(f"采集 {day}：{metadata['rows']:,} 条", flush=True)
        return manifest
    finally:
        if reader is None:
            database.close()
