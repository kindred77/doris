"""Monitor a running local benchmark and log interruptions to exclude from timing."""

import argparse
import subprocess
import time
from pathlib import Path

from prepare import BASE
from run import STAMP, temp


def systemctl(*args):
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def guard(unit, name):
    path = BASE / "result/runs" / name / "thermal.csv"
    throttle = Path("/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total_time_ms")
    with path.open("a", buffering=1) as f:
        previous = 0
        while systemctl("show", unit, "-p", "ActiveState", "--value") == "active":
            t = temp()
            pause = t >= 93 or (t >= 88 and previous >= 88)
            print(STAMP(), t, throttle.read_text().strip(), int(pause), sep=",", file=f)
            if pause:
                frozen = []
                try:
                    engines = systemctl(
                        "list-units",
                        "--state=running",
                        "kindred-duck-*.service",
                        "--no-legend",
                        "--plain",
                    )
                    for u in [
                        unit,
                        "doris-kindred-parquet.service",
                        *(line.split()[0] for line in engines.splitlines()),
                    ]:
                        systemctl("freeze", u)
                        frozen.append(u)
                    time.sleep(60)
                    while temp() > 75:
                        time.sleep(30)
                finally:
                    for u in reversed(frozen):
                        subprocess.run(["systemctl", "--user", "thaw", u], check=False)
            previous = t
            time.sleep(3)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("unit")
    ap.add_argument("name")
    args = ap.parse_args()
    guard(args.unit, args.name)
