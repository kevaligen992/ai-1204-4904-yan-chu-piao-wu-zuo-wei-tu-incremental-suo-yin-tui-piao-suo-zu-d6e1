> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 演出票务座位图增量索引与退票锁座回滚 (`ticket_seat_index`)

面向大型演出与场馆票务场景的分代座位图增量索引与高并发锁座回滚引擎。纯 Python 3.11 标准库实现（SQLite WAL + `ThreadingHTTPServer` + `unittest`），零第三方依赖，可在 Apple Silicon (arm64) 与 x86_64 容器中秒级启动。

## 架构概览

系统按有向无环图（DAG）拆分为 7 个物理隔离的领域子包，状态与版本沿 SQLite WAL 持久化存储跨模块传播：

1. `seat_delta_ingestor`：解析演出场次可售座区变更流（增/改/删/调价/视野变更），校验半开售票窗口 `[open, close)` 并过滤未来时间穿越事件。
2. `zone_posting_builder`：构建座区价格带、视野标签与无障碍属性倒排段，采用稳定指数与对数和技巧计算 BM25 词项权重。
3. `manifest_epoch_switch`：以 SQLite WAL 事务原子推进活跃世代指针，校验世代生效区间冲突并执行版本号乐观锁（CAS）。
4. `hold_tombstone_writer`：将锁座与退票撤单写入与活跃世代绑定的墓碑表，提供活跃段可见性过滤与超时释放。
5. `seat_rollback_engine`：在锁座失败或异常批次触发时原子回退活跃世代、生成回滚凭证，并校验多阶段缓存依赖图及失效陈旧缓存指纹。
6. `concert_index_reader`：严格从当前活跃世代排除墓碑后执行倒排+属性异构融合检索（RRF/Z-Score 校准 + IPS 位置纠偏）及空命中安全评测。
7. `ticketing_index_audit`：校验「初始可售 + 增量新增 - 增量删除 - 有效锁座墓碑 + 退票释放 = 实际可检索座位数」守恒关系，写入审计台账并原子导出 JSON。

## 快速运行

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 命令

```bash
# 运行端到端演示（初始建库 -> 增量发布 -> 锁座墓碑 -> 检索 -> 应急回滚 -> 审计对账）
PYTHONPATH=src python3 -m ticket_seat_index.cli demo

# 运行退化与异常边界演练（未来时间穿越、窗口冲突、陈旧乐观锁、空命中检索、缓存失效）
PYTHONPATH=src python3 -m ticket_seat_index.cli degraded

# 发布指定变更批次
PYTHONPATH=src python3 -m ticket_seat_index.cli publish --deltas sample_data/initial_seat_deltas.json --as-of 2026-06-01T10:00:00Z

# 执行活跃世代检索
PYTHONPATH=src python3 -m ticket_seat_index.cli search --query "内场 前排 无遮挡" --max-price 1280

# 触发紧急回滚（历史默认：全量作废目标版次之后的全部锁座）
PYTHONPATH=src python3 -m ticket_seat_index.cli rollback --target-epoch 1 --reason "batch_lock_timeout"

# 错价误放：系统裁定波及范围——仅撤回错价区 A1 的锁座，跨区联票自动拆单，
# 凭证按席位回传回滚结果与可再售状态；同一回滚单号重试不重复签发凭证
PYTHONPATH=src python3 -m ticket_seat_index.cli rollback \
  --target-epoch 1 --rollback-no RB-20260601-0001 \
  --scope-mode wrong-zone --wrong-zone A1 \
  --as-of 2026-06-01T13:10:00Z --reason "wrong_price_misrelease"

# 只预演波及范围裁定（不落库、不切换、不签发）
PYTHONPATH=src python3 -m ticket_seat_index.cli rollback --target-epoch 1 \
  --scope-mode wrong-zone --wrong-price-band PB_LOW --dry-run
```

回滚凭证 `RollbackVoucher` 新增 `rollback_no`、`scope_mode`、`scope_decision`（裁定码、波及座区、拆单清单、汇总计数）与 `seat_results[]`（每席 `outcome` / `resaleable` / `resale_status` / `split_order_ref` / `new_tombstone_id`）。回滚订单的世代切换、墓碑作废与拆单迁移、缓存失效、凭证落盘在同一个 SQLite 事务内完成，任一步失败整体回滚；已 `ROLLED_BACK` 的历史版次禁止再次切回。契约详见 [docs/SPEC.md](docs/SPEC.md#41-错价误放紧急回滚波及范围裁定按席位凭证与幂等)。

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m ticket_seat_index.api --host 0.0.0.0 --port 8000
```

或使用 Docker Compose（宿主端口 `18204` -> 容器端口 `8000`）：

```bash
docker compose up --build -d
curl http://127.0.0.1:18204/healthz
curl http://127.0.0.1:18204/routes
curl -s -X POST http://127.0.0.1:18204/api/rollback/execute \
  -H 'Content-Type: application/json' \
  -d '{"show_id":"SH-ARENA-20260718","target_epoch_id":1,"rollback_no":"RB-0001",
       "scope_mode":"wrong_zone","scope":{"zone_codes":["A1"]},"as_of_ts":"2026-06-01T13:10:00Z"}'
# 幂等查询已签发凭证：GET /api/rollback/orders?rollback_no=RB-0001
# 只读裁定预演：POST /api/rollback/adjudicate；凭证列表：GET /api/rollback/vouchers?show_id=...
```

## 文档索引

- 契约规格与数学定义：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
- 默认策略配置：[configs/seat_index_policy.json](configs/seat_index_policy.json)
