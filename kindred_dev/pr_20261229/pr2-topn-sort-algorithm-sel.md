# PR 2 · TopN 排序算法选择

**候选标题**　`[opt](sort) Improve TopN sort algorithm selection based on estimated input cardinality`

**状态**　方案待验证，尚未修改内核。优先验证在候选集接近输入规模时，改用 Full Sort 能否稳定降低归并开销。与 [PR 1 本地归并优化](pr1-local-merge.md) 分开评估。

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

## 三个候选方案

### A. FE 按输入基数保守选择

优先做最小实验。在当前会选择 TOPN_SORT 的分支中，仅当输入行数估计可靠且 K ≥ N 时尝试 FULL_SORT。保留强制算法、运行时谓词、无 LIMIT 及小 K 的原有优先级。统计缺失、估计失真或无法安全计算 K 时保持原策略。

从 [PhysicalPlanTranslator](../../fe/fe-core/src/main/java/org/apache/doris/nereids/glue/translator/PhysicalPlanTranslator.java#L2682) 检查物理 TopN 子节点的统计信息，避免误用 LIMIT 裁剪后的输出行数。核对 setLimit、setOffset 等触发重算的时机及整数溢出处理。此方案不会覆盖上面 K 小于全局 N 的例子，适合作为基线。

### B. 按单实例输入规模选择

重点研究 R = K / (N / P)。若 N 和 P 的统计范围一致、分布较均匀且估计可靠，R ≥ 1 时尝试 FULL_SORT。上述例子 R 约为 3.36，能覆盖方案 A 漏掉的并行场景。首次实验只改变原 TOPN_SORT 分支。

```text
保留原有算法选择结果
若用户强制指定算法，或原结果不是 TOPN_SORT，返回原结果
若输入基数、实例数或分布估计不可靠，返回原结果
若 K >= 估计每路输入行数，尝试 FULL_SORT
否则返回原结果
```

P 需考虑 BE 分布、Fragment 实例数、Bucket、Gather 和 Local Exchange。不能直接套用会话并行度。先查 FE 在决策阶段能否取得可信的 P，若只能在调度后获得，则单独评估 BE 决策的可行性。数据倾斜时均值可能低估最重实例的负载。

### C. BE 运行时自适应

记录已接收行数、保留行数、淘汰块数、块大小、行宽、内存和有序段数量。评估在 TopNSorter 内合并若干小块再排序，降低归并路数。累计输入不足 K 时无法观察淘汰效果，不能据此永久切换策略。需要独立处理内存预留、状态切换和 spill，建议另案推进。

## 验证计划

复用 [PR 1 内表建表语句](README.md)。固定同一数据、SQL 和并行度，仅切换强制算法。先禁用本地归并和缓存，分开测试允许与禁止 spill 的场景。关闭 spill 时先确认内存余量。

```sql
SET enable_local_merge_sort = false;
SET enable_sql_cache = false;
SET enable_query_cache = false;
SET enable_condition_cache = false;
SET parallel_pipeline_task_num = 4;
SET enable_spill = true;

SET force_sort_algorithm = 'full';
SELECT id FROM t ORDER BY k, id LIMIT 5 OFFSET 21000000;
SET force_sort_algorithm = 'topn';
SELECT id FROM t ORDER BY k, id LIMIT 5 OFFSET 21000000;
SET force_sort_algorithm = '';
```

- 首轮固定 N 为 2500 万，P 取 1、2、4，围绕 2000 万阈值与 2100 万候选数对照。逐组核实 EXPLAIN 和实际算子。两端分别预热，按 ABBA、BAAB 测量，校验结果和缓存审计。
- 覆盖 N 为 5000 万、1 亿，K 为 100 万、500 万、1000 万、2000 万、2400 万。选择代表性组合，加入无 OFFSET 的大 LIMIT、小 K 和倾斜分布。
- 扩展至整数、浮点、字符串、单列与多列、宽窄行、随机、有序、逆序和重复键。覆盖未知统计、NULL、空输入、极大 OFFSET 和溢出边界。
- 记录墙钟、CPU、峰值内存、局部排序、合块、归并时间、有序段数、淘汰块数及 spill 字节。Profile 诊断与正式计时分离，缺少的计数器按需补充。
- 在默认本地归并设置下复验，并核查多 BE 行为、内存回退及上游重复工作。若固定路径后收益不稳定，优先处理 PR 1，暂缓修改 FE 规则。

**决策原则**　先找到可重复的性能交叉点，再决定采用 A 或 B。保留统计不可靠时的回退路径，避免仅平移 2000 万阈值或引入未经验证的固定比例。
