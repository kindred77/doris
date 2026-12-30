# PR 2 · 大 TopN 的路内归并与 BE 自适应 Run Size

**状态**　待 [PR 1 本地归并优化](pr1-local-merge.md) 完成后复测。先确认恢复并行后，单个 Task 的归并是否仍占用大量 CPU。只有调整有序段（Run）大小带来稳定的净收益，才考虑合并 FULL_SORT 和 TOPN_SORT 的 BE 实现。

PR 1 解决谁来执行归并。当前[主任务同步拉取各路数据](../../be/src/exec/operator/local_merge_sort_source_operator.cpp#L62)，把各路内部的归并工作集中到一个任务上。PR 2 关注每路要做多少工作。恢复并行可以缩短墙钟时间，即使各路合计的 CPU 消耗没有下降。两项优化的收益要分别测量。

## 问题与证据

设 N 为排序前的输入行数，K 为局部需要保留的候选数，P 为处理这批输入的排序实例数。两阶段 TopN 中，局部 LIMIT 通常已经含全局 OFFSET，不能重复相加。

[SortNode.updateSortAlgorithm](../../fe/fe-core/src/main/java/org/apache/doris/planner/SortNode.java#L88) 优先尊重强制算法设置。自动模式下，无正 LIMIT 时选 Full Sort，有运行时谓词且 LIMIT 为正时选 Heap Sort。其余情况沿用提交 932297fdc3（#39780）的绝对行数阈值。

| K | 算法 | 主要机制 |
|---|---|---|
| 小于 5 万 | [Heap Sort](../../be/src/exec/sort/heap_sorter.cpp) | 维护候选堆 |
| 5 万至不足 2000 万 | [Full Sort](../../be/src/exec/sort/sorter.cpp#L279) | 缓冲多个输入块后排序，支持落盘，部分路径也可裁剪候选 |
| 至少 2000 万 | [TopN Sort](../../be/src/exec/sort/topn_sorter.cpp#L42) | 逐块排序，累计保留行数达到 K 后尝试整块淘汰，当前不支持落盘 |

[已有内表实验](../vs_duckdb/result/measurements.csv)使用 2500 万行、4 路并行、LIMIT 5。每种组合预热一次后测两轮，下表取中位数。

| OFFSET | K | 自动算法 | 本地归并开 | 本地归并关 |
|---:|---:|---|---:|---:|
| 19,999,990 | 19,999,995 | Full Sort | 3.07 秒 | 2.88 秒 |
| 20,000,000 | 20,000,005 | TopN Sort | 11.92 秒 | 3.56 秒 |

跨过阈值后，默认耗时约为原来的 3.88 倍，关闭本地归并后约为 1.24 倍。两条 SQL 的 OFFSET 不同，且允许 spill 时 [BE 会优先为 Full Sort 选择可落盘算子](../../be/src/exec/pipeline/pipeline_fragment_context.cpp#L1886)。即使实际写盘为零，执行路径也有差异。两组比值均不能当作补丁收益。

## 成本假设

当 N 为 2500 万、P 为 4、K 为 2100 万零 5 时，均匀分布下每路约 625 万行。每路都达不到 K，TopNSorter 无法利用候选上限整块淘汰。逐块排序可能产生更多有序段，增加归并队列维护、游标切换和排序键比较。FullSorter 合并输入块也有复制成本，需要实测两者的交叉点。

例如每路 625 万行、每块 4096 行时，逐块排序可能产生约 1526 个有序段。假设合并后每段 25 万行，则约为 25 段。这是示意计算，实际段数需要计数器验证。

## 第一步 · 在 PR 1 完成后验证剩余收益

以包含 PR 1 的同一构建为基线，记录提交号。先在默认设置下复测历史用例，通过 Profile 检查各任务 CPU 分布、路内归并耗时和 Exchange 行数，确认 PR 1 在目标用例生效。关闭本地归并仅用于隔离变量，不能代替验证 PR 1。

### 固定执行路径

复用[内表建表语句](README.md)。确认内存充足后，关闭本地归并和 spill，让两种算法使用相同的普通 Sort Source。固定同一条 SQL，仅切换强制算法。先用 EXPLAIN 和 Profile 核对实际算法、源算子及并行度。

```sql
SET enable_local_merge_sort = false;
SET enable_sql_cache = false;
SET enable_query_cache = false;
SET enable_condition_cache = false;
SET parallel_pipeline_task_num = 4;
SET enable_spill = false;

SET force_sort_algorithm = 'full';
SELECT id FROM t ORDER BY k, id LIMIT 5 OFFSET 21000000;
SET force_sort_algorithm = 'topn';
SELECT id FROM t ORDER BY k, id LIMIT 5 OFFSET 21000000;
SET force_sort_algorithm = '';
```

### 区分算法差异和 Run Size 收益

1. 固定 2500 万行，P 取 1、2、4。分别对历史两个 OFFSET 和 2100 万运行成对实验。每组预热后交替执行 ABBA、BAAB，报告中位数和轮次波动，校验结果一致且未命中缓存。正式计时与 Profile 采集分开。
2. 固定 FULL_SORT，改变 [full_sort_max_buffered_bytes](../../fe/fe-core/src/main/java/org/apache/doris/qe/SessionVariable.java#L4655)，例如 16、32、64、128 MiB，以字节传参。记录实际 Run 大小和数量。[缓冲区达到阈值后还要判断剩余容量](../../be/src/exec/sort/sorter.cpp#L278)，配置值不能直接当成 Run 大小。逐块排序另用 TOPN_SORT 测量。
3. 按 Task 记录输入行数、行宽、生成和淘汰的 Run 数、最终归并路数、合块、局部排序及归并耗时。汇总查询墙钟时间、总 CPU、峰值内存和落盘字节。缺少的计数器按需补充。检查归并节省的 CPU 能否覆盖合块拷贝和局部排序的额外成本。
4. 扩展至 5000 万和 1 亿行，覆盖小 K、深 OFFSET、无 OFFSET 的大 LIMIT、宽窄行、字符串和多列键、有序、随机及倾斜输入。最后恢复默认配置复测，单独报告启用 spill 后的执行路径和多 BE 结果。

### 是否继续

| PR 1 后的测量结果 | 决策 |
|---|---|
| 差距落在轮次波动内，或主要来自源算子、Exchange 等路径差异 | 暂停 PR 2，记录结果 |
| 固定 Run 大小已能稳定改善目标场景，其他场景无明显回退 | 优先验证简单的固定策略，暂缓自适应 |
| 不同场景下最优大小明显不同，且调整 Run 大小能重复降低总 CPU 或墙钟时间 | 进入 BE 原型验证，检查另一项指标、峰值内存和落盘开销 |

## 第二步 · 收益成立后再统一 BE 实现

[FullSorter](../../be/src/exec/sort/sorter.cpp#L330) 和 [TopNSorter](../../be/src/exec/sort/topn_sorter.cpp#L60) 已共用 `partial_sort()`、`MergeSorterState` 和最终归并逻辑。建议分两次改动，分别验证。

**先抽取公共实现，保持行为不变。** 保留逐块直排和缓冲合块两种输入方式，共用局部排序、候选裁剪和归并逻辑。沿用 FE 枚举、Thrift 协议、强制算法及 HEAP_SORT 路径。保留 FULL_SORT 的无 LIMIT、内存预留、Spill 和 OFFSET 处理，维持 TOPN_SORT 的落盘限制。两种模式分别与重构前对照，确认结果、执行路径和性能一致。

**再验证 BE 自适应 Run Size。** 每个 Task 根据实际 Block 字节数、行宽、保留的 Run 数、整段淘汰率和可用内存，在直排与实验标定的几个缓冲档位间选择。仅在 Run 边界调整后续输入，已有 Run 直接参与最终归并。累计候选不足 K 时无法判断剪枝效果，不能据此认定剪枝无效。放大缓冲前检查预留和排序临时空间，收益不明确时保持原策略。

自动模式下先在内存 TopN 路径试验。强制算法保留为固定对照，不改变现有 Spill 算子选择。原先按全局 N 或每路 N/P 选择算法的方案仅作离线对照，不给 Nereids 增加物理计划候选。

**验收**　以 PR 1 后的默认策略和最佳固定档位为对照，复跑上述矩阵。补测空输入、NULL、重复键、升降序、极大 OFFSET、无 LIMIT、强制算法及落盘回归。若自适应没有稳定的额外收益，保留更简单的实现。
