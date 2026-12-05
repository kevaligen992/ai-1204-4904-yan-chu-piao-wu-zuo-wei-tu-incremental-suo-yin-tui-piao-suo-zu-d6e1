# 演出票务座位图增量索引与退票锁座回滚 · 契约与数学规格 (`SPEC.md`)

## 1. 模块依赖拓扑（严格 DAG）

```text
M1 seat_delta_ingestor
  └── M2 zone_posting_builder
        └── M3 manifest_epoch_switch (SQLite WAL)
              ├── M4 hold_tombstone_writer (SQLite WAL)
              │     ├── M5 seat_rollback_engine (SQLite WAL)
              │     └── M6 concert_index_reader
              └── M7 ticketing_index_audit (SQLite WAL + atomic JSON)
```

所有跨模块引用仅经过公开契约（`contracts.py`）、服务门面（`service.py`）与包入口（`__init__.py`），严禁访问兄弟模块内部实现文件。

## 2. 核心数据结构契约

### 2.1 座区变更流 (`SeatDeltaEvent`)

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `event_id` | `str` | 非空、批内唯一 | 事件幂等主键 |
| `show_id` | `str` | 匹配批次 `show_id` | 演出场次编号 |
| `seat_id` | `str` | 非空 | 唯一座位标识（如 `A1-R01-S01`） |
| `op` | `DeltaOp` | `UPSERT`/`DELETE`/`PRICE_ADJUST`/`SIGHTLINE_UPDATE` | 变更动作 |
| `price_yuan` | `float` | 有限且 `>= 0` | 票面价格（元） |
| `sightline_score` | `float` | `[0.0, 1.0]` | 视野评分 |
| `event_ts` | `float` (UTC s) | `<= as_of_ts` 且 `∈ [sale_open_ts, sale_close_ts)` | 事件时间 |
| `priority_logit` | `float` | 有限实数（支持 `±500` 极端量级） | 席位先验权重 Logit |

### 2.2 半开区间约定

- **售票时段**：所有售票放票窗口采用左闭右开 `[sale_open_ts, sale_close_ts)`。右端点 `sale_close_ts` 严格归入下一相邻时段，保证相邻窗口分割事件不重不漏。
- **世代生效窗口**：每个世代声明 `[valid_from_ts, valid_to_ts)`；两区间重叠判据为 `start_a < end_b and start_b < end_a`，除 `ROLLED_BACK` 外严禁出现交集。
- **锁座墓碑有效期**：锁座生效区间为 `[created_ts, expires_ts)`，在 `query_ts >= expires_ts` 时自动退出隐藏掩码。

## 3. 核心算法与数值稳定公式

### 3.1 稳定先验归一化与 BM25 倒排权重

给定段内 $N$ 个座位的先验 Logit 向量 $x = (x_1, \dots, x_N)$ 与温度 $T > 0$，令 $m = \max_i (x_i / T)$：

$$\log Z = m + \log \sum_{i=1}^{N} \exp\left(\frac{x_i}{T} - m\right), \quad p_i = \exp\left(\frac{x_i}{T} - \log Z\right)$$

在 $x_i \in [-800, +500]$ 极端值下与 60 位 `Decimal` 参考值最大绝对误差 `< 1e-6`，无 `inf` / `nan` / `0/0`。

BM25 词项权重（含下限平滑 $\text{idf\_floor} = 0.05$）：

$$\text{IDF}(t) = \max\left(\text{idf\_floor},\; \ln\left(\frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5} + 1\right)\right)$$

$$w_{\text{BM25}}(t, d) = \text{IDF}(t) \cdot \frac{\text{tf}(t, d)\cdot(k_1 + 1)}{\text{tf}(t, d) + k_1 \cdot \left(1 - b + b \cdot \frac{|d|}{\text{avgdl}}\right)}$$

### 3.2 异构通道校准与 IPS 曝光位置纠偏

为避免无界 BM25 分数与 $[0, 1]$ 属性亲和度直接相加导致量纲垄断，检索器联合执行：

1. **通道 Z-Score 校准**：对候选集内各通道分别做 $z_c(d) = (s_c(d) - \mu_c) / \sigma_c$（$\sigma_c \le 10^{-12}$ 时置 0），对任意正数倍缩放 $\alpha > 0$ 严格保持不变。
2. **倒数秩融合（RRF）**：
   $$\text{RRF}(d) = \frac{w_{\text{bm25}}}{K + r_{\text{bm25}}(d)} + \frac{w_{\text{attr}}}{K + r_{\text{attr}}(d)}$$
3. **有界逆倾向加权（IPS）**：依据历史曝光坑位 $\text{slot} \ge 1$ 计算倾向 $p(\text{slot}) = \max(p_{\min}, \text{slot}^{-\gamma})$，仅对属性亲和度达标（$\ge 0.72$）的高质尾部座位施加对数有界纠偏系数 $1 + 0.18\ln(1/p(\text{slot}))$。

### 3.3 空命中安全评测语义

| 场景 | `eval_status` | 数值返回约定 |
|---|---|---|
| 命中集与相关集均为空 | `EMPTY_RELEVANT_AND_EMPTY_HITS` | 指标字段均为 `null`，双空标志置 `true` |
| 相关集为空、命中集非空 | `NO_RELEVANT_GROUND_TRUTH` | `precision_at_k = 0.0`，其余指标 `null` |
| 相关集非空、命中集为空 | `EMPTY_RETRIEVAL_HITS` | `ndcg/map/precision/recall/f1/pr_auc = 0.0` |
| 常规非空 | `SCORED_OK` | 返回精确 `NDCG@k`、`mAP`、`F1@k`、`PR-AUC` |

### 3.4 多阶段缓存指纹与回滚失效

缓存依赖图 `segment_postings -> attribute_stats -> query_rank_cache` 启动前强制通过 DFS 环检测；任意阶段缓存指纹由 `SHA-256(stage, code_revision, policy_hash, upstream_digest, epoch_id, tombstone_seq)` 生成。超参修改、锁座墓碑递增或紧急回滚均立即拒绝旧指纹并级联失效所有下游阶段。

## 4. 跨模块座位数守恒不变量

对任意演出场次与查询时刻 $t$：

1. **世代谱系守恒**：$\sum_{\text{ep} \in \text{lineage}} \text{added}(\text{ep}) - \sum_{\text{ep} \in \text{lineage}} \text{deleted}(\text{ep}) = |\text{segment.seat\_docs}| = \text{manifest.seat\_count}$
2. **活跃检索可见性守恒**：$|\text{segment.seat\_docs}| - |\text{effective\_holds}(\text{active\_epoch}, t)| = \text{reader.visible\_candidate\_seats}$
3. **回滚凭证完整性**：所有持久化 `RollbackVoucher` 的 SHA-256 摘要与内容重算一致；摘要载荷由签发端与审计端共用的 `rollback_voucher_digest_payload` 构造，覆盖 `rollback_no`、`scope_mode`、`seat_results` 与 `scope_decision`。

## 4.1 错价误放紧急回滚：波及范围裁定、按席位凭证与幂等

处理「错价误放」时，回滚订单以调用方提供的回滚单号 `rollback_no` 为幂等键（`rollback_vouchers.rollback_no` 上的部分唯一索引），凭证必须按席位交代回滚结果与可再售状态。

### 4.1.1 波及范围模式 (`scope_mode`)

| 模式 | 裁定语义 | 适用与代价 |
|---|---|---|
| `FULL_EPOCH_VOID` | 作废回滚区间 `(target_epoch, active_epoch]` 内全部活跃 `HOLD_LOCK` 腿 | 全量作废该版锁座，座位总数严格守恒；但会误伤正常价区观众（历史默认行为，无错价范围时 `ADJUDICATED` 回退到此） |
| `WRONG_ZONE_SELECTIVE` | 仅撤回匹配 `WrongPriceScope` 的锁腿；范围条件取并集：`zone_codes`、`price_band_codes`、半开价格区间 `[price_min_yuan, price_max_yuan)`、显式 `seat_ids`；席位画像取锁座绑定版次段（缺失时回退活跃版段） | 只撤回错价区锁座，正常价区观众不受影响；必须处理跨区联票拆单 |
| `ADJUDICATED`（默认） | 提供任一错价判据 → `WRONG_ZONE_SELECTIVE`（裁定码 `ADJUDICATED_SELECTIVE_WRONG_ZONE`）；否则 → `FULL_EPOCH_VOID`（裁定码 `ADJUDICATED_FULL_EPOCH_NO_SCOPE`） | 系统裁定入口 |

显式 `WRONG_ZONE_SELECTIVE` 但未提供任何判据时抛 `ROLLBACK_SCOPE_INVALID`。

### 4.1.2 跨区联票拆单规则

锁腿按 `order_ref` 分组，每组先按错价范围分为 `affected` / `unaffected`：

1. **整单都在错价范围**：全部腿按 `WRONG_ZONE_LOCK_VOIDED` 作废，席位恢复可再售。
2. **整单都在正常价区**：原墓碑随旧版次关闭，另在恢复目标版次插入迁移锁（确定性 `tombstone_id = rb-mig-{rollback_no}-{原tombstone_id}`，`order_ref` 不变），结果码 `VALID_ZONE_LOCK_PRESERVED`，`resaleable=false`。
3. **跨区联票（同时含两类腿）**：生成拆单子单号 `{original_order_ref}-SPLIT-01`；错价腿结果码 `CROSS_ZONE_SPLIT_VOID_LEG`（`resaleable=true`），正常腿结果码 `CROSS_ZONE_SPLIT_PRESERVE_LEG`（`resaleable=false`，新锁 `tombstone_id = rb-split-{rollback_no}-{原tombstone_id}`、`order_ref=拆单号`，绑定目标版次，有效期取 `max(原expires, rollback_ts + default_ttl)`）。

### 4.1.3 凭证按席位结构 (`SeatRollbackResult`)

每条被处置锁腿产出一条记录：`seat_id`、`outcome`（上述结果码）、`resaleable` 布尔与 `resale_status`（`RESALEABLE` / `NOT_RESALEABLE_HELD`）、`zone_code/zone_label/price_yuan/price_band`（锁座绑定版次画像）、`order_ref`、`original_tombstone_id`、`split_order_ref`、`new_tombstone_id`、`epoch_id`、`lock_effective_at_rollback`、`detail`；`to_dict()` 同时输出别名键 `rollback_result` 与 `resellable`。凭证 `scope_decision` 另含 `ruling_code/ruling/criteria/affected_zone_codes/split_orders/rebind_plans/summary` 与全部 `seat_results`。`resaleable` 的最终判定为「该席位存在于恢复目标段且没有为其生成保留锁计划」。

### 4.1.4 原子性、终态版次与幂等

- **单事务切换**：回滚订单的校验（CAS `expected_version`、目标严格更早、目标存在、终态守卫）→ 段加载与纯函数裁定 → 指针/版次状态推进 → 区间墓碑批量作废 → 拆单/迁移锁插入 → 缓存指纹失效 → 凭证插入，全部在同一个 SQLite `BEGIN IMMEDIATE` 事务内；任一步失败即 `ROLLBACK`，活跃版次指针、`index_epochs.status`、`seat_tombstones`、`rollback_vouchers` 均保持尝试前原样（已由故障注入回归测试验证）。
- **版次终态**：目标版次状态为 `ROLLED_BACK` 时拒绝切回，抛 `ROLLED_BACK_EPOCH_NOT_REACTIVATABLE`（HTTP 映射 409）；该守卫在协调器 `prepare_revert_conn` 中，直接调用 `revert_to_epoch` 与回滚订单入口同样生效。
- **回滚单号幂等**：同一 `rollback_no` 的重试在执行前命中已持久化凭证并原样返回（`voucher_id/voucher_digest` 不变），不重复切换、不重复签发、不重复插入拆单锁；并发竞态由 `rollback_no` 唯一索引兜底并回读已签发凭证。失败事务不留下凭证，同一单号可在故障排除后重新执行。
- **守恒衔接**：选择性回滚后，审计只统计活跃目标版次上的有效墓碑；拆单/迁移锁使正常价区腿继续隐藏，错价腿作废后其席位重新进入可见候选，`segment_seat_count - effective_holds(active_epoch, t) = visible_candidate_seats` 仍然成立。

## 5. 退化原因码表

- `FUTURE_TIME_LEAKAGE`：事件时间超过因果截断时间 `as_of_ts`
- `AT_OR_AFTER_SALE_WINDOW_CLOSE` / `BEFORE_SALE_WINDOW_OPEN` / `INVALID_SALE_WINDOW`：违反半开售票窗口约定
- `EFFECTIVE_WINDOW_OVERLAP`：世代生效窗口与已有非回滚世代冲突
- `STALE_VERSION_CONFLICT`：乐观锁 `expected_version` 与当前 `version_no` 不匹配
- `SEAT_ALREADY_HELD` / `IDEMPOTENT_REPLAY`：同座并发锁座冲突或幂等重放
- `CACHE_GRAPH_CYCLE` / `STALE_FINGERPRINT_INVALIDATED`：缓存图成环或上游变更导致指纹失效
- `ROLLED_BACK_EPOCH_NOT_REACTIVATABLE`：回滚目标是已废止的 `ROLLED_BACK` 历史版次，终态不可再次切回（HTTP 409）
- `ROLLBACK_SCOPE_INVALID`：`WRONG_ZONE_SELECTIVE` 模式缺少任一错价判据，或 scope 模式别名无法识别（HTTP 400）
