"""Run one query at a time on a single-node benchmark cluster and a persistent CLI."""

import argparse
import ctypes
import datetime
import decimal
import gzip
import hashlib
import json
import os
import random
import re
import subprocess
import time
from pathlib import Path

from aliases import standard
from engines import (
    DUCK,
    Doris,
    Duck,
    QueryError,
    queries,
    render,
)
from prepare import BASE, DATA, FILES, REPO, RUN

SENSORS = next(
    p.parent for p in Path("/sys/class/hwmon").glob("*/name") if p.read_text().strip() == "coretemp"
)
NUM = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?$")
D = decimal.Decimal
STAMP = lambda: datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def temp():
    return max(int(p.read_text()) for p in SENSORS.glob("temp*_input")) / 1000


def read_group(name):
    path = Path("/sys/fs/cgroup") / subprocess.check_output(
        ["systemctl", "--user", "show", name, "-p", "ControlGroup", "--value"], text=True
    ).strip().lstrip("/")
    values = {
        k: (path / k).read_text().strip() for k in ("memory.max", "memory.swap.max", "cpu.max")
    }
    if values["memory.max"] != str(8 * 1024**3) or values["memory.swap.max"] != "0":
        raise RuntimeError((name, values))
    return path, values


def cpu_us(path):
    return int((path / "cpu.stat").read_text().split()[1])


def memory(path):
    values = dict(line.split() for line in (path / "memory.stat").read_text().splitlines())
    return {
        "anon": int(values["anon"]),
        "peak": int((path / "memory.peak").read_text()),
        "swap": int((path / "memory.swap.current").read_text()),
    }


class SpillWatch:
    """Observe temporary file creation even if the file disappears during a query."""

    def __init__(self, directory):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0 or libc.inotify_add_watch(self.fd, os.fsencode(directory), 0x100) < 0:
            raise OSError(ctypes.get_errno(), "inotify")

    def created(self):
        found = False
        try:
            while os.read(self.fd, 65536):
                found = True
        except BlockingIOError:
            return found


def scalar(x):
    if x is None:
        return (0, 0)
    if x in ("true", "false"):
        return (1, int(x == "true"))
    if NUM.fullmatch(x):
        return (1, D(x))
    return (2, x)


def same_value(x, y):
    if x == y:
        return True
    a, b = scalar(x), scalar(y)
    if a[0] != 1 or b[0] != 1:
        return False
    if not any(c in x + y for c in ".eE"):
        return a[1] == b[1]
    return abs(a[1] - b[1]) <= max(D("1e-8"), D("1e-7") * max(abs(a[1]), abs(b[1])))


def difference(left, right, ordered):
    if len(left) != len(right):
        return f"row counts {len(left)} vs {len(right)}"
    if left == right:
        return ""
    if not ordered:
        key = lambda row: tuple(map(scalar, row))
        left, right = sorted(left, key=key), sorted(right, key=key)
    for i, (a, b) in enumerate(zip(left, right)):
        if len(a) != len(b) or any(not same_value(x, y) for x, y in zip(a, b)):
            return f"row {i + 1}: {str(a)[:130]} vs {str(b)[:130]}"
    return ""


def outer_order(sql):
    # Only the outer ORDER BY defines output order. Skip strings, windows and subqueries.
    s = re.sub(r"'(?:[^']|'')*'", " ", sql)
    while re.search(r"\([^()]*\)", s):
        s = re.sub(r"\([^()]*\)", " ", s)
    return bool(re.search(r"\border\s+by\b", s, re.IGNORECASE))


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def connect():
    for _ in range(120):
        try:
            db = Doris()
            backends = db.query("SHOW BACKENDS")[0]
            if not backends:
                port = json.loads((RUN / "ports.json").read_text())["heartbeat_service_port"]
                db.query(f'ALTER SYSTEM ADD BACKEND "127.0.0.1:{port}"')
            elif backends[0][1] == "127.0.0.1" and any(
                x in ("true", "1") for x in backends[0][8:10]
            ):
                break
            db.close()
        except (QueryError, ConnectionError) as e:
            print("Connecting", e, flush=True)
        time.sleep(3)
    else:
        raise RuntimeError("Cluster did not become ready")
    db.configure()
    return db


def file_state():
    return {
        k: [p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ino]
        for k in FILES
        for p in [DATA / (k + ".parquet")]
    }


def audit(ids):
    wanted = set(ids)
    fields = [
        "QueryId",
        "HitSqlCache",
        "ScanBytes",
        "ScanRows",
        "CpuTimeMS",
        "PeakMemoryBytes",
        "SpillWriteBytesToLocalStorage",
        "SpillReadBytesFromLocalStorage",
        "ParseTimeMs",
        "PlanTimesMs",
        "GetMetaTimesMs",
        "ScheduleTimesMs",
        "Time(ms)",
        "ReturnRows",
        "State",
    ]
    found = {}
    for path in (RUN / "fe/log").glob("fe.audit.log*"):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", errors="replace") as f:
            for line in f:
                m = re.search(r"\|QueryId=([^|]+)", line)
                if not m or m[1] not in wanted:
                    continue
                vals = dict(x.split("=", 1) for x in line.split("|") if "=" in x)
                found[m[1]] = {k: vals.get(k, "") for k in fields}
                found[m[1]]["sql"] = vals.get("Stmt", "")[:100]
    return found


def validate(doris, duck):
    for bad in ("missing.parquet", "*.parquet", "city.parquet/../city.parquet"):
        try:
            doris.query(
                f'select * from local("file_path"="{bad}","format"="parquet","backend_id"="{doris.be}")'
            )
        except QueryError as exc:
            if "LOCAL TVF is disabled" in str(exc):
                continue
            raise
        raise RuntimeError("unexpected file access")
    checked = {}
    for k in FILES:
        q = f"select count(*) from test.{k}"
        x = doris.measure(render(q, doris.be))
        y = duck.query(render(q))
        if x[0] != y[0]:
            raise RuntimeError((k, x, y))
        checked[k] = x[0][0][0]
    sql = render("select sum(age) from test.cust where age > 30", doris.be)
    probes = [doris.measure(sql) for _ in range(2)]
    ids = [x[2]["query_id"] for x in probes]
    for _ in range(10):
        time.sleep(1)
        a = audit(ids)
        if len(a) == 2:
            break
    if len(a) != 2 or any(
        x["HitSqlCache"] != "false" or int(x["ScanRows"]) <= 0 for x in a.values()
    ):
        raise RuntimeError((probes, a))
    return {"rows": checked, "audit_probes": a}


def run(args):
    lock = REPO / ".git/local-build/build.lock"
    lock.parent.mkdir(exist_ok=True)
    import fcntl

    handle = lock.open("a")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if temp() >= 85:
        raise RuntimeError("CPU needs to cool before the run")
    paths = BASE / "result/runs" / args.name
    paths.mkdir(parents=True, exist_ok=args.resume)
    cases = queries()
    order = list(cases)
    random.Random(7717).shuffle(order)
    if args.only:
        order = args.only.split(",")
    done = set()
    if args.resume and (paths / "cases.jsonl").exists():
        done = {json.loads(s)["id"] for s in (paths / "cases.jsonl").read_text().splitlines()}
    doris = connect()
    duck = Duck()
    try:
        cg_d, res_d = read_group("doris-kindred-parquet.service")

        def duck_group():
            return read_group(duck.unit + ".service")

        cg_u, res_u = duck_group()
        checked = validate(doris, duck)
        watch = SpillWatch(duck.spill)
        versions = {
            "head": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=REPO, text=True
            ).strip(),
            "duck_sha256": checksum(DUCK),
            "be_sha256": checksum(RUN / "be/lib/doris_be"),
            "fe_local_sha256": checksum(
                RUN / "fe/conf/org/apache/doris/tablefunction/LocalTableValuedFunction.class"
            ),
            "cases_sha256": hashlib.sha256(json.dumps(cases).encode()).hexdigest(),
            "data": file_state(),
            "doris": doris.config,
            "duck": duck.config,
            "doris_limits": res_d,
            "duck_limits": res_u,
            "backend": doris.be,
            "order": order,
        }
        if args.type_aliases:
            versions["type_aliases"] = {k: standard(cases[k]) for k in order}
        if args.cool:
            versions["cool"] = True
        meta = paths / "config.json"
        if meta.exists() and json.loads(meta.read_text()) != json.loads(json.dumps(versions)):
            raise RuntimeError("Changed benchmark configuration")
        meta.write_text(json.dumps(versions, indent=2))
        (paths / f"probes-{time.time_ns()}.json").write_text(json.dumps(checked, indent=2))
        print("Validated", checked["rows"], flush=True)
        if args.preheat:
            # Warm OS pages outside timing. Read the same exact files once.
            for key in FILES:
                with (DATA / (key + ".parquet")).open("rb") as f:
                    while f.read(4 * 1024**2):
                        pass
        for i, case in enumerate(order):
            if case in done:
                continue
            while temp() >= 85:
                time.sleep(60)
            text = standard(cases[case]) if args.type_aliases else cases[case]
            sql = {"D": render(text, doris.be), "U": render(text)}
            ordered = outer_order(text)
            first = "DU" if i % 2 == 0 else "UD"
            record = {
                "id": case,
                "start": STAMP(),
                "seq": i,
                "samples": [],
                "ordered": ordered,
                "status": "ok",
            }
            baseline = None
            # One untimed warmup per engine, followed by ABBA and BAAB.
            for j, engine in enumerate(first + (first + first[::-1] + first[::-1] + first)):
                if j >= 2 and record["status"] != "ok":
                    break
                if args.cool:
                    while temp() >= 69:
                        time.sleep(8)
                sample = {"engine": engine, "warm": j < 2, "temp": temp()}
                record["samples"].append(sample)
                group = cg_d if engine == "D" else cg_u
                start_cpu = cpu_us(group)
                try:
                    if engine == "D":
                        rows, ms, details = doris.measure(sql[engine])
                    else:
                        watch.created()
                        rows, ms, details = duck.query(sql[engine])
                        sample["temp_created"] = watch.created()
                    sample.update(
                        details,
                        ms=ms,
                        rows=len(rows),
                        group_cpu_ms=(cpu_us(group) - start_cpu) / 1000,
                    )
                    if baseline is None:
                        baseline = rows
                    else:
                        diff = difference(baseline, rows, ordered)
                        if diff:
                            record["status"] = "different"
                            sample["difference"] = diff
                    del rows
                except (TimeoutError, BrokenPipeError) as exc:
                    if engine != "U":
                        raise
                    sample["error"] = repr(exc)
                    record["status"] = "error"
                    duck.close()
                    duck = Duck()
                    cg_u, _ = duck_group()
                except QueryError as exc:
                    sample["error"] = str(exc)
                    record["status"] = "error"
                    if "Lost connection" in str(exc) or "server has gone away" in str(exc):
                        raise
                sample["temp_end"] = temp()
                sample.update(memory(cg_d if engine == "D" else cg_u))
                if sample["temp_end"] >= 88:
                    record["status"] = "hot"
                    time.sleep(60)
            baseline = None
            record["end"] = STAMP()
            with (paths / "cases.jsonl").open("a") as f:
                print(json.dumps(record, ensure_ascii=False), file=f)
            print(
                STAMP(),
                i + 1,
                case,
                record["status"],
                [round(x.get("ms", 0), 2) for x in record["samples"]],
                flush=True,
            )
        if versions["data"] != file_state():
            raise RuntimeError("Inputs changed during run")
        ids = [
            s["query_id"]
            for line in (paths / "cases.jsonl").read_text().splitlines()
            for s in json.loads(line)["samples"]
            if "query_id" in s
        ]
        for _ in range(12):
            rows = audit(ids)
            if len(rows) == len(ids):
                break
            time.sleep(1)
        (paths / "audit.json").write_text(json.dumps(rows, indent=2))
        print(
            "Audit records",
            len(rows),
            "of",
            len(ids),
            "hits",
            sum(a["HitSqlCache"] == "true" for a in rows.values()),
        )
    finally:
        duck.close()
        doris.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--only")
    ap.add_argument("--preheat", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--cool", action="store_true")
    ap.add_argument("--type-aliases", action="store_true")
    run(ap.parse_args())
