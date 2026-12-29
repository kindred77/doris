"""Persistent clients. Time the full response, decode values outside the interval."""

import csv
import ctypes as C
import io
import json
import os
import re
import secrets
import select
import subprocess
import time
from pathlib import Path

from prepare import DATA, FILES, REPO, RUN

QUERY = REPO.parent / "yihudb/test/queries_full"
MEM = 5 * 1024**3
TIMEOUT = 120
CPUS = "2-5"
DUCK = DATA / "duckdb"
NULL = "__BENCH_NULL_75ce__"
MARK = b"__END_9ad5137__\n"
CLOCK = time.perf_counter_ns


def queries():
    cases = {}
    for path in sorted(QUERY.glob("Q*.sql"), key=lambda x: int(x.stem[1:])):
        sql = path.read_text().strip().rstrip(";")
        if ";" in sql or not re.match(r"(?i)^(select|with)\s", sql) or "\n." in sql:
            raise ValueError(path)
        cases[path.stem] = sql
    return cases


def render(sql, backend_id=None):
    def source(m):
        table = m[1].lower()
        if table not in FILES:
            raise ValueError(table)
        if backend_id is None:
            return f"read_parquet('{DATA}/{table}.parquet')"
        return f'local("file_path"="{table}.parquet","format"="parquet","backend_id"="{int(backend_id)}")'

    return re.sub(r"(?i)\btest\.(\w+)", source, sql)


class QueryError(Exception):
    pass


class Duck:
    def __init__(self):
        self.spill = RUN / "duck-spill"
        self.spill.mkdir(exist_ok=True)
        self.unit = f"kindred-duck-{os.getpid()}-{time.time_ns()}"
        cmd = [
            "systemd-run",
            "--user",
            "--quiet",
            "--wait",
            "--pipe",
            "--unit=" + self.unit,
            "--working-directory=" + str(RUN),
            "-p",
            "MemoryMax=8G",
            "-p",
            "MemorySwapMax=0",
            "-p",
            "CPUQuota=400%",
            "taskset",
            "-c",
            CPUS,
            "stdbuf",
            "-oL",
            "-eL",
            DUCK,
            "-no-init",
            "-batch",
            "-noheader",
            "-csv",
            "-nullvalue",
            NULL,
            ":memory:",
        ]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
        )
        self.exchange(".timer on")
        for setting in [
            "threads=4",
            "memory_limit='5GiB'",
            f"temp_directory='{self.spill}'",
            "default_null_order='NULLS_FIRST_ON_ASC_LAST_ON_DESC'",
            "enable_external_file_cache=false",
            "parquet_metadata_cache=false",
            "enable_progress_bar=false",
        ]:
            self.query("SET " + setting)
        self.config = dict(
            self.query("""SELECT name,value FROM duckdb_settings()
          WHERE name LIKE '%cache%' OR name IN ('threads','memory_limit','default_null_order',
          'temp_directory','max_temp_directory_size','preserve_insertion_order')""")[0]
        )
        self.config["version"] = self.query("PRAGMA version")[0][0]
        if self.config["threads"] != "4" or self.config["enable_external_file_cache"] != "false":
            raise RuntimeError(self.config)

    def exchange(self, text):
        buf = bytearray()
        request = text.encode() + b"\n.print " + MARK
        start = CLOCK()
        self.proc.stdin.write(request)
        end = time.monotonic() + TIMEOUT
        while not buf.endswith(MARK):
            if not select.select([self.proc.stdout], [], [], max(0, end - time.monotonic()))[0]:
                self.close()
                raise TimeoutError("DuckDB response timeout")
            b = os.read(self.proc.stdout.fileno(), 262144)
            if not b:
                raise BrokenPipeError(buf[-800:].decode(errors="replace"))
            buf.extend(b)
        elapsed = (CLOCK() - start) / 1e6
        return buf[: -len(MARK)].decode(), elapsed

    def query(self, sql):
        text, ms = self.exchange(sql + ";")
        timer = re.search(r"(?m)^Run Time \(s\): real ([\d.]+).*$", text)
        if timer is None or re.search(r"(?i)error:|error\s*\n", text):
            raise QueryError(text[:800])
        rows = [
            tuple(None if x == NULL else x for x in row)
            for row in csv.reader(io.StringIO(text[: timer.start()]))
            if row
        ]
        return rows, ms, {"internal_ms": float(timer[1]) * 1000}

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                subprocess.run(["systemctl", "--user", "stop", self.unit], check=False)
                self.proc.wait(15)


# mysql_store_result buffers every row inside the timed interval.
P, S, I, U = C.c_void_p, C.c_char_p, C.c_int, C.c_uint
mysql = C.CDLL(str(Path.home() / "software/mysql8/lib/libmysqlclient.so"))


def signature(name, result, *args):
    func = getattr(mysql, "mysql_" + name)
    func.argtypes = list(args)
    func.restype = result
    return func


init = signature("init", P, P)
connect = signature("real_connect", P, P, S, S, S, S, U, S, C.c_ulong)
close = signature("close", None, P)
error = signature("error", S, P)
execute = signature("real_query", I, P, S, C.c_ulong)
store_result = signature("store_result", P, P)
num_fields = signature("num_fields", U, P)
fetch_row = signature("fetch_row", C.POINTER(S), P)
release = signature("free_result", None, P)
fields = signature("field_count", U, P)
charset = signature("set_character_set", I, P, S)


class Doris:
    def __init__(self):
        port = json.loads((RUN / "ports.json").read_text())["query_port"]
        self.db = init(None)
        key = RUN / "local-password"
        password = key.read_bytes() if key.exists() else b""
        if not connect(self.db, b"127.0.0.1", b"root", password, None, port, None, 0):
            msg = error(self.db).decode()
            self.close()
            raise ConnectionError(msg)
        if not password:
            password = secrets.token_hex(24)
            with key.open("x") as f:
                key.chmod(0o600)
                f.write(password)
            self.query("SET PASSWORD = PASSWORD('" + password + "')")
        if charset(self.db, b"utf8mb4"):
            raise RuntimeError(error(self.db))

    def query(self, sql):
        b = sql.encode()
        start = CLOCK()
        if execute(self.db, b, len(b)):
            raise QueryError(error(self.db).decode(errors="replace")[:800])
        res = store_result(self.db)
        ms = (CLOCK() - start) / 1e6
        rows = []
        if res:
            try:
                n = num_fields(res)
                while row := fetch_row(res):
                    rows.append(tuple(v.decode() if v is not None else None for v in row[:n]))
            finally:
                release(res)
        elif fields(self.db):
            raise QueryError(error(self.db).decode())
        return rows, ms, {}

    def configure(self):
        opts = {
            "enable_sql_cache": "false",
            "enable_hive_sql_cache": "false",
            "enable_query_cache": "false",
            "enable_condition_cache": "false",
            "enable_file_cache": "false",
            "enable_page_cache": "false",
            "enable_parquet_file_page_cache": "false",
            "enable_profile": "false",
            "enable_spill": "true",
            "parallel_pipeline_task_num": "4",
            "max_scanners_concurrency": "4",
            "max_file_scanners_concurrency": "4",
            "exec_mem_limit": str(MEM),
            "query_timeout": str(TIMEOUT),
        }
        for key, val in opts.items():
            self.query(f"SET {key}={val}")
        self.config = {
            r[0].lower(): r[1] for r in self.query("SHOW VARIABLES")[0] if r[0].lower() in opts
        }
        for k, v in opts.items():
            actual = self.config.get(k, "").lower()
            if actual not in (v, {"false": "0", "true": "1"}.get(v)):
                raise RuntimeError((k, v, actual))
        cache = self.query('ADMIN SHOW FRONTEND CONFIG LIKE "cache_enable_sql_mode"')[0]
        if not cache or "false" not in [str(x).lower() for x in cache[0][:2]]:
            raise RuntimeError(cache)
        self.config["fe_sql_cache"] = cache[0][:2]
        self.config["version"] = self.query("SELECT version()")[0][0]
        backends = self.query("SHOW BACKENDS")[0]
        if len(backends) != 1 or backends[0][1] != "127.0.0.1":
            raise RuntimeError(backends)
        self.be = int(backends[0][0])

    def measure(self, sql):
        rows, ms, extra = self.query(sql)
        extra["query_id"] = self.query("SELECT LAST_QUERY_ID()")[0][0][0]
        return rows, ms, extra

    def close(self):
        close(self.db)
