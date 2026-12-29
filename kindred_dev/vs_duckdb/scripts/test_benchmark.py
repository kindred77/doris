import unittest
from collections import Counter

from aliases import standard
from report import grade
from run import difference, outer_order


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.record = {"id": "Q01", "status": "ok", "samples": []}
        self.audit = {}
        for i, engine in enumerate("DUDUUDUDDU"):
            sample = {"engine": engine, "warm": i < 2, "ms": 1, "rows": 1, "swap": 0}
            if engine == "D":
                key = str(i)
                sample["query_id"] = key
                self.audit[key] = {
                    "QueryId": key,
                    "HitSqlCache": "false",
                    "State": "EOF",
                    "Time(ms)": 1,
                    "ParseTimeMs": 0,
                    "PlanTimesMs": "{}",
                    "ScheduleTimesMs": "{}",
                    "ScanRows": 0,
                    "PeakMemoryBytes": 0,
                    "SpillWriteBytesToLocalStorage": 0,
                }
            else:
                sample.update(temp_created=False, internal_ms=1)
            self.record["samples"].append(sample)
        self.counts = Counter(self.audit.keys())

    def status(self):
        return grade(self.record, self.audit, self.counts)["status"]

    def test_metadata_only(self):
        self.assertEqual(self.status(), "ok")

    def test_cached(self):
        self.audit["2"]["HitSqlCache"] = "true"
        self.assertEqual(self.status(), "excluded")

    def test_missing(self):
        del self.audit["2"]
        self.assertEqual(self.status(), "excluded")

    def test_reused(self):
        self.counts["5"] += 1
        self.assertEqual(self.status(), "excluded")


class ValueTests(unittest.TestCase):
    def test_results(self):
        a = [("1", "1.000000001"), ("2", None)]
        b = [("2", None), ("1", "1")]
        self.assertFalse(difference(a, b, False))
        self.assertTrue(difference(a, b, True))
        self.assertTrue(difference(a, b + b, False))
        self.assertTrue(difference([(None,)], [("NULL",)], False))
        self.assertTrue(difference([("3543926971431351",)], [("3543926971431364",)], True))

    def test_order(self):
        self.assertFalse(outer_order("SELECT rank() over(order by k) FROM t"))
        self.assertTrue(outer_order("SELECT * FROM (SELECT 1) t ORDER BY 1"))

    def test_types(self):
        self.assertEqual(standard("cast(x as int8)"), "cast(x as bigint)")
        self.assertEqual(standard("cast(x as numeric(10,2))"), "cast(x as decimal(10,2))")
        self.assertEqual(standard("cast(x as numeric)"), "cast(x as numeric)")


if __name__ == "__main__":
    unittest.main()
