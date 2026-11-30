# 订单库 · 按门店和时段查单的复合索引试跑台

为「按门店 + 时段查单」挑选复合索引的列顺序。值班员在网页上选门店、时段和候选列顺序，
对照**同一份已提交订单快照**上加索引前后的真实执行计划与返回行数。
正式订单页另带**按 SO 单号查询的变更历史**（新增、金额、状态），详见下文。

## 快速开始

```bash
docker compose up --build
```

打开 <http://localhost:8000>。首次启动会自动建表并灌入 6 万条示例订单（约 9 成为已提交状态），
`db` 容器健康检查通过后才启动 Web 服务。

停止并清空数据：

```bash
docker compose down -v
```

可调环境变量（可写在 `.env`，参考 `.env.example`）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SEED_ORDERS` | `60000` | 示例订单总数（仅首次初始化时写入） |
| `APP_TIMEZONE` | `Asia/Shanghai` | 页面展示和时段输入的时区 |
| `WEB_WORKERS` | `2` | gunicorn worker 数 |

## 试跑做了什么

一次试跑在**单个 PostgreSQL 事务**内完成：

1. `BEGIN ISOLATION LEVEL REPEATABLE READ`，拿到试跑受理时刻的数据快照；
2. `CREATE TABLE trial_snap_<uuid> AS SELECT ... FROM orders WHERE status = 'submitted'`，
   快照只含受理时已提交的订单；
3. `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 执行目标查询，得到**加索引前**的计划与行数；
4. 在快照上 `CREATE INDEX`（按所选列顺序），`ANALYZE` 后重复同一查询，得到**加索引后**的计划与行数；
5. 两次返回行数必须一致，否则判定试跑失败；
6. 无论成功或任何一步报错，事务都 `ROLLBACK`，快照表与候选索引一并清理。

要点：

- 两次查询读取的是同一份快照、同一时段边界，返回行数一致是展示对照的前提；
- 候选索引只建在 `trial_snap_*` 临时表上，`orders` 正式表不会被加索引；
- 试跑期间可在「正式订单」页继续录入、提交，新订单写入 `orders`，不会进入已受理快照；
- 任一步失败（参数、锁、建表、建索引、查询、行数校验）页面只显示错误，不显示对照；
- 试跑用事务级 advisory lock 串行化，同一时刻只允许一个试跑。

## 页面

- **索引试跑** `/`：选门店、时段、候选列顺序 `(store_id, created_at)` 或 `(created_at, store_id)`，
  展示两栏对照：返回行数、执行/规划耗时、计划总成本、索引构建耗时、节点树和完整 JSON 计划。
- **正式订单** `/orders`：录入草稿 / 直接提交，草稿可补提交。
- **变更历史** `/orders/history?order_no=SO…`：按 SO 单号查询变更历史。也可以从「正式订单」
  页进入，再按单号搜索。

## 订单变更历史

从审计启用时（首次初始化，示例订单写入之后）起，订单的**新增、金额变更、状态变更**都会被记录，
不区分来源：网页录入/提交和运维直接执行的 SQL 一视同仁。

规则：

- 同一事务对同一笔订单只列一条，给出**第一次改动前**和**提交后**的值；
- 同一事务内的多次改动合并；新增后又在同一事务里改金额/状态，归并为一条“新增”，取提交后的值；
- 整笔事务回滚、或改动落在被回滚的保存点里，都不计；
- 已有订单在同一事务里把金额和状态改回原值，不列（只改备注也不算变更）；
- 每笔订单的历史按改动生效（事务提交）先后排列；已固化的历史行不会被后续改动改写；
- 点开一条历史可查看**同一事务还改了哪些订单**，以及它们在那次改动前后的值；
- 查询按单号大小写不敏感；单号被改过时，改名前的历史仍归在这笔订单下。

实现要点（`app/audit.sql`）：

- `orders` 上的 `AFTER INSERT OR UPDATE OF amount, status` 触发器把改动写入
  `order_change_staging`，主键 `(xact_id, order_id)`，因此同一事务同一订单只保留一行；
- 可延迟约束触发器在**提交时**把 staging 固化成 `order_change_log` 并删除 staging，
  因此保存点回滚、整事务回滚都不会留下记录；
- 历史行保存提交时的金额/状态快照，不引用 `orders` 当前值；
- 触发器以 `SECURITY DEFINER` 运行，普通应用账号只需对 `orders` 有写权限。

如需只记录启用之后的数据，不必做特殊处理：初始化写入的示例订单早于触发器创建，不会出现在历史里。

## 本地开发与测试

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

测试用 `pgserver` 在临时目录拉起一个本地 PostgreSQL，不需要 Docker。

不使用 Docker 运行（需自备 PostgreSQL，并设置 `DATABASE_URL`）：

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://orders:orders@localhost:5432/orders
python run.py
```

## 结构

```
app/
  __init__.py      Flask 应用工厂与模板过滤器
  db.py            连接、建表、示例数据初始化
  schema.sql       门店 / 正式订单表
  audit.sql        变更历史表、暂存区、提交时固化用的触发器
  orders.py        正式订单录入、提交
  history.py       按 SO 单号查询变更历史与同事务明细
  trial.py         快照 + 候选索引 + 两次 EXPLAIN 的事务式试跑
  views.py         页面路由
  templates/       试跑页、订单页、变更历史页
  static/style.css
tests/             pytest（含并发提交隔离、失败回滚、锁冲突、变更历史等用例）
docker-compose.yml / Dockerfile / gunicorn.conf.py
```
