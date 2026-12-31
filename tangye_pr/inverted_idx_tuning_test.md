# Doris 字符串 IN 倒排索引优化与压测方案

> **版本说明**　第 1～8 节保留 Doris 4.1.5 的原始实验方案和当时的验证进度。后续[首轮收益报告](倒排索引查询内核优化.doc)记录了查询耗时降低 28.5% 的样本。该数字不能直接用于推断本分支的 P95 或第 5 项优化的收益。
>
> 本分支 `tuning-invert_idx_test` 的移植提交为 `22cb6a12ed`，CLucene 版本为 `55d614d81f`。下文源码链接指向本分支对应位置。新版通过 [TextIndexReader](../be/src/storage/index/inverted/reader/text_index_reader.cpp) 处理单词缓存、长度校验和并发相同请求的合并。模式 2 复用已打开的索引，模式 3、4 通过 [CLucene 读取层](../be/src/storage/index/inverted/clucene/spi/clucene_index_source.cpp) 直接收集行号。原版的 QueryFactory 调用、预检查顺序和日志示例仅适用于 4.1.5。第 9 节是待验证的研究计划，当前仅支持模式 0～4。

原实验基于 Doris 4.1.5，实验版标识为 `96bfdd9a13-inhint2`。

**当前进度**　E0～E3 独立实验和 E4 隔离环境功能验证已完成。默认模式 0，首次替换 FE、BE 后可逐条 SQL 切换模式。E5 真实负载压测待执行，尚无生产 P95 或写入影响结论。

## 1. 目标与边界

优先降低 U 表 `cellKey IN (...)` 在持续写入下的查询 P95 和每次查询的 Scanner CPU 消耗。保留单词缓存复用和原有 SQL 语义。不硬编码表名、字段名或省份，不调整写入、Compaction、索引格式或按 Segment 大小切换扫描策略。

## 2. 优化前的画像 SQL 对照（历史数据）

U 表为 MOW、64 Bucket。复用原 646 个不同 cellKey 的画像聚合 SQL，保留省份过滤、四个画像维度和各维度 Top N。下表为单条画像 SQL，不能代表完整 Q5。

| 指标 | A 开启倒排 | B 关闭倒排 |
|---|---:|---:|
| FE 总耗时 | 4,057 ms | 1,191 ms |
| 扫描 Segment | 1,932 | 2,153 |
| Scanner CPU 累计 | 49.81 s | 78.18 s |
| CompressedBytesRead | 约 1.50 GB | 约 5.15 GB |
| 返回分组数 | 66 | 66 |

A 的 QueryCache 命中 102,606 次，未命中 1,145,466 次，两者之和正好等于 1,932 × 646。Term 结果缓存命中率仅 8.22%，Searcher 缓存命中率却有 99.84%。优先验证重复查缓存、创建查询对象和处理倒排列表分别花了多少时间。

两次测试相隔约 5 分钟，后台合并压力和数据版本不同。3.41 倍是两次耗时的比值，不能作为优化承诺。Profile 累计计时存在并行与嵌套，不能直接相加。缓存查找次数也不能当成物理读盘次数。

## 3. E0～E3 实验与取舍

### 3.1 E0 调用链

原路径从 [IN 列谓词](../be/src/storage/predicate/in_list_predicate.h) 逐词调用 [InvertedIndexIterator](../be/src/storage/index/inverted/inverted_index_iterator.cpp)，[字符串 Reader](../be/src/storage/index/inverted/clucene/clucene_index_reader.cpp) 先查单词结果缓存，未命中再取 Searcher、创建查询对象、定位词并读取匹配行号。

原实验 CLucene（`08d45e541f`）的 TermInfosReader 已有线程局部字典枚举器。相邻词可能沿用上次位置，排序有机会减少来回定位。显式传入字典游标只在特定 Reader 和字段条件下能省去二次定位。

### 3.2 E1 字典定位与倒排读取

单 Segment、100 万行、10 万个不同词、V4，查询 646 个词，其中 64 个存在，每个存在词对应 10 个 DocID。单位为 µs/列表，越低越好。游标 8、32 分别允许最多顺序走 8、32 步再重新定位。

| 词在字典中的分布 | 无序逐词 | 仅排序 | 仅复用 TermDocs | 排序并复用 | 游标 8 | 游标 32 |
|---|---:|---:|---:|---:|---:|---:|
| 分散 | 4216 | 3350 | 3823 | 2980 | 3689 | 4681 |
| 相邻 | 3784 | 565 | 3457 | 250 | 174 | 175 |

分散组仅排序耗时下降 20.5%，排序并复用下降 29.3%。手动游标在相邻组更快，在分散组最多步进 32 次反而比无序逐词慢约 11%。原方案 P3b 暂缓。32 词分散组仅排序约为基线的 1.01 倍速度，还需在实际查询中计入排序成本。

### 3.3 E2 Bitmap 合并

每个 Segment 中，每个查询词对应一份记录匹配行号的 Bitmap。存在率是能在该 Segment 字典中找到的查询词占比，与 QueryCache 命中率无关。例如 646 个词按 10% 向下取整，64 份非空、582 份为空。若每份非空 Bitmap 有 10 行，且各词对应的行互不重叠，并集就有 640 行。

下表为合并 646 份预生成 Bitmap 的耗时，单位 µs。分块方案按原列表分组，块内剔除空集并调用 fastunion，块间再做 OR。

| 存在率 / 每份非空 Bitmap 行数及布局 | 逐项 OR | 跳过空集 | 64 个一组 | 128 个一组 |
|---|---:|---:|---:|---:|
| 10% / 1 行 | 5.86 | 5.52 | 20.13 | 12.53 |
| 50% / 10 行交错 | 355 | 355 | 68 | 45 |
| 100% / 1000 行连续 | 88 | 87 | 452 | 133 |

### 3.4 E3 决策

保留逐词 OR。分块收益随词的存在率、行数和行号分布变化，原方案 P2a、P2b 均未接入。后续若真实负载以长且交错的列表为主，再验证带内存上限的批量并集。优先把排序、公共上下文复用、直接读取和 TermDocs 复用拆成四档累加测试。

三个种子各 108 组索引和 41 组 Bitmap，另补测 8 组长列表，共 455 组通过结果校验。常规组预热两轮、轮换顺序测 11 轮，按种子取中位数后再取中位数。实验用单线程 RAMDirectory 和合成词，未计排序建表、SQL、缓存、持久化 I/O 和并发写入。**29.3% 仅适用于上述微基准，不能按 Segment 数推算 SQL 收益。**

原实验附件包括环境说明、索引与合并汇总及长列表结果，保存在原实验工作区。

## 4. E4 当前实现

| 模式 | 相对上一档的变化 | 关键行为 |
|---|---|---|
| 0 | 默认对照 | 原始无序逐词倒排查询，不构造排序列表 |
| 1 | 排序 | 有序逐词调用原 read_from_index |
| 2 | 共享公共上下文 | 一次选择 Reader，按需取一次 Searcher，复用索引键和列名转换。未命中仍逐词通过 QueryFactory 构造 MATCH_ANY 查询 |
| 3 | 直接读倒排列表 | 绕过 QueryFactory 和 DisjunctionQuery，每个未命中词新建 TermDocs，执行 seek 和 readRange |
| 4 | 复用 TermDocs | 仅对实际的 SegmentReader 在一次调用内复用，读完一个词再 seek 下一个。其他 Reader 沿用模式 3 的读取方式 |

### 4.1 生效范围与排序

- [谓词构造](../be/src/storage/predicate/in_list_predicate.h)只为去重后 2～4096 个值的普通 STRING/VARCHAR 正向 IN 准备[共享状态](../be/src/storage/index/inverted/in_list_experiment.h)。模式 0 也有这笔轻量分配。模式 1～4 首次需要时用 `std::call_once` 复制并按原始字符串字节排序，谓词副本共享只读列表。
- [批量入口](../be/src/storage/index/inverted/clucene/clucene_index_reader.cpp)按 EQUAL_QUERY 调用 select_best_reader，实际选中 STRING_TYPE 且无需相关性打分才处理。每个未命中词仍精确定位，无需假设字节顺序与 CLucene 字典顺序完全一致。
- NOT IN、运行时过滤器、分词或 BKD 等不适用路径沿用原逻辑。FE 改写或谓词未下推时可能根本到不了该入口。只看 SQL 列表长度无法判断是否生效。

### 4.2 缓存和结果正确性

1. 模式 2～4 在同一 Segment、列和谓词内按序处理整份列表，没有原草案中的 64 词分块。先按字节检查全部值的 `ignore_above`，任一超限即返回 `INVERTED_INDEX_EVALUATE_SKIPPED`，由 [SegmentIterator](../be/src/storage/segment/segment_iterator.cpp) 按原逻辑处理。
2. 保留索引文件、列名、EQUAL_QUERY、原始值组成的单词缓存键。全命中无需获取 Searcher，首次未命中才获取并持有到本次调用结束。查缓存次数仍可能接近 124.8 万。关闭结果查缓存不保证禁止写入缓存。
3. 每个未命中词单独生成 Bitmap，沿用 runOptimize 和单词缓存写入逻辑。只对私有累加器做 OR，不能把整个 IN 并集写入某个单词的缓存。全部成功后才处理 NULL 掩码并与候选集求交。中途失败不会把部分并集交给调用方，已完成的单词仍可能入缓存。
4. 可变 TermDocs 不跨 Scanner、线程或 Segment 共享。模式 4 省去重复创建读取对象的成本，仍需逐词 seek，没有实现手动字典游标。

## 5. 部署、SQL 控制与回滚

4.1.5 实验版为 Linux x86_64 AVX2 增量构建，只提供以下三个替换文件，未打完整包。

| 文件 | 目标路径 |
|---|---|
| doris_be | be/lib/doris_be |
| doris-fe.jar | fe/lib/doris-fe.jar |
| fe-common-1.2-SNAPSHOT.jar | fe/lib/fe-common-1.2-SNAPSHOT.jar |

首次部署先核对 SHA256SUMS、备份原文件并保留属主和权限。旧 JAR 放在 lib 之外。受控验证时先更新 BE，再成对更新 FE 的两个 JAR，分别重启，节点版本一致后再测。无需覆盖配置或重建索引。此后切换模式无需重启，不使用环境变量。

```sql
-- 默认会话下依次应返回 4、0，验证 Hint 仅覆盖本条语句
SELECT /*+ SET_VAR(inverted_index_in_test_mode=4) */ @@inverted_index_in_test_mode;
SELECT @@inverted_index_in_test_mode;

-- 语法示例，正式压测时在原 646 词画像 SQL 上添加 Hint
SELECT /*+ SET_VAR(inverted_index_in_test_mode=4) */ COUNT(*)
FROM example_table
WHERE cellKey IN ('cell_001','cell_002','cell_003');

-- 专用测试连接也可设置会话，结束后恢复
SET SESSION inverted_index_in_test_mode = 4;
SET SESSION inverted_index_in_test_mode = 0;
```

连接池优先使用单条 Hint，确保代理和客户端保留注释（mysql CLI 加 `--comments`）。语句结束后恢复之前的会话值。禁止 SET GLOBAL。发现错数、崩溃、内存异常或明显回退时，去掉强制开启的 Hint 并把相关会话恢复到 0。模式 0 保留倒排，`enable_inverted_index_query=false` 单独用于关闭倒排对照。若需回退二进制，停对应进程、恢复配套备份并重启。

**临时协议限制。** 为控制编译盘占用并避免大范围重编，[FE](../fe/fe-core/src/main/java/org/apache/doris/qe/SessionVariable.java) 暂借[TQueryOptions 已废弃字段 53](../gensrc/thrift/PaloInternalService.thrift)（partitioned_hash_join_rows_threshold）传递 `-0x494e0000 + 模式值`。[BE](../be/src/storage/index/inverted/clucene/clucene_index_reader.cpp) 只识别四个约定值，其余按 0 处理。旧节点无法提供完整功能。正式合入前应改用独立的可选 Thrift 字段，重新生成、编译并验证版本兼容性。

## 6. E4 功能验证结果

远程隔离单 FE、单 BE，合成 MOW 表采用 3 Bucket、V3 索引。写入 90,000 行，更新和删除后剩余 89,999 行。

| 项目 | 结果 |
|---|---|
| 模式 0～4 与关闭倒排对照 | 每档 19 个条件 × 3 种配置（常规、开启 Profile、关闭两种倒排缓存），另加 4 个客户端并发 16 次。每档 73 次，共 365 次有序 ID 列表完全一致 |
| 646 词样例 | 返回 22,018 行，冷启动后模式 4 另跑 73 次通过，并观察到复用日志 |
| 会话隔离 | 20 次并发 Hint 覆盖与恢复通过，模式 5 和 SET GLOBAL 均被拒绝 |
| 既有功能抽查 | GeoHash 已知向量返回 `ezs42` |

尚未完成全量回归、多节点滚动升级、真实画像 SQL 或持续写入压测。上述功能验证不能用来选择最快模式。

## 7. 如何判断优化是否生效

查询会话变量只能确认 FE 识别了 Hint。检查实际执行计划、Profile 和 BE 日志，排除整条 SQL 命中结果缓存。模式 2～4 共用每个 BE 进程前 10 次成功批量调用的日志额度，例如 `String IN mode=4 terms=646 misses=646 reuse=1`。misses 表示未从单词结果缓存取到的数量，不能据此推断字典存在率。reuse=1 表示选中了可复用路径。全命中无需创建 TermDocs。模式 0、1 或日志额度用完后，不能凭没有日志判定未生效。

Profile 复用现有 ScannerCpuTime、InvertedIndexQueryTime、Searcher 初始化与执行计时、QueryCache 命中及未命中、Segment 数和 CompressedBytesRead。**下表为待补的专用指标，当前版本尚未实现。** 建议按 Scanner 本地累积后汇总，避免每个 Term 打日志或更新全局原子变量。

| 建议指标 | 用途 |
|---|---|
| InListBatchCalls / InListTerms / InListFallbacks | 核对批量路径、实际 Term 数和回退次数 |
| InListSearcherAcquires / InListQueryBuilds | 区分获取 Searcher 和构造查询对象的成本 |
| InListBitmapMergeTime / InListEmptyBitmaps / InListTempPeakBytes | 判断批量合并收益及内存上限，峰值按最大值汇总 |
| InListDictSeeks / InListDictNext / InListPostingReads | 分辨真实定位、字典步进和倒排列表读取，按可观测层级命名 |

统计接入点见 [OlapReaderStatistics](../be/src/storage/olap_common.h)、[OlapScanner](../be/src/exec/scan/olap_scanner.cpp) 和 [OlapScanOperator](../be/src/exec/operator/olap_scan_operator.cpp)。无法观测真实底层 Seek 时，明确标记为接口调用次数。高频分项计时单独做采样，验证计时开销。

## 8. E5 回归与压测计划（待执行）

### 8.1 正确性先行

以 [现有 Reader 测试](../be/test/storage/segment/inverted_index_reader_test.cpp) 为入口增加单测，并补充 SQL 回归。冻结数据或使用独立静态副本，同一快照比较原路径、各阶段和关闭倒排的结果。

- 比较过滤后 mdn 集合及排序后的完整 (dim_id, dim_value, n) 元组，不能只对比返回的 66 行。
- 覆盖单值、重复值、乱序、空字符串、NULL、全不命中、部分命中、非 ASCII、超长值、去重后 1/2、646、4095/4096/4097 个词，核对实际下推及回退路径。
- 覆盖列可空、其他谓词已缩小候选集、MOW 更新删除、多个 Segment、同列多个索引、无索引、旧索引兼容读取。
- 验证全命中、全未命中和部分命中。先查 IN 再查各独立等值及不同交集的 IN，检查缓存污染。并发执行相同与不同列表，注入中途失败、取消和索引不可用，检查是否错误发布半成品。

### 8.2 性能实验顺序

1. 固定 646 个 cellKey、并发 1，先比较 0 和 1，再依次比较 1/2、2/3、3/4，最后将候选模式与 0 直接对比。若未进入目标路径，先检查谓词下推和 Reader 类型。另测原版与实验版模式 0，检查默认路径开销。
2. 逐阶段与前一模式对比，交替顺序 A/B/B/A。固定写入速率、批次、查询并发、缓存开关和数据分布。结果缓存需排除，保留相同倒排缓存配置。记录 Profile 的 Is Cached 和实际索引计数。
3. 用 32、128、256、646 个 Term，分别跑固定列表和轮换区域。先并发 1，再 5、10。每组建议预热后至少 100 次成功查询，另报超时和错误率。主测关闭 Profile，另开 Profile 对相同负载采样，避免逐词统计开销干扰延迟对比。
4. 先在静态数据上验证，再在稳定持续写入下复测。写入目标约 200 万 TPS，分档升压，分别记录实际事务数/秒、批次大小、行数/秒、写入 P95、VersionCount、Segment 数、Compaction 队列及各 BE 负载。背景负载明显不同的组单独标注和复测。
5. 最后用原 Q3/Q4/Q5 完整流程验证收益。只将实际走常量 IN 路径的 SQL 计入内核优化命中率。保留原始画像 SQL 和关闭倒排对照，不以子查询或 JOIN 代替原用例。

| 模式 | Term 数 | 并发 | Segment | P50/P95 ms | QPS | Scanner CPU s/次 | QueryCache 命中率 | BE 内存峰值 | 写入 TPS/P95 |
|---|---:|---:|---:|---|---:|---:|---:|---:|---|
| 0 基线 | 646 | 1 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 1 排序 | 646 | 1 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 2 共享上下文 | 646 | 1 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 3 直接读取 | 646 | 1 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 4 复用 TermDocs | 646 | 1 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |

### 8.3 建议验收线

以下为首轮评审建议，尚无实测结论。结果必须完全一致，不能增加错误或出现内存持续增长。以同负载模式 0 为基准，646 Term 持续写入场景目标为 P95 降低至少 20%，Scanner CPU/次不增加。32 Term 的 P95、写入吞吐和写入 P95 的不利变化控制在 5% 内。先测基线波动，若波动超过阈值，延长样本并复测后再判断。

若多个模式收益相近，优先选择改动较少的一档。若结果随词分布或缓存冷热明显变化，分组报告并保留模式 0 作为默认值。

## 9. 第 5 项研究方向：有序查询词与倒排词典跳跃求交

**研究问题**　模式 4 复用了 TermDocs，但每个未命中缓存的词仍需精确查找。能否利用一次词典定位的返回值，证明接下来一批词都不存在，从而少做几次定位？先做独立微基准。当前不新增 SQL 参数，不改索引格式或写入流程。

### 9.1 从一次查找中获取更多信息

参考 Lucene 9.12.0 的 [TermInSetQuery.SetEnum](https://github.com/apache/lucene/blob/releases/lucene/9.12.0/lucene/core/src/java/org/apache/lucene/search/TermInSetQuery.java#L235-L279) 和 [FilteredTermsEnum](https://github.com/apache/lucene/blob/releases/lucene/9.12.0/lucene/core/src/java/org/apache/lucene/index/FilteredTermsEnum.java#L197-L230)。查询词和词典都按相同规则排序。用当前查询词定位到词典中第一个大于或等于它的词，再让查询列表追上词典。双方交替向前推进。

假设一个 Segment 的当前字段只有 `A F K P Z`，查询列表为 `B C D E F G H I J K L M N O P`，均未命中缓存。

| 从哪个查询词开始 | 词典返回 | 可以确定不存在 | 读取倒排列表 |
|---|---|---|---|
| B | F | B、C、D、E | F |
| G | K | G、H、I、J | K |
| L | P | L、M、N、O | P |

这个例子将 15 次精确查找换成 3 次下界定位。仍要比较查询词、读取 3 份倒排列表并合并结果。实际加速取决于下界定位本身的成本，以及能否避免命中后再次查词典。

若查询只有 B、H、M，三次定位分别返回 F、K、P。虽然查询词全部缺失，却一次定位也省不下来。因此应统计**每次定位实际跳过的额外查询词数**，同时记录字典存在率和缓存命中率。地理相邻的网格是否在词典中相邻，需要用编码后的样本验证。

### 9.2 原型与正确性边界

1. 先在本分支的 CLucene 核对 `terms(target)` 能否返回第一个不小于目标的词，测量枚举器创建、克隆和定位成本。验证 `TermDocs::seek(TermEnum*)` 能否直接复用当前词的元数据。第 3 节的固定步数扫描曾在分散样本上退化，本次单独测量反向跳过查询词的效果。
2. 只处理同一 Segment、Reader、字段内未分词的正向字符串 IN。沿用原始缓存键，命中的位图直接合并。先在隔离原型中对剩余词求交，接入时保留逐词校验及并发请求合并。缓存全命中时不打开词典。
3. 严格使用词典的比较规则。模式 1～4 的原始字节排序用于改善局部性，第 5 项要据此排除候选词，必须证明顺序一致。先限定能证明一致的编码，其他输入回退模式 4。特别覆盖中文、补充平面字符、内嵌零字节及空串。
4. 若词典返回 D，跳过严格小于 D 的剩余查询词。相等时读取完整 Posting 并推进查询列表；大于 D 时直接用新的查询词重新定位。词典耗尽或越过当前字段时结束本字段查找。不得把异常当作词典耗尽。
5. 游标仅在一次调用内使用。保持原路径的 NULL、候选行、取消、超长词和失败处理。只允许完整单词结果进入缓存，禁止把部分并集发布给调用方。无法保证语义时从原始输入重新走安全路径。计数快速路径、打分、非 CLucene 索引继续沿用原逻辑。

### 9.3 对照实验和决策

| 维度 | 实验设计 |
|---|---|
| 对照 | 以模式 4 为直接基线，模式 0 为原始对照。独立测量下界定位、跳过查询词和命中后复用词典位置的增量效果 |
| 规模 | 32、128、646、1024、4096 个不同词。4097 个词校验回退。固定命中行数并追加缺失词，再固定列表长度改变命中行数，区分查词开销与读取、聚合开销 |
| 分布 | 词典存在率 0%、10%、50%、100%，分别构造连续缺失、随机分散和词典交错样本。补测脱敏后的真实 cellKey 分布 |
| 计数 | 每个 Segment 记录缓存未命中词数、下界定位次数、额外跳过词数、命中后二次定位次数、Posting 行数和合并耗时。接口调用次数与物理 I/O 分开统计 |
| 回归 | 逐词及最终行号集合均与基线比对，覆盖字段边界、多 Segment、冷热缓存、并发相同查询、取消和异常；再按第 8 节核对完整 SQL 结果 |
| 负载 | 沿用第 8 节交替顺序，在静态快照和持续写入下分别记录查询 P50/P95、Scanner CPU、内存峰值、写入吞吐与写入 P95 |

只有结果完全一致，且相对模式 4 的收益超过基线波动，才考虑接入实验开关。若定位减少但总耗时上升，优先排查枚举器克隆、二次定位和排序转换成本。若仅连续缺失场景获益，保留模式 4，先验证能否低成本识别适用分布。不得直接复用当前会被拒绝的模式值 5。
