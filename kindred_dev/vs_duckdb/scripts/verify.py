"""Independently check the published paired results and export their timing evidence."""

import csv
import json
from collections import Counter
from statistics import median

from prepare import BASE
from report import summarize, write


def verify():
    root = BASE / "result"
    runs = {}
    all_ids = set()
    for name in ("full", "retry", "aliases"):
        path = root / "runs" / name
        config = json.loads((path / "config.json").read_text())
        assert (
            config["duck_limits"]
            == config["doris_limits"]
            == {"memory.max": "8589934592", "memory.swap.max": "0", "cpu.max": "400000 100000"}
        )
        assert (
            config["duck"]["threads"] == "4"
            and config["doris"]["parallel_pipeline_task_num"] == "4"
        )
        assert config["duck"]["enable_external_file_cache"] == "false"
        assert config["duck"]["parquet_metadata_cache"] == "false"
        cases = [json.loads(s) for s in (path / "cases.jsonl").read_text().splitlines()]
        audit = json.loads((path / "audit.json").read_text())
        ids = [s["query_id"] for r in cases for s in r["samples"] if "query_id" in s]
        assert len(ids) == len(audit) and set(ids) == set(audit) and all_ids.isdisjoint(ids)
        all_ids.update(ids)
        assert all(entry["HitSqlCache"] == "false" for entry in audit.values())
        with (path / "thermal.csv").open() as f:
            readings = list(csv.reader(f))
        runs[name] = ({r["id"]: r for r in cases}, audit, readings)
    output = []
    for filename in ("queries.csv", "aliases.csv"):
        with (root / filename).open() as f:
            cases = list(csv.DictReader(f))
        assert len(cases) == len({r["id"] for r in cases})
        print(filename, Counter(r["status"] for r in cases))
        stable = []
        for row in cases:
            if row["status"] != "ok":
                assert not row["doris_ms"] and not row["duck_ms"]
                continue
            data, audit, thermal = runs[row["run"]]
            record = data[row["id"]]
            assert record["status"] == "ok" and len(record["samples"]) == 10
            assert not any(
                r[3] == "1" and record["start"] <= r[0] <= record["end"] for r in thermal
            )
            samples = [s for s in record["samples"] if not s["warm"]]
            sequence = "".join(s["engine"] for s in samples)
            assert sequence in ("DUUDUDDU", "UDDUDUUD")
            for engine, field in [("D", "doris_ms"), ("U", "duck_ms")]:
                times = [s["ms"] for s in samples if s["engine"] == engine]
                assert abs(median(times) - float(row[field])) < 1e-6
            for i, s in enumerate(samples):
                assert s["rows"] == int(row["result_rows"]) and not s["swap"]
                qid = s.get("query_id", "")
                entry = audit.get(qid, {})
                output.append(
                    {
                        "run": row["run"],
                        "id": row["id"],
                        "order": i + 1,
                        "engine": s["engine"],
                        "ms": s["ms"],
                        "rows": s["rows"],
                        "query_id": qid,
                        "HitSqlCache": entry.get("HitSqlCache", ""),
                        "ScanRows": entry.get("ScanRows", ""),
                        "temp_end": s["temp_end"],
                    }
                )
            if row["family"] == "常量等无表查询":
                continue
            before = [r for r in thermal if r[0] < record["start"]]
            after = [r for r in thermal if r[0] > record["end"]]
            if before and after and before[-1][2] == after[0][2]:
                stable.append(
                    {
                        **row,
                        **{k: float(row[k]) for k in ["doris_ms", "duck_ms", "doris_over_duck"]},
                    }
                )
        print(summarize("No observed package throttle time increase", stable))
    write(root / "runs" / "samples.csv", list(output[0]), output)
    print(len(all_ids), "unique Doris query IDs checked,", len(output), "timed samples exported")


if __name__ == "__main__":
    verify()
