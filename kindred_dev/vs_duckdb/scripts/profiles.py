"""Optional untimed diagnostics for individual cases, independent of the benchmark."""

import argparse
import base64
import fcntl
import http.client
import json
import time

from engines import Duck, queries, render
from prepare import BASE, REPO, RUN
from run import audit, connect, temp


def profile(qid):
    port = json.loads((RUN / "ports.json").read_text())["http_port"]
    token = base64.b64encode(b"root:" + (RUN / "local-password").read_bytes()).decode()
    for _ in range(15):
        time.sleep(1)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "GET", "/api/profile/text/?query_id=" + qid, headers={"Authorization": "Basic " + token}
        )
        res = conn.getresponse()
        body = res.read().decode()
        conn.close()
        if res.status == 200 and "Summary" in body and len(body) > 500:
            return body
    raise ValueError((res.status, body[:180]))


def cool():
    while temp() >= 69:
        time.sleep(8)


def collect(ids):
    source = queries()
    dest = BASE / "result/runs/profiles"
    dest.mkdir(exist_ok=True)
    lock = (REPO / ".git/local-build/build.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    doris = connect()
    duck = Duck()
    try:
        doris.query("SET enable_profile=true")
        doris.query("SET profile_level=2")
        for case in ids:
            sql = source[case]
            dsql = render(sql, doris.be)
            plan = doris.query("EXPLAIN VERBOSE " + dsql)[0]
            (dest / (case + ".plan")).write_text("\n".join(row[0] or "" for row in plan))
            cool()
            result = doris.measure(dsql)
            qid = result[2]["query_id"]
            (dest / (case + ".doris.txt")).write_text(profile(qid))
            print(case, qid, "Doris profile collected", flush=True)
            cool()
            output = dest / (case + ".duck.json")
            duck.query("SET enable_profiling='json'")
            duck.query("SET profiling_output='" + str(output) + "'")
            duck.query(render(sql))
            duck.query("PRAGMA disable_profiling")
            if output.is_file():
                print(
                    case,
                    "DuckDB profile",
                    json.loads(output.read_text())["query"]["cpu_time"],
                    flush=True,
                )
            else:
                plan = duck.exchange("EXPLAIN " + render(sql) + ";")[0]
                (dest / (case + ".duck.plan")).write_text(plan)
                print(case, "DuckDB plan only", flush=True)
            for _ in range(12):
                evidence = audit([qid])
                if evidence:
                    break
                time.sleep(1)
            if evidence[qid]["HitSqlCache"] != "false":
                raise ValueError(evidence)
    finally:
        duck.close()
        doris.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cases", nargs="+")
    collect(ap.parse_args().cases)
