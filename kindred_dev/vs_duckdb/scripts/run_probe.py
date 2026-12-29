"""Run inside vs_duckdb with python3 scripts/run_probe.py against the private test cluster."""

import json
import time

from profiles import BASE, audit, connect, cool

p = BASE / "result/runs/mergecheck"
d = connect()
d.query("use prcheck_sort_1798535723")
ids = []
for n, offset in [
    (4, 0),
    (4, 19999990),
    (4, 20000000),
    (2, 21000000),
    (1, 21000000),
    (4, 21000000),
]:
    d.query(f"set parallel_pipeline_task_num={n}")
    sql = f"select id from t order by k,id limit 5 offset {offset}"
    reference = None
    for i, mode in enumerate("101001"):
        cool()
        d.query(f"set enable_local_merge_sort={mode}")
        if i < 2:
            plan = d.query("EXPLAIN VERBOSE " + sql)[0]
            (p / f"{n}-{offset}-{mode}.plan").write_text(
                "\n".join(r[0] or "" for r in plan)
            )
        rows, ms, e = d.measure(sql)
        if reference is None:
            reference = rows
        assert rows == reference
        ids.append(e["query_id"])
        print(n, offset, i, mode, round(ms, 3), ids[-1], flush=True)
d.close()
time.sleep(10)
a = audit(ids)
assert len(a) == len(set(ids)) == len(ids)
assert all(v["HitSqlCache"] == "false" for v in a.values())
(p / "audit.json").write_text(json.dumps(a, indent=2))
