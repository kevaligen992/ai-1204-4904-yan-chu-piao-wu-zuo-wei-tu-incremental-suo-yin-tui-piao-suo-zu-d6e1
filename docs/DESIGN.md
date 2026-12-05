# 系统设计文档 · 演出票务座位图增量索引与退票锁座回滚（`ticket_seat_index`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向演出票务可售座区变更流，实现因果防穿越解析、数值稳定 BM25 倒排段构建、SQLite WAL 原子世代切换（含窗口冲突拦截与乐观锁）、世代绑定锁座/退票墓碑过滤、紧急回滚凭证与多阶段缓存指纹失效、RRF/Z-Score + IPS 异构检索融合及跨模块座位数守恒对账。
- 使用者与场景：票务搜索与库存平台工程师在大型演出开票放票、高并发锁座退票及异常批次紧急回滚场景下，验证分代检索一致性、排序校准稳定性与库存守恒。
- **业务对象与输出**：对象：演出场次可售座区变更流与分代倒排索引段；结果：原子可售座区检索视图与锁座失败紧急回滚凭证
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 座区变更流解析与防穿越过滤 | 解析增删改与调价事件流、校验半开售票窗口并隔离未来穿越事件 | `POST /api/deltas/ingest` | `src/ticket_seat_index/seat_delta_ingestor/contracts.py` `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py` `src/ticket_seat_index/seat_delta_ingestor/service.py` | `tests/test_seat_delta_ingestor.py` |
| 座区倒排段构建与稳定统计 | 构建价格带/视野标签倒排段并计算最大偏移稳定 BM25 与先验权重 | `POST /api/segments/build` | `src/ticket_seat_index/zone_posting_builder/contracts.py` `src/ticket_seat_index/zone_posting_builder/inverted_segment.py` `src/ticket_seat_index/zone_posting_builder/service.py` | `tests/test_zone_posting_builder.py` |
| 分代清单原子切换与乐观锁 | 在 SQLite WAL 事务内原子推进活跃世代、拦截窗口冲突与陈旧提交 | `POST /api/epochs/publish` | `src/ticket_seat_index/manifest_epoch_switch/contracts.py` `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py` `src/ticket_seat_index/manifest_epoch_switch/service.py` | `tests/test_manifest_epoch_switch.py` |
| 锁座退票墓碑与可见性过滤 | 将锁座与退票撤单绑定到活跃世代并输出活跃段可见性掩码 | `POST /api/tombstones/hold` | `src/ticket_seat_index/hold_tombstone_writer/contracts.py` `src/ticket_seat_index/hold_tombstone_writer/tombstone_registry.py` `src/ticket_seat_index/hold_tombstone_writer/service.py` | `tests/test_hold_tombstone_writer.py` |
| 应急回滚与缓存指纹失效 | 原子回退活跃世代指针、作废回滚世代墓碑、检环并失效陈旧缓存指纹 | `POST /api/rollback/execute` | `src/ticket_seat_index/seat_rollback_engine/contracts.py` `src/ticket_seat_index/seat_rollback_engine/rollback_executor.py` `src/ticket_seat_index/seat_rollback_engine/service.py` | `tests/test_seat_rollback_engine.py` |
| 活跃世代检索与异构融合评测 | 严格按活跃世代去墓碑检索，执行 RRF/Z-Score+IPS 融合及空命中安全评测 | `POST /api/search/query` | `src/ticket_seat_index/concert_index_reader/contracts.py` `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py` `src/ticket_seat_index/concert_index_reader/service.py` | `tests/test_concert_index_reader.py` |
| 跨模块守恒对账与台账导出 | 核验世代谱系加减、活跃墓碑、回滚凭证签名与检索可见座位数守恒 | `POST /api/audit/reconcile` | `src/ticket_seat_index/ticketing_index_audit/contracts.py` `src/ticket_seat_index/ticketing_index_audit/conservation_auditor.py` `src/ticket_seat_index/ticketing_index_audit/service.py` | `tests/test_ticketing_index_audit.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 | 售票时段交界点 `12:00:00Z` 同时落在上下半场边界；直觉处理易导致：两端闭区间导致边界放票事件被两个窗口重复计入 | 强制采用左闭右开 `[sale_open_ts, sale_close_ts)` 并校验相邻窗口无重无漏分桶 | `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py:20` | `tests/test_seat_delta_ingestor.py::TestSeatDeltaIngestor::test_half_open_sale_window_boundary_partition` |
| 版本生效时间窗重叠控制 | 两个非回滚索引世代声明了交叠生效时间窗口；直觉处理易导致：同一场次同时存在两版有效清单，检索读取哪个版本取决于查询顺序 | 在 WAL 发布事务中对全部非 `ROLLED_BACK` 世代做半开区间重叠检测并拒绝冲突提交 | `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py:31` | `tests/test_manifest_epoch_switch.py::TestManifestEpochSwitch::test_overlapping_effective_windows_rejected` |
| 并发更新乐观锁冲突拦截 (并发发布携带陈旧 `expected_version` 覆盖新世代) | 后写无条件覆盖活跃指针，导致刚发布的增量放票或回滚静默丢失 | 在 `BEGIN IMMEDIATE` 事务中执行 CAS 乐观锁校验，版本不匹配立即抛出 `StaleVersionError` | `src/ticket_seat_index/manifest_epoch_switch/epoch_coordinator.py:149` | `tests/test_manifest_epoch_switch.py::TestManifestEpochSwitch::test_stale_version_optimistic_lock_rejected` |
| 极端得分数值溢出稳定性 | 席位先验权重 Logit 达 `±500` 或 `-800` 极端值；直觉处理易导致：直接 `math.exp(x)` 上溢 `OverflowError`/`inf` 或全下溢 `0/0` 产生 `NaN` | 采用最大偏移 `stable_logsumexp` 与 `stable_softmax_weights`，相对 60 位 `Decimal` 参考误差 `<1e-6` | `src/ticket_seat_index/zone_posting_builder/inverted_segment.py:23` | `tests/test_zone_posting_builder.py::TestZonePostingBuilder::test_extreme_logits_stable_softmax_and_logsumexp` |
| 时序防穿越与折外隔离 (变更流混入晚于快照截断时间 `as_of_ts` 的未来放票事件) | 全量先算座区均价与统计量再过滤，造成未来库存信息提前穿越进当前特征 | 解析期按 `event_ts > as_of_ts` 立即隔离记 `FUTURE_TIME_LEAKAGE`，统计量仅在因果历史子集计算 | `src/ticket_seat_index/seat_delta_ingestor/delta_stream_parser.py:85` | `tests/test_seat_delta_ingestor.py::TestSeatDeltaIngestor::test_future_time_leakage_quarantined_and_stats_invariant` |
| 空集与零正样本安全评测 | 冷门查询无命中或标注相关座位为空集；直觉处理易导致：直接计算 `NDCG/mAP/F1` 触发 `ZeroDivisionError` 或给全负样本返回虚假高分 | 显式区分 `EMPTY_RELEVANT_AND_EMPTY_HITS`/`NO_RELEVANT_GROUND_TRUTH`/`EMPTY_RETRIEVAL_HITS` 三类状态码 | `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py:203` | `tests/test_concert_index_reader.py::TestConcertIndexReader::test_empty_hit_and_empty_relevant_eval_safe_without_zero_division` |
| 多路异构分数融合与位置纠偏 | BM25 分数与 `[0,1]` 属性分直接相加且忽略首屏曝光位置偏置；直觉处理易导致：放大 BM25 量纲即垄断排序，低曝光尾部优质座区被首屏坑位压制 | 使用通道 Z-Score 校准 + RRF 秩融合保障尺度不变性，并结合有界 IPS 倾向权重提升高质尾部席位 | `src/ticket_seat_index/concert_index_reader/hybrid_ranker.py:146` | `tests/test_concert_index_reader.py::TestConcertIndexReader::test_heterogeneous_scale_invariance_under_constant_bm25_multiplier` |
| 版本与参数变更缓存自动失效 | 多阶段索引缓存图存在环或修改 BM25/墓碑后静默复用陈旧缓存；直觉处理易导致：拓扑求值死循环，或调参/回滚后检索仍命中旧世代排序缓存导致错卖 | DFS 检测阶段环并抛 `CacheGraphCycleError`；以代码版本+策略哈希+上游摘要+世代+墓碑序号构造指纹并级联失效 | `src/ticket_seat_index/seat_rollback_engine/rollback_executor.py:185` | `tests/test_seat_rollback_engine.py::TestSeatRollbackEngine::test_config_change_invalidates_stale_cache_and_downstream` |

## 4. 核心不变式与一致性约束

- **库存谱系守恒**：活跃世代根到叶路径累计 `added - deleted` 必须严格等于当前不可变段座位数与清单 `seat_count`。
- **锁座可见性守恒**：`segment_seat_count - effective_hold_tombstones(active_epoch, t)` 必须严格等于检索服务返回的 `visible_candidate_seats`。
- **回滚凭证防篡改**：每次紧急回滚落盘的 `RollbackVoucher` 均受 SHA-256 签名保护，审计模块重算校验任一字段篡改即标 `conserved = false`。

## 5. 运行边界与非目标范围

- 当前为单机 SQLite WAL 分代索引与 `ThreadingHTTPServer` 实现，不包含跨机房分布式共识复制协议（如 Raft）与外部支付网关真实扣款回调。
