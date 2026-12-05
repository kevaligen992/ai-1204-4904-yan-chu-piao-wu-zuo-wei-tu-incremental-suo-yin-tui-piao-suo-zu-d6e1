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
3. **回滚凭证完整性**：所有持久化 `RollbackVoucher` 的 SHA-256 摘要与内容重算一致。

## 5. 退化原因码表

- `FUTURE_TIME_LEAKAGE`：事件时间超过因果截断时间 `as_of_ts`
- `AT_OR_AFTER_SALE_WINDOW_CLOSE` / `BEFORE_SALE_WINDOW_OPEN` / `INVALID_SALE_WINDOW`：违反半开售票窗口约定
- `EFFECTIVE_WINDOW_OVERLAP`：世代生效窗口与已有非回滚世代冲突
- `STALE_VERSION_CONFLICT`：乐观锁 `expected_version` 与当前 `version_no` 不匹配
- `SEAT_ALREADY_HELD` / `IDEMPOTENT_REPLAY`：同座并发锁座冲突或幂等重放
- `CACHE_GRAPH_CYCLE` / `STALE_FINGERPRINT_INVALIDATED`：缓存图成环或上游变更导致指纹失效
