# 架构与核心设计 · 演出票务座位图增量索引与退票锁座回滚 (`ticket_seat_index`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：面向演出票务可售座区变更流，实现因果防穿越解析、数值稳定 BM25 倒排段构建、SQLite WAL 原子世代切换（含窗口冲突拦截与乐观锁）、世代绑定锁座/退票墓碑过滤、紧急回滚凭证与多阶段缓存指纹失效、RRF/Z-Score + IPS 异构检索融合及跨模块座位数守恒对账。
- **业务场景**：票务搜索与库存平台工程师在大型演出开票放票、高并发锁座退票及异常批次紧急回滚场景下，验证分代检索一致性、排序校准稳定性与库存守恒。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `座区变更流解析与防穿越过滤` | 解析增删改与调价事件流、校验半开售票窗口并隔离未来穿越事件 | `src/ticket_seat_index/seat_delta_ingestor/contracts.py` `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py` `src/ticket_seat_index/seat_delta_ingestor/service.py` | `tests/test_seat_delta_ingestor.py` |
| `座区倒排段构建与稳定统计` | 构建价格带/视野标签倒排段并计算最大偏移稳定 BM25 与先验权重 | `src/ticket_seat_index/zone_posting_builder/contracts.py` `src/ticket_seat_index/zone_posting_builder/inverted_segment.py` `src/ticket_seat_index/zone_posting_builder/service.py` | `tests/test_zone_posting_builder.py` |
| `分代清单原子切换与乐观锁` | 在 SQLite WAL 事务内原子推进活跃世代、拦截窗口冲突与陈旧提交 | `src/ticket_seat_index/manifest_epoch_switch/contracts.py` `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py` `src/ticket_seat_index/manifest_epoch_switch/service.py` | `tests/test_manifest_epoch_switch.py` |
| `锁座退票墓碑与可见性过滤` | 将锁座与退票撤单绑定到活跃世代并输出活跃段可见性掩码 | `src/ticket_seat_index/hold_tombstone_writer/contracts.py` `src/ticket_seat_index/hold_tombstone_writer/tombstone_registry.py` `src/ticket_seat_index/hold_tombstone_writer/service.py` | `tests/test_hold_tombstone_writer.py` |
| `应急回滚、波及范围裁定与凭证签发` | 单事务原子回退活跃世代指针；按错价范围裁定波及面（全量作废 vs 错价区选择性撤回），跨区联票按 `order_ref` 拆单并把正常腿迁移/拆入恢复版次；凭证按席位交代结果与可再售状态；回滚单号幂等；`ROLLED_BACK` 版次终态禁切；检环并失效陈旧缓存指纹 | `src/ticket_seat_index/seat_rollback_engine/contracts.py` `src/ticket_seat_index/seat_rollback_engine/scope_adjudicator.py` `src/ticket_seat_index/seat_rollback_engine/rollback_executor.py` `src/ticket_seat_index/seat_rollback_engine/service.py` | `tests/test_seat_rollback_engine.py` `tests/test_rollback_scope_adjudication.py` |
| `活跃世代检索与异构融合评测` | 严格按活跃世代去墓碑检索，执行 RRF/Z-Score+IPS 融合及空命中安全评测 | `src/ticket_seat_index/concert_index_reader/contracts.py` `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py` `src/ticket_seat_index/concert_index_reader/service.py` | `tests/test_concert_index_reader.py` |
| `跨模块守恒对账与台账导出` | 核验世代谱系加减、活跃墓碑、回滚凭证签名与检索可见座位数守恒 | `src/ticket_seat_index/ticketing_index_audit/contracts.py` `src/ticket_seat_index/ticketing_index_audit/conservation_auditor.py` `src/ticket_seat_index/ticketing_index_audit/service.py` | `tests/test_ticketing_index_audit.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 售票时段交界点 `12:00:00Z` 同时落在上下半场边界：强制采用左闭右开 `[sale_open_ts, sale_close_ts)` 并校验相邻窗口无重无漏分桶 | `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py:20` | `tests/test_seat_delta_ingestor.py::TestSeatDeltaIngestor::test_half_open_sale_window_boundary_partition` |
| INV-02 | 两个非回滚索引世代声明了交叠生效时间窗口：在 WAL 发布事务中对全部非 `ROLLED_BACK` 世代做半开区间重叠检测并拒绝冲突提交 | `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py:31` | `tests/test_manifest_epoch_switch.py::TestManifestEpochSwitch::test_overlapping_effective_windows_rejected` |
| INV-03 | 并发发布携带陈旧 `expected_version` 覆盖新世代：在 `BEGIN IMMEDIATE` 事务中执行 CAS 乐观锁校验，版本不匹配立即抛出 `StaleVersionError` | `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py:149` | `tests/test_manifest_epoch_switch.py::TestManifestEpochSwitch::test_stale_version_optimistic_lock_rejected` |
| INV-04 | 席位先验权重 Logit 达 `±500` 或 `-800` 极端值：采用最大偏移 `stable_logsumexp` 与 `stable_softmax_weights`，相对 60 位 `Decimal` 参考误差 `<1e-6` | `src/ticket_seat_index/zone_posting_builder/inverted_segment.py:23` | `tests/test_zone_posting_builder.py::TestZonePostingBuilder::test_extreme_logits_stable_softmax_and_logsumexp` |
| INV-05 | 变更流混入晚于快照截断时间 `as_of_ts` 的未来放票事件：解析期按 `event_ts > as_of_ts` 立即隔离记 `FUTURE_TIME_LEAKAGE`，统计量仅在因果历史子集计算 | `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py:85` | `tests/test_seat_delta_ingestor.py::TestSeatDeltaIngestor::test_future_time_leakage_quarantined_and_stats_invariant` |
| INV-06 | 冷门查询无命中或标注相关座位为空集：显式区分 `EMPTY_RELEVANT_AND_EMPTY_HITS`/`NO_RELEVANT_GROUND_TRUTH`/`EMPTY_RETRIEVAL_HITS` 三类状态码 | `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py:203` | `tests/test_concert_index_reader.py::TestConcertIndexReader::test_empty_hit_and_empty_relevant_eval_safe_without_zero_division` |
| INV-07 | BM25 分数与 `[0,1]` 属性分直接相加且忽略首屏曝光位置偏置：使用通道 Z-Score 校准 + RRF 秩融合保障尺度不变性，并结合有界 IPS 倾向权重提升高质尾部席位 | `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py:146` | `tests/test_concert_index_reader.py::TestConcertIndexReader::test_heterogeneous_scale_invariance_under_constant_bm25_multiplier` |
| INV-08 | 多阶段索引缓存图存在环或修改 BM25/墓碑后静默复用陈旧缓存：DFS 检测阶段环并抛 `CacheGraphCycleError`；以代码版本+策略哈希+上游摘要+世代+墓碑序号构造指纹并级联失效 | `src/ticket_seat_index/seat_rollback_engine/rollback_executor.py:185` | `tests/test_seat_rollback_engine.py::TestSeatRollbackEngine::test_config_change_invalidates_stale_cache_and_downstream` |
| INV-09 | 错价误放回滚在「全量作废误伤正常价区」与「仅撤错价区需拆跨区联票」之间裁定波及范围：纯函数裁定器按 `WrongPriceScope` 分类锁腿，跨区 `order_ref` 分组拆单（错价腿作废可再售、正常腿生成 `-SPLIT-01` 子单并以确定性新墓碑绑定恢复版次），凭证逐席输出 `outcome/resaleable/resale_status` | `src/ticket_seat_index/seat_rollback_engine/scope_adjudicator.py` | `tests/test_rollback_scope_adjudication.py::RollbackScopeScenario::test_cross_zone_combined_order_is_split_with_new_sub_order_and_rebound_lock` |
| INV-10 | 回滚切换任一步失败都不得留下半切换状态：校验、世代推进、墓碑作废/拆单迁移、指纹失效与凭证插入共用一个 `BEGIN IMMEDIATE` 事务，异常整体回滚（活跃版次/锁座/凭证原样）；同一 `rollback_no` 重试命中已签发凭证直接返回，唯一索引兜底并发重复 | `src/ticket_seat_index/seat_rollback_engine/service.py` | `tests/test_rollback_scope_adjudication.py::RollbackScopeScenario::test_failure_during_switch_keeps_epoch_locks_and_vouchers_untouched` `tests/test_rollback_scope_adjudication.py::RollbackScopeScenario::test_same_rollback_no_retry_returns_same_credential_without_duplicates` |
| INV-11 | 已回滚废止的历史版次是终态：`prepare_revert_conn` 对目标 `ROLLED_BACK` 状态抛 `ROLLED_BACK_EPOCH_NOT_REACTIVATABLE`（HTTP 409），直接 `revert_to_epoch` 与回滚订单入口均不可再次切回 | `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py` | `tests/test_rollback_scope_adjudication.py::RollbackScopeScenario::test_rolled_back_historical_epoch_cannot_be_switched_back` |
