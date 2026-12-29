# PR 1 · 大 TopN 在单 BE 上的本地归并

**候选标题**　`[opt](pipeline) Avoid redundant local merge for large TopN queries with local exchange`

**状态**　已复现，待实现。4 路并行、OFFSET 2100 万时，关闭本地归并后耗时从 12.68 秒降至 3.93 秒。3.22 倍是开关对照结果，补丁收益需单独验证。

建议先在 BE 选择排序源算子时做有条件的旁路，保留 Exchange 的最终有序归并。本次只验证现有开关，未修改产品代码。

## 复现与测量

沿用 [README 中的内表](README.md)和 4 核、5 GiB 查询内存、8 GiB 进程组。关闭 Profile 和结果缓存，改变 parallel_pipeline_task_num 和 OFFSET，保持 LIMIT 5。各组先开、关各预热一次，再按开关关开测量。下表取每种模式两次正式计时的中位数。36 个 ID 均通过缓存审计，同组返回值逐行一致，没有 spill 或温控暂停。[原始 CSV](measurements.csv) 中 iteration 0、1 为预热。

| 并行度 | OFFSET | 实际计划算法 | 开启 ms | 关闭 ms | 开 / 关 |
|---:|---:|---|---:|---:|---:|
|1|21000000|TopN|18769|18752|1.00|
|2|21000000|TopN|15727|7948|1.98|
|4|21000000|TopN|12676|3931|3.22|
|4|0|Heap|35.85|32.48|1.10|
|4|19999990|Full|3069|2882|1.06|
|4|20000000|TopN|11918|3559|3.35|

最后两行的本地保留上限分别为 19,999,995 和 20,000,005。开启 spill 时 Full 分支优先走 SpillSortSourceOperator，即使实际没有写盘。不能把 6% 差距解释成本地归并收益。小 LIMIT 波动范围重叠，暂不改动。

本机先按 [复测说明](../vs_duckdb/docs/reproduce.md)启动已有测试副本。在 vs_duckdb 下使用 PYTHONPATH=scripts python3 ../pr_20261229/run_probe.py 执行探针，依赖本机已有的测试库。历史计划和审计在 result/runs/mergecheck。复跑前另存该目录，探针会覆盖同名文件。正式 PR 测试需另加内表自包含回归用例。

## 调用链与证据

1. [PhysicalPlanTranslator](../../fe/fe-core/src/main/java/org/apache/doris/nereids/glue/translator/PhysicalPlanTranslator.java#L2744) 把最终 LIMIT/OFFSET 放到 Exchange，并调用 [SortNode.setMergeByExchange](../../fe/fe-core/src/main/java/org/apache/doris/planner/SortNode.java#L132)。局部 OFFSET 为 0。
2. [PipelineFragmentContext](../../be/src/exec/pipeline/pipeline_fragment_context.cpp#L1886) 按 spill 和 use_local_merge 选源算子。历史提交 aa28ab984d（#48360）用主任务取代额外队列以简化本地归并。其他任务登记 sorter，通知主任务后返回 EOS。
3. [任务 0](../../be/src/exec/operator/local_merge_sort_source_operator.cpp#L62) 通过 BlockSupplier 同步调用各个 [TopNSorter::get_next](../../be/src/exec/sort/topn_sorter.cpp#L56)。每次取块又进入 [MergeSorterState](../../be/src/exec/sort/sorter.cpp#L111) 做路内归并。长耗时包含路内 CPU 工作。
4. 最初带 Profile 的 inner3 主任务 CPU 12.08 秒，其他三路各不足 1 毫秒。inner1 关闭后四路各约 2.68–2.76 秒，最终归并约 1.64 秒。源算子合计输出由 21000005 行增至 21632160 行，说明旁路会增加缓冲和交换量。不能用单机结果直接推断跨机收益。

## 首个补丁的边界

建议在上述 BE 的 SORT_NODE 分支保留 should_spill 优先级，并把下列条件封装成可单测的判断。全部成立时使用现有 SortSourceOperatorX，否则保持原选择。

- FE 请求本地归并，算法为 TOPN_SORT，局部 offset 为 0，存在有效正 limit，明确由 Exchange 最终归并。
- 排序是该 fragment 的根节点，直接接单目的地的有序汇聚，排除窗口、分区排序、中间排序和多播。
- 明确下发 total_instances，且等于本机 local_params.size()，本机确有多路实例。不能用缺省回填的总数判断。[FE 来源](../../fe/fe-core/src/main/java/org/apache/doris/qe/runtime/ThriftPlansBuilder.java#L511)。
- 目的地确实在本机，沿用 [Channel](../../be/src/exec/exchange/vdata_stream_sender.h#L111) 的主机、端口及本地传输开关语义。无法判定或可能走远程传输时维持原路径。

只替换 source，保留原 sink、各路候选上限和接收端排序、OFFSET、LIMIT。每路前 K 行的并集足以覆盖全局前 K 行，K 为局部保留上限。相同排序键需遵守 SQL 的并列语义。避免各路独立跳过全局 OFFSET。不要新增线程、队列、Thrift 字段或重复硬编码 FE 阈值。Profile 应标明最终选择，避免只看 FE EXPLAIN 误判。

## 备选方案

- **并行生产有序 Block**。各路任务独立取块，用有界队列和 Dependency 控制预取与背压。保留本地裁剪，适合研究跨 BE 传输成本高的情况。历史 PR #48360 曾移除额外队列，重引入前需证明收益并验证取消和内存上限。
- **调整 FE 算法选择**。结合候选行占比、估计可信度、行宽和内存预算评估 Full Sort 与 TopN Sort。跨过 2000 万阈值时执行路径也发生变化，另案验证。

## 提交前验证清单

现有大 TopN 实验中 K 接近输入规模。每路行数远大于 K 时，本地裁剪可能显著减少传输量。

- [ ] 使用补丁前后同一 SQL 和默认配置复测 1、2、4 路并行度，对比耗时、CPU、峰值内存。
- [ ] 覆盖小 LIMIT、浅分页、无 OFFSET 的大 LIMIT，以及 K 占输入的 1%、10%、50%、80%、100%。
- [ ] 校验宽窄行、字符串、重复键、NULL、混合升降序、空分区和数据倾斜。
- [ ] 验证取消、提前结束和任务资源释放。
- [ ] 对比多 BE 的交换行数和字节，确认远程路径不变。若低占比或宽行退化，收窄旁路条件。
- [ ] 补充自包含的内表回归测试，核查上游最新分支及重复 PR。
