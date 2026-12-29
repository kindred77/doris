"""Summarize matched samples only. No database connection or running service required."""

import argparse
import collections
import csv
import hashlib
import json
import re
import statistics as st

from prepare import BASE, REPO

SOURCE = REPO.parent / "yihudb/test/queries_full"
FIELDS = [
    "id",
    "run",
    "family",
    "status",
    "reason",
    "result_rows",
    "doris_ms",
    "duck_ms",
    "doris_over_duck",
    "doris_server_ms",
    "duck_timer_ms",
    "doris_parse_ms",
    "doris_plan_ms",
    "doris_optimize_ms",
    "doris_schedule_ms",
    "doris_scan_rows",
    "doris_peak_bytes",
    "doris_spill_writes",
    "duck_temp_created",
    "doris_cpu_ms",
    "duck_cpu_ms",
    "doris_min_ms",
    "doris_max_ms",
    "duck_min_ms",
    "duck_max_ms",
    "doris_audited",
    "doris_cache_hits",
]


def families():
    mapping = {}
    for name, lo, hi in re.findall(
        r"^\| (F\d+ [^|]+?) *\| (\d+)–(\d+)", (SOURCE / "README.md").read_text(), re.MULTILINE
    ):
        for n in range(int(lo), int(hi) + 1):
            mapping[f"Q{n}"] = name
    return mapping


def grade(record, audit, counts):
    samples = record["samples"]
    keys = [s["query_id"] for s in samples if "query_id" in s]
    evidence = [audit[k] for k in keys if k in audit]
    row = {
        "id": record["id"],
        "status": record["status"],
        "reason": "",
        "doris_audited": len(evidence),
        "doris_cache_hits": sum(e["HitSqlCache"] == "true" for e in evidence),
    }
    if row["status"] != "ok":
        row["reason"] = " | ".join(
            s["engine"] + " " + s.get("error", s.get("difference", ""))
            for s in samples
            if "error" in s or "difference" in s
        )
        row["reason"] = " ".join(row["reason"].split())[:450]
        return row
    d, u = ([s for s in samples if not s["warm"] and s["engine"] == engine] for engine in "DU")
    if (
        len(samples) != 10
        or len(d) != 4
        or len(u) != 4
        or len(keys) != 5
        or len(evidence) != 5
        or any(counts[k] != 1 or audit[k]["QueryId"] != k for k in keys)
        or any(e["HitSqlCache"] != "false" or e["State"] not in ("EOF", "OK") for e in evidence)
        or any(s["rows"] != samples[0]["rows"] or s["ms"] <= 0 or s["swap"] for s in samples)
    ):
        row.update(status="excluded", reason="Missing or invalid sample, audit or cache evidence")
        return row
    a = [audit[s["query_id"]] for s in d]

    def metric(values):
        values = [float(v) for v in values if v not in (None, "", "-1", -1)]
        return st.median(values) if len(values) == 4 else None

    def stage(field, key):
        return metric(json.loads(e[field] or "{}").get(key) for e in a)

    dt, ut = ([s["ms"] for s in side] for side in (d, u))
    row.update(
        result_rows=d[0]["rows"],
        doris_ms=st.median(dt),
        duck_ms=st.median(ut),
        doris_over_duck=st.median(dt) / st.median(ut),
        doris_server_ms=metric(e["Time(ms)"] for e in a),
        duck_timer_ms=metric(s["internal_ms"] for s in u),
        doris_parse_ms=metric(e["ParseTimeMs"] for e in a),
        doris_plan_ms=stage("PlanTimesMs", "plan"),
        doris_optimize_ms=stage("PlanTimesMs", "optimize"),
        doris_schedule_ms=stage("ScheduleTimesMs", "schedule_time_ms"),
        doris_scan_rows=metric(e["ScanRows"] for e in a),
        doris_peak_bytes=metric(e["PeakMemoryBytes"] for e in a),
        doris_spill_writes=sum(max(int(e["SpillWriteBytesToLocalStorage"] or -1), 0) for e in a),
        duck_temp_created=sum(s["temp_created"] for s in u),
        doris_cpu_ms=metric(s.get("group_cpu_ms") for s in d),
        duck_cpu_ms=metric(s.get("group_cpu_ms") for s in u),
        doris_min_ms=min(dt),
        doris_max_ms=max(dt),
        duck_min_ms=min(ut),
        duck_max_ms=max(ut),
    )
    return row


def summarize(name, group):
    good = [v for v in group if v["status"] == "ok"]
    ratios = [v["doris_over_duck"] for v in good]
    result = {"group": name, "total": len(group), "paired": len(good)}
    if good:
        ds, us = (sum(v[k] for v in good) / 1000 for k in ("doris_ms", "duck_ms"))
        result.update(
            doris_faster=sum(x < 1 for x in ratios),
            duck_faster=sum(x > 1 for x in ratios),
            median_ratio=st.median(ratios),
            geomean_ratio=st.geometric_mean(ratios),
            doris_s=ds,
            duck_s=us,
            sum_ratio=ds / us,
        )
    return result


def write(path, columns, records):
    with path.open("w", newline="") as f:
        out = csv.DictWriter(f, columns, lineterminator="\n")
        out.writeheader()
        for row in records:
            out.writerow({k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()})


def report(name, retry=None):
    root = BASE / "result/runs" / name
    data = [json.loads(line) for line in (root / "cases.jsonl").read_text().splitlines()]
    cfg = json.loads((root / "config.json").read_text())
    sql = {
        p.stem: p.read_text().strip().rstrip(";")
        for p in sorted(SOURCE.glob("Q*.sql"), key=lambda p: int(p.stem[1:]))
    }
    if hashlib.sha256(json.dumps(sql).encode()).hexdigest() != cfg["cases_sha256"]:
        raise ValueError("Query files have changed")
    if cfg["order"] != [r["id"] for r in data] or len(set(cfg["order"])) != len(data):
        raise ValueError("Unexpected run order or incomplete data")
    if (
        cfg["doris"]["fe_sql_cache"] != ["cache_enable_sql_mode", "false"]
        or any(
            cfg["doris"][key] != "false"
            for key in (
                "enable_sql_cache",
                "enable_query_cache",
                "enable_hive_sql_cache",
                "enable_condition_cache",
            )
        )
        or cfg["duck"]["version"][1] != "ecf3b9fcf1"
    ):
        raise ValueError("Unexpected cache configuration or DuckDB version")
    audit = json.loads((root / "audit.json").read_text())
    samples = [s for r in data for s in r["samples"]]
    counts = collections.Counter(s["query_id"] for s in samples if "query_id" in s)
    thermal = root / "thermal.csv"
    if thermal.exists():
        with thermal.open() as f:
            pauses = [t for t, _, _, pause in csv.reader(f) if pause == "1"]
        for r in data:
            if any(r["start"] <= t <= r["end"] for t in pauses):
                r["status"] = "hot"
    family = families()

    def category(q):
        if "test." not in sql[q].lower():
            return "常量等无表查询"
        return family.get(q, "其他 Parquet")

    rows = [dict(grade(r, audit, counts), family=category(r["id"]), run=name) for r in data]
    if retry:
        rerun, other = report(retry)
        for k in cfg.keys() | other.keys():
            if k not in ("cool", "order") and cfg.get(k) != other.get(k):
                raise ValueError(f"Configuration changed: {k}")
        fixes = {r["id"]: r for r in rerun}
        if set(fixes) != {r["id"] for r in rows if r["status"] == "hot"}:
            raise ValueError("Thermal retest must cover exactly the interrupted group")
        rows = [fixes.get(r["id"], r) for r in rows]

    rows.sort(key=lambda r: int(r["id"][1:]))
    groups = {
        "全部": rows,
        "Parquet": [r for r in rows if "test." in sql[r["id"]].lower()],
        "F01–F49": [r for r in rows if r["id"] in family],
        "OFFSET": [r for r in rows if re.search(r"\boffset\b", sql[r["id"]], re.IGNORECASE)],
    }
    offsets = {r["id"] for r in groups["OFFSET"]}
    parquet = groups["Parquet"]
    groups["Parquet 不含 OFFSET"] = [r for r in parquet if r["id"] not in offsets]
    groups["Doris 扫描行数大于零"] = [r for r in parquet if (r.get("doris_scan_rows") or 0) > 0]
    groups["返回至多 100 行"] = [r for r in parquet if r.get("result_rows", 101) <= 100]
    groups["Parquet 非空结果"] = [r for r in parquet if r.get("result_rows", 0) > 0]
    for fam in sorted({r["family"] for r in rows}):
        groups[fam] = [r for r in rows if r["family"] == fam]
    stats = [summarize(key, group) for key, group in groups.items()]
    if retry:
        if set(cfg["order"]) != set(sql):
            raise ValueError("Main run must contain all input queries")
        root = BASE / "result"
    write(root / "queries.csv", FIELDS, rows)
    write(root / "groups.csv", list(stats[0]), stats)
    if "type_aliases" in cfg:
        write(BASE / "result" / "aliases.csv", FIELDS, rows)
    print(data[0]["start"], data[-1]["end"], collections.Counter(r["status"] for r in rows))
    print(
        "IDs / audited / cache hits",
        len(counts),
        len(audit),
        sum(r["doris_cache_hits"] for r in rows),
    )
    print("Peak temperature", max(max(s["temp"], s["temp_end"]) for s in samples))
    for engine in "DU":
        print(engine, "peak bytes", max(s["peak"] for s in samples if s["engine"] == engine))
    print((root / "groups.csv").read_text().splitlines()[:5])
    return rows, cfg


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--retry")
    args = ap.parse_args()
    report(args.name, args.retry)
