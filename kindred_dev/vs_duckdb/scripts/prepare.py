"""Create a disposable benchmark installation without changing the release or any input file."""

import json
import random
import re
import shutil
import socket
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
REPO = BASE.parents[1]
RUN = BASE / "result/runtime"
DATA = REPO.parent / "yihudb/data"
FILES = ("city", "cust", "clicks", "orders", "inv", "returns", "prod")
JDK = Path("/home/kindred/software/JDK17")
PORTS = {
    "http_port": 8030,
    "rpc_port": 9020,
    "query_port": 9030,
    "edit_log_port": 9010,
    "arrow_flight_sql_port": 8070,
    "be_port": 9060,
    "webserver_port": 8040,
    "heartbeat_service_port": 9050,
    "brpc_port": 8060,
}


def offset():
    for n in random.sample(range(10000, 22000), 100):
        try:
            for port in [*PORTS.values(), 8050]:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", n + port))
            return n
        except OSError:
            continue
    raise RuntimeError("No available port range")


def prepare_fe():
    # Compile only into the standalone test installation. BindSink still calls the
    # original unconditional rejection. The normal admin/operator check runs next.
    source = (
        REPO
        / "fe/fe-core/src/main/java/org/apache/doris/tablefunction/LocalTableValuedFunction.java"
    )
    java = source.read_text()
    before = "        checkAccess();"
    assert java.count(before) == 1
    allowed = ", ".join('"' + k + '.parquet"' for k in FILES)
    restricted = """        if (!Boolean.getBoolean("kindred.parquet.benchmark")
                || !properties.keySet().equals(java.util.Set.of("file_path", "format", "backend_id"))
                || !"parquet".equals(properties.get("format"))
                || !properties.get("backend_id").matches("[0-9]+")
                || !java.util.Set.of(ALLOWED).contains(properties.get("file_path"))) {
            checkAccess();
        }""".replace("ALLOWED", allowed)
    local = RUN / source.name
    local.write_text(java.replace(before, restricted))
    subprocess.run(
        [
            JDK / "bin/javac",
            "-J-XX:ActiveProcessorCount=2",
            "-proc:none",
            "--release",
            "17",
            "-cp",
            str(RUN / "fe/lib/*"),
            "-d",
            RUN / "fe/conf",
            local,
        ],
        check=True,
    )


def prepare():
    RUN.mkdir(exist_ok=True, mode=0o700, parents=True)
    if list(RUN.iterdir()):
        raise SystemExit(
            "Use a fresh runtime directory. Existing cluster state will not be overwritten."
        )
    n = offset()
    for key in FILES:
        f = DATA / (key + ".parquet")
        if f.is_symlink() or not f.is_file():
            raise ValueError(f)
    (RUN / "ports.json").write_text(json.dumps({k: v + n for k, v in PORTS.items()}))
    for component in ("fe", "be"):
        dest = RUN / component
        shutil.copytree(
            REPO / "output" / component,
            dest,
            symlinks=True,
            ignore=shutil.ignore_patterns("debug_info", "*.pid", "*.log"),
        )
        for name in ("log", "doris-meta" if component == "fe" else "storage"):
            (dest / name).mkdir(exist_ok=True)
        cfg = dest / "conf" / (component + ".conf")
        text = cfg.read_text()
        text = re.sub(
            r"(?m)^([a-z_]+_port)\s*=\s*(\d+)\s*$", lambda m: f"{m[1]} = {int(m[2]) + n}", text
        )
        text += "\npriority_networks = 127.0.0.1/32\n"
        if component == "fe":
            text = re.sub(
                r"-Xmx\d+[mMgG]",
                "-Xmx1536m -XX:ActiveProcessorCount=4 -Djava.net.preferIPv4Stack=true -Dkindred.parquet.benchmark=true",
                text,
            )
            text = re.sub(r"-Xms\d+[mMgG]", "-Xms512m", text)
            text += "cache_enable_sql_mode = false\nenable_all_http_auth = true\n"
        else:
            text = re.sub(r"-Xmx\d+[mMgG]", "-Xmx512m -XX:ActiveProcessorCount=4", text)
            (RUN / "be-spill").mkdir()
            text += f"""user_files_secure_path = {DATA}
mem_limit = 6G
spill_storage_root_path = {RUN}/be-spill
pipeline_executor_size = 4
blocking_pipeline_executor_size = 4
doris_scanner_thread_pool_thread_num = 4
doris_remote_scanner_thread_pool_thread_num = 4
brpc_num_threads = 4
enable_file_cache = false
"""
        cfg.write_text(text)
    prepare_fe()
    subprocess.run(
        [
            "gcc",
            "-shared",
            "-O2",
            "-fPIC",
            BASE / "scripts/loopback.c",
            "-ldl",
            "-o",
            RUN / "loopback.so",
        ],
        check=True,
    )


if __name__ == "__main__":
    prepare()
