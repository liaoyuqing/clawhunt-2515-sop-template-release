# AC × 提案承诺 × 实测证据

运行环境（实测）：PostgreSQL 16.16（pgvector 0.8.7），Python 3.11.9。
测试入口：`SOP_TEST_DATABASE_URL=... python -m pytest -q`，结果 `69 passed in 72.22s`，
`EXIT_CODE=0`，原始日志 `evidence/02-pytest.log`。
离线入口（不需要数据库）：`python -m pytest tests/test_version_isolation_offline.py -q`，
`3 passed in 0.13s`，`EXIT_CODE=0`，日志 `evidence/06-offline-tests.log`；
不设数据库变量跑全量为 `28 passed, 41 skipped in 1.10s`，日志
`evidence/07-no-db-suite.log`；
租户隔离与审计 outbox 分别为 `24 passed in 24.59s`（`evidence/08-tenant-isolation.log`）与
`26 passed in 26.16s`（`evidence/09-audit-outbox.log`）；匿名 tarball 干净目录复跑见
`evidence/10-clean-tarball-run.log`。

## 一、需求验收标准（REQUIREMENT 优先）

| AC | 入口/输入 | 操作 | 预期 | 实测 | 证据 |
| --- | --- | --- | --- | --- | --- |
| AC1 版本隔离 | v1 模板（第 3 步 `patrol` SLA=120）先发布；已启动实例 A | 改草稿为 60 → 发布 v2 → 启动实例 B；再查 A 并完成 A | A 仍为版本 1、SLA=120、`due_at` 不变；B 为版本 2、SLA=60、按 60 算 due；A 可执行完成 | A `template_version_no=1`、`sla_minutes=120`、`due_at` 与启动时相同；B `version_no=2`、`sla_minutes=60`；A 三步完成后 `status=completed` | `tests/test_version_isolation.py::test_v1_instance_keeps_old_sla_after_v2_publish`；`evidence/02-pytest.log` |
| AC1 离线复现 | 纯函数：v1 快照 `patrol` SLA=120，v2 快照 SLA=60 | `plan_for_snapshot(v1)`、`plan_for_snapshot(v2)`、再次 `plan_for_snapshot(v1)` | v1 计划 `due_at=started+120min`，v2 为 `+60min`，v1 计划重算不变；`resolve_published_version` 选最高版本 | `3 passed`；v1 冻结不变，空版本列表抛 `LookupError` | `tests/test_version_isolation_offline.py`；`evidence/06-offline-tests.log` |
| AC2 停用 | 已发布模板 + 已启动实例 | 停用模板 → 再次 POST `/instances` → 完成旧实例 | 新实例 409 `template_disabled`；旧实例可完成 | 停用 200 且 `disabled_at` 非空；新实例 409；旧实例三步完成 200，最终 `completed` | `tests/test_disable.py::test_disable_blocks_new_instances_but_running_instance_finishes`；`evidence/02-pytest.log` |
| AC3 release_notes 校验 | 草稿模板（可含不完整步骤） | POST `/publish`，`release_notes` 为空白 / 缺字段 | 422，且不产生版本 | 422；`detail={code:"validation_error",errors:[{loc:["body","release_notes"],msg:"release_notes must not be blank"}]}`；`published_version_no` 仍为 null、状态 draft | `tests/test_publish.py::test_blank_release_notes_returns_422_and_creates_no_version`、`::test_missing_release_notes_field_returns_422`；`evidence/02-pytest.log` |
| AC4 审计差异摘要 | v1（sign/report/patrol）→ 删除 sign、patrol SLA 120→90、新增 chk-lock；审计用内存桩 | 发布 v2 | 审计事件含 added/removed/modified 摘要 | `event_type=sop.template.published`；`added=[{step_key:chk-lock,step_no:4,title:复核门锁}]`；`removed=[{step_key:sign,step_no:1,title:签字确认}]`；`modified=[{step_key:patrol,field:sla_minutes,from:120,to:90}]`；`unchanged=1` | `tests/test_audit_diff.py::test_audit_event_for_publish_contains_added_removed_modified_diff`；`evidence/02-pytest.log` |

### AC1 补充说明

- 只改草稿不发布时，实例 A 仍读 120（`replace_draft` 后立即断言）。
- 发布 v2 后实例 A 的 `due_at` 与首次启动时逐字相等（`datetime.fromisoformat` 比较，
  避免时区字符串表示差异造成假失败）。
- 实例读取只查 `sop_instance_steps`，不 join 模板/版本表，结构上保证隔离。

### AC2 补充说明

- 停用不修改/删除已发布版本：`test_disable_keeps_published_version_and_second_disable_conflicts`
  断言 `published_version_no` 仍为 1、草稿步骤仍为 `check-in/tour/patrol`，重复停用 409
  `template_already_disabled`。

### AC3 补充说明

- 空白字符串（`"   "`）在服务层 `strip` 后判空，返回 422；缺失字段由 Pydantic 返回 422，
  两者都不写版本。
- 额外覆盖：空步骤 422 `at least one step is required`；步骤缺 title 422 且 `loc` 指向
  `["body","steps","tour","title"]`；停用后发布 409；越权（其他租户）发布 404
  `template_not_found`；未知模板/版本 404。
- 校验顺序与提案一致：404（含跨租户，等同不存在）→ 409 disabled → 422 空 notes → 422 步骤完整性。
- 422 响应统一为 `{"detail":{"code":"validation_error"|"invalid_request","errors":[...]}}`，
  请求体校验失败与业务校验失败都用同一 `detail.code` 分支。

### AC4 补充说明

- 差异按 `step_key` 对齐，重排不会误报为「删除+新增」：
  `tests/test_diff_unit.py::test_reorder_is_not_reported_as_delete_plus_add`。
- 逐字段修改：`tests/test_diff_unit.py::test_field_changes_are_reported_per_field`。
- 停用也写完整审计：`diff={from_version_no:1,to_version_no:1,added:[],removed:[],
  modified:[],reordered:[],unchanged:["check-in","tour","patrol"]}`，
  `context={published_version_no:1,disabled_by:"qa-user",step_count:3}`：
  `tests/test_audit_diff.py::test_disable_writes_audit_event_with_frozen_diff`
  （断言事件已落库且 `as_payload()` 可 JSON 序列化）。

## 二、提案承诺逐条核对

| 提案承诺 | 实际产物 | 结论 |
| --- | --- | --- |
| 5 张表：templates/steps/versions/instances/instance_steps | 迁移 `20261211_0001` 建 5 表（证据 03 表清单），`20261211_0002` 加审计 outbox 表 | 一致 |
| 版本 append-only JSONB 快照 | `sop_template_versions.snapshot` JSONB，仅插入；改草稿后 v1 快照不变（`test_publish_rewrites_draft_snapshot_but_keeps_published_versions`） | 一致 |
| 实例创建时物化步骤并算死 `due_at` | `start_instance` 从版本快照插入 `sop_instance_steps`，`due_at = started_at + sla`（AC1 断言） | 一致 |
| 发布校验顺序 404→403→409→422 notes→422 步骤→diff→版本→审计 | `publish_template` 按此顺序；测试覆盖 404/403/409/422 | 一致 |
| diff 按 step_key，含 added/removed/modified/reordered/unchanged；modified 为逐字段 | `app/diff.py`；AC4 断言精确列表；reorder 单测 | 一致 |
| 停用不动版本，新实例 409 | `disable_template` 只改状态；AC2 断言 | 一致 |
| 审计 AuditSink 协议 + 内存桩，生产 HttpAuditSink | `app/audit.py`；测试用 `InMemoryAuditSink`；`HttpAuditSink` 用标准库 urllib；投递经 `app/audit_outbox.py` 事务性 outbox，业务接口不依赖审计可用性 | 一致（第七轮加强：审计失败不再回滚业务） |
| 不做实例迁移到新版本（README 写明） | README §8 边界；实例只读自身步骤 | 一致 |
| 本单不用 Redis/pgvector 列 | requirements 无 redis；迁移无 vector 列；PG 服务器启用 pgvector 0.8.7 仅作环境事实 | 一致 |

### 安全返修轮（2026-12-11，平台预检 blocked_by=safety）

- 请求头 `X-Org-Id` 由 FastAPI 类型注解改为显式校验：缺失/空/重复/非 UUID/非规范
  （大写、`{}`、`urn:uuid:`、去连字符）/SQL 片段一律 422 `invalid_request`，不触达数据库；
  用例 `tests/test_tenant_isolation.py::test_org_header_rejects_malformed_values`（10 组）。
- 跨租户由 403 `org_mismatch` 改为 WHERE 条件内直接过滤 `org_id`，一律 404
  `template_not_found`/`instance_not_found`，响应体不回显被访问对象 id/名称/步骤/SLA；
  用例 `::test_cross_tenant_access_is_404_without_leak`（9 条路由）、
  `::test_cross_tenant_writes_leave_tenant_a_row_untouched`、`::test_tenant_a_keeps_its_own_semantics`；
  证据 `evidence/08-tenant-isolation.log`。
- 库内约束：5 张表 `org_id` 为原生 `uuid` 非空并有 `org_id` 索引（inspector 报告
  `ORG_COLUMN_REPORT`）；直插 `org_id='not-a-uuid'` 抛 `sqlalchemy.exc.DBAPIError`
  （`psycopg.errors.DataError`, `invalid input syntax for type uuid`），见 `NON_UUID_ORG_ID`。
- 审计投递（第七轮改为事务性 outbox，2026-12-11，预检 blocked_by=side-effect 依赖）：
  业务事务内写 `sop_audit_outbox`，与版本/状态同一提交；审计服务不可达时 `POST /publish`
  仍 200，版本已落库，响应 `audit.state="queued"`，outbox 行 `delivered_at IS NULL`、
  `attempts=1`、`last_error` 记录原因；后台 tick 在恢复后把该行投递且只投一次
  （`OUTBOX_DELIVERED_AFTER_TICK`）；退避 1→256→300 秒、第 10 次失败标 `dead:` 且保留行
  （`OUTBOX_BACKOFF`）；双线程并发 `SKIP LOCKED` 6 行各投一次（`OUTBOX_SKIP_LOCKED`）。
  传输层报错文案不变：`SOP_AUDIT_TIMEOUT_SECONDS`（默认 3.0 秒）、超时
  `audit sink timed out after Ns`、5xx `audit sink returned HTTP 500`、连接失败
  `audit sink unavailable: ...`。用例 `tests/test_audit_outbox.py`（26 条）+
  `tests/test_audit_diff.py`（2 条，断言已落库事件内容），证据 `evidence/09-audit-outbox.log`。

## 三、两轮验证

1. 需求验证：上表 AC1–AC4 逐条映射到测试函数与断言值，全部通过。
2. 提案/AC 一致性验证：第二节逐条核对，未发现提案与 REQUIREMENT 冲突；
   REQUIREMENT 未要求、提案也未承诺的「实例迁移」明确列为边界。

### 返修轮（2026-12-11，平台预检 blocked_by=correctness/reproducibility）

- 停用审计由 `diff=None` 改为冻结快照的 `frozen_diff`，补断言事件落库（AC4 两个事件）。
- AC1 从只依赖 live PostgreSQL 改为「纯函数离线单测 + 集成测试」双层：
  `app/versioning.py` 抽出 `resolve_published_version`、`plan_for_snapshot`、
  `build_instance_plan`、`frozen_diff`，无库环境单跑 `EXIT_CODE=0`。
- 模型补 `ix_sop_templates_org_id`、`env.py` 去掉 `version_table_schema`，
  全新 schema 上 `alembic check` 输出 `No new upgrade operations detected.`。

## 四、可复现命令

```bash
export DATABASE_URL='postgresql+psycopg://<user>:<password>@<pg-host>:5432/<database>'
export SOP_DB_SCHEMA=sop2515_evidence
python -m alembic upgrade head
python -m alembic current               # 20261211_0002 (head)
python -m alembic check                 # No new upgrade operations detected.
python -m alembic downgrade base
python -m alembic upgrade head          # 五步全绿，见 evidence/05-alembic-check.log
python scripts/check_env.py             # 见 evidence/03-postgres-version.log
export SOP_TEST_DATABASE_URL="$DATABASE_URL"
python -m pytest -q                     # 69 passed in 72.22s，见 evidence/02-pytest.log
env -u DATABASE_URL -u SOP_TEST_DATABASE_URL python -m pytest tests/test_version_isolation_offline.py -q
                                        # 3 passed in 0.13s，见 evidence/06-offline-tests.log
```