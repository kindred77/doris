"""Choose supplementary cases from a completed run, independent of its timings."""

import argparse
import csv

from aliases import standard
from prepare import BASE, REPO

ap = argparse.ArgumentParser()
ap.add_argument("name")
ap.add_argument("mode", choices=("hot", "aliases"))
args = ap.parse_args()
source = REPO.parent / "yihudb/test/queries_full"
with (BASE / "result/runs" / args.name / "queries.csv").open() as f:
    selected = []
    for r in csv.DictReader(f):
        q = r["id"]
        if args.mode == "hot" and r["status"] == "hot":
            selected.append(q)
        if args.mode == "aliases" and r["status"] == "error":
            text = (source / (q + ".sql")).read_text()
            if standard(text) != text:
                selected.append(q)
    print(",".join(selected))
