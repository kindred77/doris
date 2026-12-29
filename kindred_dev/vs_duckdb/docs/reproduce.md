# 本机复测

工作目录为仓库下的 `kindred_dev/vs_duckdb`。当前测试集群已停止，安装副本保留在 `result/runtime`。原始 Release 安装在仓库的 `output`。本机 JDK 为 `/home/kindred/software/JDK17`，客户端库为 `~/software/mysql8/lib/libmysqlclient.so`。运行器依赖 Linux、systemd 用户服务、cgroup v2、coretemp、Python 3.12 和 GCC。

## 查看已有数据

- [报告](report.md)、[交互表](explorer.html)、[逐条结果](../result/queries.csv)、[分组](../result/groups.csv)、[类型兼容补测](../result/aliases.csv)。
- `result/runs/{full,retry,aliases}/` 分别存放原始测试、温控复测和类型补测。config.json 包含版本、输入状态、二进制及查询摘要、会话设置和顺序。cases.jsonl 含预热、四轮计时、查询 ID、内存和温度等。audit.json 是按 ID 提取的 FE 审计字段。thermal.csv 四列依次为时间、最高温度、封装降频累计毫秒和暂停标记。
- `result/runs/samples.csv` 是核验后的正式样本，D 表示 Doris，U 表示 DuckDB。queries.csv 的 run 指向原始批次，reason 保留首个差异或报错线索。差异行里的两侧顺序取决于谁先预热，首个元组为基线。
- `result/runs/profiles/` 含独立运行的计划及详细计数。Q680 的 DuckDB 计数查询只有 EXPLAIN。原始运行目录和测试安装只保存在本机。交互表内嵌相邻仓库的 SQL，只在本机生成。
- 汇总使用各引擎四次耗时的中位数。doris_spill_writes 是四次本地 spill 写入字节之和，duck_temp_created 是检测到新临时文件的次数。cpu_ms 列来自进程组 CPU 增量，包含后台活动和少量计时外操作。

以下命令从本机留存的原始数据再生成汇总，不需要启动服务。

```bash
python3 scripts/report.py full
python3 scripts/report.py full --retry retry
python3 scripts/report.py aliases
python3 scripts/verify.py
python3 scripts/explorer.py
python3 -m unittest discover -s scripts
```

## 重跑查询

现有安装可直接启动。只有新建测试副本时才运行 `python3 scripts/prepare.py`。它要求 runtime 目录为空，从本仓库 output 复制 FE 和 BE，派生测试版 LocalTableValuedFunction。仅在测试 JVM 开关打开、保留管理员权限检查且文件名精确匹配七个输入文件时放行读取。写入限制保持原样。测试进程只在回环地址监听，凭据保存在本机私有目录。不要将测试类、凭据或测试配置复制到生产安装。

```bash
bash scripts/cluster.sh start
bash scripts/launch.sh example --only Q01,Q381,Q414,Q520,Q680,Q681 --cool
tail -f result/runs/example.log
```

启动后由运行器等待服务就绪。首次使用会注册本机 BE。日志最后出现 Audit records 后可退出 tail 并汇总。每次使用新的批次名。省略 `--only` 即运行全部，`--cool` 会在计时前等待温度低于 69°C。不要与其他构建、基准测试并行。

```bash
python3 scripts/report.py example
cat result/runs/example/groups.csv
bash scripts/cluster.sh stop
```

原始测试采用以下流程。命令按阶段执行，每次 launch 后等该批结束。已有同名批次受保护。主测在前 119 条之后增加了独立温控监测，现在 launch 会在开跑时启动监测。复测脚本使用固定输入目录，原始文件保持只读。

```bash
bash scripts/cluster.sh start
bash scripts/launch.sh full
# 等待 full 完成
python3 scripts/report.py full
hot=$(python3 scripts/select_cases.py full hot)
if test -n "$hot"; then
  bash scripts/launch.sh retry --only "$hot" --cool
fi
# 等待 retry 完成。有温控复测时，合并写入 result 下的主汇总
if test -n "$hot"; then
  python3 scripts/report.py full --retry retry
fi
types=$(python3 scripts/select_cases.py full aliases)
if test -n "$types"; then
  bash scripts/launch.sh aliases --only "$types" --type-aliases --cool
fi
# 等待 aliases 完成
if test -n "$types"; then
  python3 scripts/report.py aliases
fi
bash scripts/cluster.sh stop
```

`--resume` 在配置与输入相同的前提下跳过已完整写入的用例。兼容补测把 int2、int4、int8、float4、float8 和显式精度 numeric 依次改为 smallint、integer、bigint、float、double 和 decimal。无精度 numeric 仍按原样执行。每条 SQL 设 120 秒超时。

独立诊断可在启动服务后单独运行 `python3 scripts/profiles.py Q414 Q680 Q681 Q520 Q381 Q69`。该命令开启 Profile，会更新同名诊断文件，不写主测结果。持续高负载时按[本机温控规范](../../docs/agents.md)暂停降温。
