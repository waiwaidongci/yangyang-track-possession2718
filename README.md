# 轨道换枕施工窗口预留

岩岑轨道工区夜间施工编排岗的纯后端工作流。班组用换枕数、推运距离和道床积水推定窗口，平均工时覆盖不了整点交接的晚完工风险。交接目标分位的预留分钟数、工期余量和需重新拆段的施工单。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18258/healthz
curl --fail http://127.0.0.1:18258/api/workflow
```

直接访问 API 使用端口 19258，通过网关使用 18258，PostgreSQL 映射至 17758。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `track-possession-w40.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载，`python -m scripts.reservation_demo` 可跑一遍换枕单预留与停工补录的端到端演示。密码 `Local-track-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/sleeper-work-orders` 定位 `track-possession-w40.csv`。自有批次通过 `POST /api/sleeper-work-orders` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/sleeper-work-orders/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 分位数回归 指标 `pinball_holdout`。门槛为 ≤ 15，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18258/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-track-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 下游接口

批准后可从 `GET /api/runs/{id}/release/work-plan` 获取分流后的交班计划。下游可按 `mode=all|routine|review` 筛选，并以 `limit` 和 `offset` 分页。每次分页都返回发布批次 SHA-256。

## 交班换枕单预留

`/api/sleeper-work-orders/reservations` 在一批历史换枕观测上维护交班换枕单。历史行要么已完工（给 `actual_minutes`），要么交接时仍未完工，只知已用工时（给 `worked_minutes`）；后者按右删失处理，作为实耗的下界进入分位数回归，不再只用完工样本。

1. 分析员 `POST /api/sleeper-work-orders/reservations` 用 `name`、`sample`（历史行）、`orders`（待签的换枕单，给出换枕数、推运距离、积水）开账本，可选 `target_quantile` 与 `work_limit_minutes`（现有工时上限，默认 220 分钟）。同名重复开账返回同一账本。
2. 每张换枕单只有在**预留档稳定**时才签发：把删失行分别钉在已用工时下界、拟合中心点、现有工时上限三处重估，只有三个结果落在同一 5 分钟档才 `issued`；否则停在 `waiting` 继续等。签发把档位写进 `reserved_minutes` 与 `signed_tier`，并把依据（三处预测、各自档位）存入 `basis`。
3. 晚到的停工记录走 `POST /api/sleeper-work-orders/reservations/{id}/stoppages/{ref}`：`reported_minutes` 为上报实耗，`misreported_minutes` 为其中误计工时；扣去误计工时（不低于已用工时与 5 分钟下限）后写回该行实耗。全部未接的换枕单先 `paused`（暂停接单）再按新样本重估：同档 `resume` 恢复原签发、换档 `resign` 重签（`revision` 加一）、档位不定则继续 `waiting`。
4. 接单走 `POST /api/sleeper-work-orders/reservations/{id}/orders/{ref}/accept`：只接受 `issued` 的单，并把当时档位与依据冻结为 `accepted_tier`/`accepted_basis`。已接的单此后不随重估改变，交接时按原档交出。
5. 补录与接单并发时按账本行锁串行化，谁先提交谁决定顺序；已接的单照原档交班。接单重试复用 `Idempotency-Key` 不会重复占单，回读原档与依据；同键用于别的操作返回 409。
6. `GET /api/sleeper-work-orders/reservations`、`GET /api/sleeper-work-orders/reservations/{id}`、`GET /api/sleeper-work-orders/reservations/{id}/events` 分别列出账本、回读账本（含 `handover` 交接清单）与按序入账事件。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `sleeper_count` | 5–250 |
| `haul_distance_m` | 0–1200 |
| `water_depth_cm` | 0–60 |
| `actual_minutes` | 5–600 |

调优字段为 `target_quantile`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本；`occupancy.py` 实现删失分位数回归与三处重估签发，`reservations.py` 实现换枕单账本状态机。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束，`003_reservations.sql` 增加换枕单账本、样本与入账事件。角色、作业状态、审核及换枕单状态枚举同时见 `backend/src/enums.py`。
- `backend/tests/test_reservation_domain.py`、`test_reservation_api.py`、`test_reservation_concurrency.py` 覆盖删失重估、晚到补录暂停/恢复/重签、已接冻结、并发顺序与幂等重试。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。测试依赖另见 `backend/requirements-dev.txt`，在 `backend/` 执行 `pytest tests`（Redis 由 `fakeredis` 替身接管，`DATABASE_URL` 指向真实 PostgreSQL）。

License: MIT
