"""Read-only user and daily activity collection with atomic checkpoints."""
from __future__ import annotations
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent
COIN_FIELDS = ("consume_luxurious", "consume_lucky", "consume_game", "consume_shop")
REGISTER_SQL = """SELECT id, create_time, country_code
FROM sano_user
WHERE create_time >= %s AND create_time < %s
ORDER BY id"""
ACTIVE_SQL = "SELECT user_id, " + ", ".join(COIN_FIELDS) + """
FROM sano_user_active
WHERE day_int = %s
ORDER BY user_id"""
COUNTRY_SQL = "SELECT country_code_small, country_name_remark FROM sano_config_country"
AUDIT_SQL = "SELECT COUNT(*) AS missing_create_time FROM sano_user WHERE create_time IS NULL"


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON 根节点必须是对象：{path}")
    return value


def read_verified_json(path: Path, expected: str) -> dict[str, Any]:
    """Read an immutable local snapshot once and verify the exact bytes being decoded."""
    raw = path.read_bytes()
    if not expected or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"本地JSON哈希校验失败：{path.name}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("本地JSON根节点必须是对象")
    return value


def parse_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("日期必须是 YYYY-MM-DD")
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError("日期必须是补零的 YYYY-MM-DD")
    return result


def business_today(analysis: dict[str, Any]) -> date:
    offset = analysis.get("day_timezone", "+08:00")
    sign = 1 if offset[0] == "+" else -1
    minutes = sign * (int(offset[1:3]) * 60 + int(offset[4:6]))
    return datetime.now(timezone(timedelta(minutes=minutes))).date()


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
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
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


def is_retryable(error: Exception) -> bool:
    import pymysql
    return (isinstance(error, (TimeoutError, ConnectionError, OSError))
            or isinstance(error, pymysql.err.OperationalError) and error.args[0] in {1040, 1205, 2003, 2006, 2013})


class MySQLReader:
    def __init__(self, config: dict[str, Any], sql_path: Path):
        self.config, self.sql_path, self.connection = config, sql_path, None

    def query(self, sql: str, parameters: tuple = ()) -> Iterator[dict[str, Any]]:
        # Restrict the reader to the reviewed statements in this module.
        if sql not in {REGISTER_SQL, ACTIVE_SQL, COUNTRY_SQL, AUDIT_SQL}:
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


def validate_analysis(source: dict[str, Any], *, check_today=True) -> dict[str, Any]:
    analysis = dict(source)
    allowed = {"cohort_start", "cohort_end", "observation_start", "observation_end", "day_timezone",
               "retention_days", "weekly_offsets", "monthly_offsets", "include_country_names"}
    if set(analysis) - allowed:
        raise ValueError(f"未知配置项：{', '.join(sorted(set(analysis) - allowed))}")
    cohort_start, cohort_end = parse_date(analysis.get("cohort_start")), parse_date(analysis.get("cohort_end"))
    observed_start = parse_date(analysis.get("observation_start"))
    observed_end = parse_date(analysis.get("observation_end"))
    if cohort_start >= cohort_end or observed_start >= observed_end:
        raise ValueError("注册范围和观察范围的 start 必须早于 end，end 均不包含")
    if cohort_end > observed_end:
        raise ValueError("注册范围不能晚于观察截止日")
    zone = analysis.setdefault("day_timezone", "+08:00")
    if not isinstance(zone, str) or not re.fullmatch(r"[+-](?:0\d|1[0-3]):[0-5]\d|[+-]14:00", zone):
        raise ValueError("day_timezone 必须是固定偏移，例如 +08:00")
    for key, default, maximum in (("retention_days", [1, 3, 7, 14, 30, 60, 90], 3650),
                                   ("weekly_offsets", [1, 2, 4, 8, 12], 520),
                                   ("monthly_offsets", [1, 2, 3, 6], 120)):
        values = analysis.setdefault(key, default)
        if (not isinstance(values, list) or not values
                or any(type(value) is not int or not 1 <= value <= maximum for value in values)
                or values != sorted(set(values))):
            raise ValueError(f"{key} 必须是严格递增的正整数数组，最大 {maximum}")
    if type(analysis.setdefault("include_country_names", True)) is not bool:
        raise ValueError("include_country_names 必须是布尔值")
    if check_today and observed_end > business_today(analysis):
        raise ValueError("留存仅使用已结束自然日，observation_end 不能晚于今天")
    return analysis


def load_config(mysql_path: Path, analysis_path: Path) -> dict[str, Any]:
    mysql = read_json(mysql_path)
    for name in ("host", "database", "username", "password"):
        if not isinstance(mysql.get(name), str) or not mysql[name].strip():
            raise ValueError(f"MySQL {name} 必须填写")
    if mysql["host"] == "your-mysql-host" or mysql["username"] == "readonly_user":
        raise ValueError("请填写真实的 MySQL 只读连接")
    for name, default, maximum in (("port", 3306, 65535), ("connect_timeout_seconds", 15, 3600),
                                   ("read_timeout_seconds", 300, 3600)):
        value = mysql.setdefault(name, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"MySQL {name} 必须在 1 至 {maximum} 之间")
    return {"mysql": mysql, "analysis": validate_analysis(read_json(analysis_path))}


def date_range(start: date, end: date) -> Iterator[date]:
    while start < end:
        yield start
        start += timedelta(days=1)


def job_dates(analysis, kind):
    prefix = "cohort" if kind == "registrations" else "observation"
    return date_range(parse_date(analysis[prefix + "_start"]), parse_date(analysis[prefix + "_end"]))


def identity(config):
    mysql = config["mysql"]
    return {"schema_version": 1, "host": mysql["host"], "port": mysql.get("port", 3306),
            "database": mysql["database"], "analysis": config["analysis"]}


def output_paths(tag: str, root: Path = ROOT):
    return {"manifest": root / f"user-retention-manifest-{tag}.json",
            "reference": root / f"user-retention-reference-{tag}.json",
            "data": root / f"user-retention-{tag}.json",
            "report": root / f"用户留存分析-{tag}.xlsx",
            "sql": root / f"user-retention-sql-{tag}.sql",
            "parts": root / f".user-retention-{tag}.parts",
            "lock": root / f".user-retention-{tag}.lock"}


def paths_from_manifest(path: Path):
    path = path.resolve()
    match = re.fullmatch(r"user-retention-manifest-(\d{8}-\d{6}-\d{6})\.json", path.name)
    if not match:
        raise ValueError("请指定 user-retention-manifest-批次.json")
    return output_paths(match[1], path.parent)


def find_resume_paths(config, root=ROOT):
    matches = [paths_from_manifest(path) for path in root.glob("user-retention-manifest-*.json")
               if (manifest := read_json(path)).get("identity") == identity(config)
               and manifest.get("stage") != "report_complete"]
    if len(matches) != 1:
        raise ValueError(f"相同配置的未完成批次有 {len(matches)} 个，请用 --resume-manifest 指定")
    return matches[0]


def registration_time(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        result = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        if result.strftime("%Y-%m-%d %H:%M:%S") == value:
            return result
    raise ValueError("注册时间必须是有效的 create_time")


def validate_record(kind, values, day):
    length = 3 if kind == "registrations" else 5
    if not isinstance(values, list) or len(values) != length or type(values[0]) is not int or values[0] <= 0:
        raise ValueError(f"{day} 用户记录格式无效")
    if kind == "registrations":
        if not isinstance(values[2], str) or registration_time(values[1]).date() != day:
            raise ValueError(f"{day} 注册日期或国家格式无效")
    elif any(type(value) is not int or value < 0 for value in values[1:]):
        raise ValueError(f"{day} 消费必须是非负整数金币")


def normalized_row(kind, row, day):
    if kind == "registrations":
        country = row.get("country_code")
        if country is not None and not isinstance(country, str):
            raise ValueError("country_code 必须是文本")
        values = [row.get("id"), registration_time(row.get("create_time")).strftime("%Y-%m-%d %H:%M:%S"),
                  (country or "").strip().upper()]
    else:
        values = [row.get("user_id")]
        for name in COIN_FIELDS:
            value = row.get(name)
            if value is None:
                value = 0
            if (isinstance(value, bool) or not isinstance(value, (int, Decimal))
                    or value < 0 or Decimal(value) != Decimal(value).to_integral_value()):
                raise ValueError(f"{name} 必须是非负整数或 NULL")
            values.append(int(value))
    validate_record(kind, values, day)
    return values


def collect_day(reader, kind, day, destination):
    sql = REGISTER_SQL if kind == "registrations" else ACTIVE_SQL
    parameters = (day, day + timedelta(days=1)) if kind == "registrations" else (int(day.strftime("%Y%m%d")),)
    descriptor, name = tempfile.mkstemp(prefix=f".{day:%Y%m%d}-", suffix=".part", dir=destination.parent)
    temporary = Path(name)
    count, previous = 0, 0
    totals = [0] * (4 if kind == "activity" else 0)
    checksum = hashlib.sha256()
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            for row in reader.query(sql, parameters):
                values = normalized_row(kind, row, day)
                if values[0] <= previous:
                    raise ValueError("用户ID重复或未按ID递增")
                previous = values[0]
                count += 1
                if kind == "activity":
                    totals = [a + b for a, b in zip(totals, values[1:])]
                line = json.dumps(values, ensure_ascii=False, separators=(",", ":")) + "\n"
                handle.write(line)
                checksum.update(line.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(destination)
        return {"sha256": checksum.hexdigest(), "rows": count, "totals": totals,
                "captured_at": datetime.now().isoformat(timespec="seconds")}
    finally:
        temporary.unlink(missing_ok=True)


def checkpoint_records(paths, manifest, kind):
    analysis = validate_analysis(manifest["identity"]["analysis"], check_today=False)
    if set(manifest[kind]) != {day.isoformat() for day in job_dates(analysis, kind)}:
        raise ValueError(f"{kind} 日期检查点未全部完成")
    for day in job_dates(analysis, kind):
        metadata = manifest[kind][day.isoformat()]
        path = paths["parts"] / kind / f"{day:%Y%m%d}.jsonl"
        if not path.is_file():
            raise ValueError(f"{kind} {day} 检查点缺失")
        count, previous = 0, 0
        totals = [0] * (4 if kind == "activity" else 0)
        checksum = hashlib.sha256()
        with path.open("rb") as handle:
            for line in handle:
                checksum.update(line)
                values = json.loads(line)
                validate_record(kind, values, day)
                if values[0] <= previous:
                    raise ValueError("检查点ID顺序或去重校验失败")
                count += 1
                previous = values[0]
                if kind == "activity":
                    totals = [a + b for a, b in zip(totals, values[1:])]
                yield day, values
        if checksum.hexdigest() != metadata["sha256"]:
            raise ValueError(f"{kind} {day} 检查点哈希不匹配")
        if count != metadata["rows"] or totals != metadata["totals"]:
            raise ValueError("检查点记录数或金额不一致")


def fetch_reference(reader, include_names):
    rows = list(reader.query(AUDIT_SQL))
    if len(rows) != 1 or type(rows[0].get("missing_create_time")) is not int:
        raise ValueError("注册时间缺失计数无效")
    countries = {}
    if include_names:
        for row in reader.query(COUNTRY_SQL):
            code = str(row["country_code_small"] or "").strip().upper()
            if code:
                countries[code] = str(row["country_name_remark"] or code)
    return {"countries": countries, "missing_create_time": rows[0]["missing_create_time"],
            "captured_at": datetime.now().isoformat(timespec="seconds")}


def collect(config, paths, *, resume=False, reader=None):
    if resume:
        manifest = read_json(paths["manifest"])
        if manifest.get("identity") != identity(config) or manifest.get("stage") == "report_complete":
            raise ValueError("续跑配置不一致或批次已完成")
    else:
        if any(path.exists() for key, path in paths.items() if key != "lock"):
            raise ValueError("批次已存在，拒绝覆盖")
        for kind in ("registrations", "activity"):
            (paths["parts"] / kind).mkdir(parents=True)
        manifest = {"identity": identity(config), "stage": "in_progress", "registrations": {}, "activity": {}}
        save_json(paths["manifest"], manifest)
    if manifest["stage"] == "json_complete":
        # load_analysis verifies and decodes this snapshot in one read, after collection.
        return manifest
    complete = bool(manifest.get("reference_sha256")) and all(
        set(manifest[kind]) == {day.isoformat() for day in job_dates(config["analysis"], kind)}
        for kind in ("registrations", "activity"))
    if complete:
        print("采集已完成，后续仅使用本地文件，不连接数据库。", flush=True)
        return manifest
    database = reader or MySQLReader(config["mysql"], paths["sql"])
    try:
        if not manifest.get("reference_sha256"):
            for attempt in range(3):
                try:
                    reference = fetch_reference(database, config["analysis"]["include_country_names"])
                    break
                except Exception as error:
                    database.close()
                    if not is_retryable(error) or attempt == 2:
                        raise
                    time.sleep(attempt + 1)
            save_json(paths["reference"], reference)
            manifest["reference_sha256"] = digest(paths["reference"])
            save_json(paths["manifest"], manifest)
        if digest(paths["reference"]) != manifest["reference_sha256"]:
            raise ValueError("参考快照校验失败")
        for kind in ("registrations", "activity"):
            for day in job_dates(config["analysis"], kind):
                path = paths["parts"] / kind / f"{day:%Y%m%d}.jsonl"
                saved = manifest[kind].get(day.isoformat())
                if saved:
                    if not path.is_file():
                        raise ValueError(f"{kind} {day} 检查点缺失")
                    # The analysis iterator validates hash, rows and amounts in one streaming pass.
                    continue
                for attempt in range(3):
                    try:
                        metadata = collect_day(database, kind, day, path)
                        break
                    except Exception as error:
                        database.close()
                        if not is_retryable(error) or attempt == 2:
                            raise
                        print(f"{kind} {day} 重试当前日期（{attempt + 2}/3）", flush=True)
                        time.sleep(attempt + 1)
                manifest[kind][day.isoformat()] = metadata
                save_json(paths["manifest"], manifest)
                print(f"{kind} {day}：{metadata['rows']:,} 条", flush=True)
        return manifest
    finally:
        if reader is None:
            database.close()
