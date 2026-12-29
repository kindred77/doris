# Doris 性能优化候选与复现

见[PR 1 本地归并优化](pr1-local-merge.md)、[PR 2 TopN 排序算法选择](pr2-topn-sort-algorithm-sel.md)、[原始 ABBA 记录](../vs_duckdb/result/original-abba.txt)和[补测数据](../vs_duckdb/result/measurements.csv)。
2026-12-29，基于 [热测报告](../vs_duckdb/docs/report.md) 和本次 Doris 单引擎对照。优先考虑能在内表复现、能隔离变量、能在上游提供回归用例的改动。当前最适合先报 issue 的是大 TopN 的本地归并。

## 1. 大 TopN 下的本地归并并行度

**内表已复现。** 在原测试集群新建 2,500 万行内表。4 个物理核，查询内存 5 GiB，单 BE，Release，开启 Profile，固定数据和 SQL，按开启、关闭、关闭、开启切换 enable_local_merge_sort。

| 本地归并 | 耗时（秒） | 中位数（秒） | BE 审计峰值内存范围 |
|---|---|---:|---:|
| 开 | 12.978、12.818 | 12.898 | 560–562 MiB |
| 关 | 3.819、3.850 | 3.835 | 584–585 MiB |

四次均使用 TOPN_SORT，扫描 2,500 万行、结果逐行一致、零 spill、HitSqlCache=false。关闭后中位耗时降低 70.3%，峰值内存略增。该对照无需本地文件或测试版 FE。单机 ABBA 各两次，尚未测多 BE。

在空测试库中运行以下 SQL，保留原会话。测试集群已有该表，库名为 prcheck_sort_1798535723。

```sql
CREATE TABLE t(id BIGINT, k BIGINT) DUPLICATE KEY(id)
DISTRIBUTED BY HASH(id) BUCKETS 8 PROPERTIES("replication_num"="1");
INSERT INTO t SELECT number, (number * 48271) % 25000001
FROM numbers('number'='25000000');

SET parallel_pipeline_task_num=4;
SET max_scanners_concurrency=4;
SET exec_mem_limit=5368709120;
SET enable_spill=true;
SET enable_sql_cache=false;
SET enable_query_cache=false;
SET enable_condition_cache=false;
SET enable_page_cache=false;
SET enable_profile=true;
SET profile_level=2;

-- 依次使用 true、false、false、true，每轮检查 EXPLAIN VERBOSE 和 Profile
SET enable_local_merge_sort=true;
SELECT id FROM t ORDER BY k,id LIMIT 5 OFFSET 21000000;
```

期望返回 5346813、16838703、3330592、14822482、1314371，顺序固定。最后一轮总耗时 12.82 秒，其中本地归并主任务 CPU 时间 12.08 秒，MergeGetNext 12.04 秒，内含 MergeGetNextBlock 10.10 秒。其他三路本地归并任务 CPU 时间均不到 1 毫秒。

[FE SortNode](../../fe/fe-core/src/main/java/org/apache/doris/planner/SortNode.java#L132) 在合并交换前允许额外本地归并。[主任务](../../be/src/exec/operator/local_merge_sort_source_operator.cpp#L62) 将各路 sorter 的 get_next 注册为供数函数。[TopNSorter](../../be/src/exec/sort/topn_sorter.cpp#L56) 取块还要做[路内归并](../../be/src/exec/sort/sorter.cpp#L111)。当前证据支持优先检查主任务串行读取各路排序结果的开销。局部 offset 为 0，最终偏移在交换节点。仅优化本地逐行 offset 递减无法针对本例。

**建议首个 PR 的范围**：先测试单 BE、大候选集、多个排序实例时跳过额外本地归并。若收益随并行度稳定放大，再设计选择条件。保留小 TopN 和多 BE 原有行为作为对照。验证 1/2/4 路、窄宽行、重复键、NULL 顺序、浅分页、高 LIMIT 无 OFFSET、倾斜数据、TopN 运行时过滤和多 BE 交换字节。若选择保留本地归并，则另行评估并行预取及内存上限。不要直接全局关闭开关。

原始 Q381 单次诊断为默认 71.27 秒、只关本地归并 23.51 秒、强制 full 11.70 秒。结果相同，均未落盘。[BE 分支](../../be/src/exec/pipeline/pipeline_fragment_context.cpp#L1886) 在允许 spill 时优先选择 SpillSortSourceOperator，强制 full 同时改变了算法和执行路径。应另开实验评估 [FE 的 2,000 万阈值](../../fe/fe-core/src/main/java/org/apache/doris/planner/SortNode.java#L88)，避免在首个 PR 混改算法选择。

## 2. 缺少统计信息时的哈希连接构建侧

[主测明细](../vs_duckdb/result/queries.csv) 中排除 OFFSET 后，23 条含 JOIN 且记录到 spill 的查询，Doris 合计 534.26 秒，DuckDB 41.25 秒。其余 144 条含 JOIN 的查询分别为 254.73 和 174.00 秒。分组按 SQL 出现 JOIN 和整条查询的落盘记录划分，不能断定所有落盘都来自连接。

同样保持本地归并开启，仅在 SELECT 后加入 LEADING。两条均保留 PARTITIONED 连接，结果逐行一致，无结果缓存命中。以下是开启 Profile 的单次诊断。

| 用例 | 默认建表侧 / 探测侧输入 | 提示 | 默认 → 指定顺序 | 审计峰值内存 | spill 写入 |
|---|---|---|---:|---:|---:|
| Q594 | 3 亿 / 40 | `/*+ leading(k cy) */` | 22.23 → 2.48 秒 | 4.16 → 0.28 GiB | 16 MiB → 0 |
| Q669 | 1 亿 / 401,604 | `/*+ leading(o p) */` | 26.82 → 1.37 秒 | 2.90 → 0.36 GiB | 1,007 MiB → 0 |

[表函数默认统计](../../fe/fe-core/src/main/java/org/apache/doris/nereids/trees/expressions/functions/table/TableValuedFunction.java#L77) 返回零行估计和未知列统计。两条原始计划均出现 cardinality=1。先在有统计、缺统计的内表及上游支持的外表路径验证。若只在 LOCAL 出现，降低优先级。只有确认行数估计在哪一步失真，才决定改统计传播还是构建侧选择。避免用 SQL 左右顺序替代代价判断。

## 3. 分区 TopN 和落盘边界

- Q543、Q721 是同一窗口模式的两种写法，分别为 rn <= 3 和 rn < 4。Doris 42.61、44.12 秒，DuckDB 10.40、10.47 秒。先检查是否都下推到 PartitionTopN，再看分区基数、排序和落盘。不能提前把全局 LIMIT 20 下推到各分区输入。
- Q43 的 Doris 四轮范围为 2.99–23.69 秒。优先关联每轮构建侧大小、内存回收和 spill 时点。Q412、Q645 作为外连接和聚合对照，不能将可空列 IS NULL 直接改成反连接。
- Parquet footer 复用与解码单独排期。Q680 的证据指向元数据初始化，不能据此判定解码器慢。

本机原始计划、Profile、计时日志及审计摘录在 [result/runs/prcheck](../vs_duckdb/result/runs/prcheck/)。本次 13 次诊断均有独立审计记录、零 SQL 缓存命中。仅评估当前分支，尚未核查最新上游重复工作或提交 PR。
