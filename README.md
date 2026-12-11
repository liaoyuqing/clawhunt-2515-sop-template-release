# SOP 模板版本发布、停用与实例版本隔离（S3-SOP-004）

FastAPI + SQLAlchemy 2 + Alembic + PostgreSQL 16（pgvector 服务器）实现。
核心约束：模板版本 append-only、实例创建时物化版本快照并把 `due_at` 算死，
后续发布/停用不影响已启动实例。

## 1. 目录

```
app/                 # FastAPI 路由、服务层、模型、审计、diff、版本计划
alembic/             # 真实迁移（5 张业务表 + 索引/约束）
tests/               # pytest 集成测试（真实 PostgreSQL 16）
scripts/check_env.py # 打印 PG 版本/pgvector/已迁移表
evidence/            # 本机真实命令输出
docs/AC-COVERAGE.md  # AC × 实现 × 测试 × 证据对照
```

## 2. 环境与依赖

- Python 3.11+（实测 3.11.9）
- PostgreSQL 16（实测 16.16，服务器已启用 pgvector 0.8.7；本单业务表不使用向量列）
- 依赖固定版本见 `requirements.txt`。

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
python -m pip install -r requirements.txt
```

预期输出（依赖已齐时）：`Requirement already satisfied: ...`，最后 `EXIT_CODE=0`。
本机实测日志：`evidence/04-pip-install.log`。共享主机全局环境里还有与本项目无关的
`mcp`/`gradio` 版本冲突提示，不影响本仓库依赖与测试。

## 3. 数据库配置

只从环境变量读取连接串，仓库内没有任何真实口令/主机。

```bash
# Linux/macOS
export DATABASE_URL='postgresql+psycopg://<user>:<password>@<pg-host>:5432/<database>'
export SOP_DB_SCHEMA=sop_demo          # 可选；不设则用连接默认 schema
export SOP_AUDIT_URL='https://<audit-service>'   # 可选；不设则审计写入 NullAuditSink
export SOP_AUDIT_TIMEOUT_SECONDS=3.0            # 可选；审计 HTTP 超时，默认 3.0 秒
```

```powershell
# Windows PowerShell
$env:DATABASE_URL='postgresql+psycopg://<user>:<password>@<pg-host>:5432/<database>'
$env:SOP_DB_SCHEMA='sop_demo'
$env:SOP_AUDIT_TIMEOUT_SECONDS='3.0'
```

若数据库账号没有建 schema 权限，先由 DBA 执行 `CREATE SCHEMA sop_demo;`。
仓库附 `docker-compose.yml`（`postgres:16`，映射 55432）仅用于本地自测；
正式验收使用外部 PostgreSQL 16 实例。

## 4. 迁移

```bash
python -m alembic upgrade head
python -m alembic current
python -m alembic check      # 模型与迁移必须零漂移
```

预期输出（实测，`SOP_DB_SCHEMA=sop2515_evidence`，全新 schema）：

```
INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.
INFO  [alembic.runtime.migration] Will assume transactional DDL.
INFO  [alembic.runtime.migration] Running upgrade  -> 20261211_0001, sop template release tables
INFO  [alembic.runtime.migration] Running upgrade 20261211_0001 -> 20261211_0002, sop audit outbox
EXIT_CODE=0
20261211_0002 (head)
```

全新 schema 上的五步往返（upgrade → current → check → downgrade base → upgrade）
全部 `EXIT_CODE=0`，其中 `check` 输出 `No new upgrade operations detected.`，
原始输出见 `evidence/05-alembic-check.log`。首次升级证据见
`evidence/01-alembic-upgrade.log`；迁移后表清单与环境版本见
`evidence/03-postgres-version.log`（PostgreSQL 16.16 / pgvector 0.8.7，含 5 张业务表）。

迁移创建：`sop_templates`、`sop_template_steps`、`sop_template_versions`、
`sop_instances`、`sop_instance_steps`（`20261211_0001`）与审计 outbox 表
`sop_audit_outbox`（`20261211_0002`，含待投递部分索引
`ix_sop_audit_outbox_pending(delivered_at, next_attempt_at)`），以及 `(template_id, version_no)` 唯一索引、
草稿 `step_key` 局部唯一索引（`deleted_at IS NULL`）、`sla_minutes >= 1` 检查约束。

## 5. 启动

```bash
python -m uvicorn app.main:app --port 8000
```

预期：启动后进程持续监听 8000 端口，`GET /docs` 可打开 OpenAPI；
具体监听地址由部署环境决定，本文不打印。
所有业务接口要求 `X-Org-Id`（严格规范 UUID）请求头，可选 `X-User-Id`、`X-Site-Id`。

**租户标识的边界（诚实说明）**：`X-Org-Id` 为平台网关按登录会话注入的租户标识，
服务端只做格式与作用域校验（严格 UUID + 422 拒绝 + 全表 `org_id` 过滤 + 库内 uuid 类型
约束）；端到端的用户认证由平台网关完成，本服务不自行验签。
校验细节：缺失、空值、重复发送、非 UUID、非规范写法（大写、`{}`、`urn:uuid:`、去连字符）、
SQL 片段一律 `422`，响应体 `{"detail":{"code":"invalid_request","errors":[...]}}`，
且不触达数据库；合法 UUID 但属于别的租户时，模板/实例相关接口一律 `404`
（`template_not_found` / `instance_not_found`），响应体不回显被访问对象的 id、名称、步骤或 SLA。

主要接口：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/sop/templates` | 建草稿（201） |
| GET | `/api/sop/templates/{id}` | 模板 + 当前草稿步骤 |
| PUT | `/api/sop/templates/{id}/draft` | 整体替换草稿步骤 |
| POST | `/api/sop/templates/{id}/publish` | 发布新版本，返回 `version_no` 与 `diff` |
| POST | `/api/sop/templates/{id}/disable` | 停用（不动历史版本） |
| POST | `/api/sop/templates/{id}/enable` | 恢复 |
| GET | `/api/sop/templates/{id}/versions/{no}` | 读取版本快照 |
| POST | `/api/sop/instances` | 按当前发布版本启动实例（201） |
| GET | `/api/sop/instances/{id}` | 实例 + 物化步骤 |
| POST | `/api/sop/instances/{id}/steps/{key}/complete` | 完成步骤；全部完成后实例 completed |

## 6. 测试（真实 PostgreSQL 16，非 SQLite）

测试分两层：

- 离线单测 `tests/test_version_isolation_offline.py`（另有 `tests/test_diff_unit.py`）：
  纯函数验证版本选择、快照冻结、`due_at` 计算与 diff，不需要数据库。
- 依赖数据库的集成测试：创建独立 schema `sop2515_it`、执行 Alembic 迁移、
  每个用例前 TRUNCATE，结束后删除 schema（`SOP_KEEP_SCHEMA=1` 可保留排查）。
  需要 CREATE/DROP SCHEMA 权限。其中 `tests/test_tenant_isolation.py` 覆盖请求头边界、
  跨租户 404 不泄漏、`org_id` 列类型与库内 uuid 约束；`tests/test_audit_outbox.py`
  覆盖审计 outbox 的全链路（传输层超时/5xx/连接失败的报错文案、审计不可达时发布/停用/恢复
  仍 200 且行 `queued`、后台 tick 恢复后只投一次、退避 1→300 秒、10 次失败标 dead 且不删行、
  双线程 SKIP LOCKED 不重复投递），`tests/test_audit_diff.py` 断言已落库的 outbox 事件内容。
  全量套件共 69 条（本轮实测）。

```bash
# Linux/macOS
export SOP_TEST_DATABASE_URL="$DATABASE_URL"
python -m pytest -q

# Windows PowerShell
$env:SOP_TEST_DATABASE_URL=$env:DATABASE_URL
python -m pytest -q
```

实测输出（2026-12-11，PostgreSQL 16.16）：

```
.....................................................................    [100%]
69 passed in 72.22s (0:01:12)
EXIT_CODE=0
```

测试入口只认 `SOP_TEST_DATABASE_URL`；若 shell 里另有 `DATABASE_URL`，用例会自动屏蔽它，
保证应用读的是隔离 schema `sop2515_it`（见 `tests/conftest.py` 的 `env_baseline`）。

离线可复现（不设置 `DATABASE_URL`，只跑纯函数单测）：

```bash
python -m pytest tests/test_version_isolation_offline.py -q
# 3 passed in 0.13s, EXIT_CODE=0
```

不设置数据库变量跑全量时，依赖库的集成用例自动 skip（单条 skip，不会整体失败），
离线用例仍全绿：

```bash
python -m pytest -q
# 28 passed, 41 skipped in 1.10s, EXIT_CODE=0
```

证据（数字以日志为准）：`evidence/02-pytest.log`（`69 passed in 72.22s`）、
`evidence/06-offline-tests.log`（`3 passed in 0.13s`）、`evidence/07-no-db-suite.log`
（`28 passed, 41 skipped in 1.10s`）、`evidence/08-tenant-isolation.log`（`24 passed in 24.59s`）、
`evidence/09-audit-outbox.log`（`26 passed in 26.16s`，含 `OUTBOX_*` 实测行）、
`evidence/10-clean-tarball-run.log`（匿名 tarball 干净目录复跑记录）。
逐条 AC 与用例对应见 `docs/AC-COVERAGE.md`。

## 7. 版本隔离与审计设计

- 发布：`SELECT ... FOR UPDATE` 锁模板行（`WHERE id = ? AND org_id = ?`，跨租户等同不存在），
  校验顺序 404 → 409（已停用）→
  422（`release_notes` 为空/步骤不完整）→ 计算差异 → 插入版本快照 → 同一事务内插入审计
  outbox 行 → 提交。
- 版本表只追加，快照为 JSONB；草稿步骤修改不会回写历史版本。
- 实例创建时读取当前 `published_version_no` 的快照，把步骤与 `due_at = started_at + sla`
  物化进 `sop_instance_steps`；实例读取不 join 模板/版本表，因此后续发布不影响旧实例。
- 停用只改模板状态，不删除/不改版本；新实例返回 409 `template_disabled`，
  已启动实例仍可继续完成步骤。停用也写审计：`diff` 的 `unchanged` 为被停用版本
  的全部 `step_key`（快照冻结，`added/removed/modified/reordered` 为空），
  `context` 含 `published_version_no`、`disabled_by`、`step_count`。
- 差异按 `step_key` 对齐，输出 `added/removed/modified/reordered/unchanged`，
  `modified` 为逐字段 `{step_key, field, from, to}`。
- 审计：`AuditSink` 协议；测试用 `InMemoryAuditSink` 桩断言；未配置 `SOP_AUDIT_URL` 时
  用 `NullAuditSink`；配置后 `HttpAuditSink` 以标准库 `urllib` POST 到
  `<SOP_AUDIT_URL>/events`。这是与 S2-AUDIT 的对接点，本仓库不内置审计服务。
- 审计投递语义（事务性 outbox，⾮阻塞）：业务事务内写 `sop_audit_outbox` 行并与业务数据一起
  提交，审计服务可用性不影响发布/停用/恢复；提交后尽力投递一次，响应体带
  `audit: {event_id, state: delivered|queued}`。后台线程（`SOP_AUDIT_DISPATCHER=0` 可关，
  默认开，间隔 5 秒）用 `SELECT ... FOR UPDATE SKIP LOCKED` 认领到期行重投，退避
  1/2/4/…/256/300 秒，第 10 次失败标记 `last_error = "dead: ..."` 且保留行不删，便于人工重放。
  单次尝试有界超时 `SOP_AUDIT_TIMEOUT_SECONDS`（默认 3.0 秒，非法值回落默认）：超时 →
  `audit sink timed out after Ns`、5xx → `audit sink returned HTTP <code>`、连接失败 →
  `audit sink unavailable: ...`，错误文本落进 outbox 行的 `last_error`。
- 不引入任何向境外发送数据的第三方 SDK；不引入 Redis（本单无此依赖）。

## 8. 边界（已知缺口）

- 不提供「把运行中实例迁移到新版本」：需求只要求隔离，旧实例保持启动时版本。
- 审计 HTTP 对接为接口桩实现，未连真实审计服务；超时/5xx/连接失败用 `monkeypatch` 打桩
  `urllib.request.urlopen` 验证（不打真实网络），集成测试用内存桩断言事件内容。
- 离线单测覆盖版本计划与 diff 的纯函数层；HTTP 路由、数据库约束与审计落库仍由
  PostgreSQL 16 集成测试覆盖。
- 租户标识边界见第 5 节：`X-Org-Id` 为平台网关按登录会话注入的租户标识，服务端只做
  格式与作用域校验（严格 UUID + 422 拒绝 + 全表 `org_id` 过滤 + 库内 uuid 类型约束）；
  端到端用户认证由平台网关完成，本服务不自行验签。
- 未使用 pgvector 列（本单无向量检索需求），但迁移/测试均在启用 pgvector 的 PG16 上执行。