# M5-LEAVE-03 学生请假表单上下文端点 实现前设计简报

- 状态：已确认并实施（2026-12-18，用户已要求自主推进，按既定流程实施）
- 归属：M5 LEAVE-01 C 端页面前置后端契约
- 前置：M5-LEAVE-01-02 后端（PR #208 → `4333a1a`）、LEAVE-02 管理端审批中心适配（PR #209 → `44b319d`）已合并

## 1. 目标与验收

C 端请假页面要让学生看到自己的姓名/学号/班级快照，并从「本班班主任 / 辅导员」里选审批人；现有 `/campus/leaves` 只提供请假单 CRUD，没有可选审批人列表，学生无法知道班主任/辅导员的用户 ID。本点新增只读端点 `GET /api/v1/campus/leaves/form-context`，一次返回档案快照与可审批人，不改既有 7 个端点与数据模型。

| 编号 | 验收 |
|---|---|
| M5-LEAVE-CTX-1 | 学生调用 `GET /campus/leaves/form-context` 返回本人档案快照 `student_name/student_no/class_id/class_name`；不返回登录名、邮箱、身份证等敏感字段 |
| M5-LEAVE-CTX-2 | `approvers` 只包含本班 `classes.head_teacher_id` / `classes.counselor_id` 对应教师，角色标记 `HEAD_TEACHER` / `COUNSELOR`；同一人兼任两角色时合并为一条、`roles` 含两项 |
| M5-LEAVE-CTX-3 | 只返回 `id/display_name/roles`；`display_name` 取 `users.display_name`（空则 null），不回显 `login_id/email` |
| M5-LEAVE-CTX-4 | 档案缺失返回 200 + `blockers` 含 `LEAVE_STUDENT_PROFILE_INCOMPLETE`；未分班/班级缺失返回 `blockers` 含 `LEAVE_CLASS_NOT_ASSIGNED`；班级无班主任/辅导员返回 `approvers=[]` + `LEAVE_APPROVER_UNAVAILABLE` |
| M5-LEAVE-CTX-5 | 无 `campus.leave.create` 权限 403；平台账号 403；只能看到本租户本班数据（跨租不可见，RLS 生效） |
| M5-LEAVE-CTX-6 | 与提交校验同源：上下文列出的 `approvers` 即提交时 `allowed_approvers`；不要求审批人此刻持 `school.approval.leave`（沿用已确认 D4-A：审批动作时再校验权限） |
| M5-LEAVE-CTX-7 | 既有请假后端测试全绿；无迁移、无新权限码、无新增审计动作（只读端点） |

## 2. 候选方案

| 方案 | 做法 | 优点 | 缺点/成本 | 风险 | 对 spec/design 影响 |
|---|---|---|---|---|---|
| A（选） | 新增 `GET /campus/leaves/form-context`，返回档案快照 + 去重后的本班审批人选项 + 阻塞码 | 一次请求拿齐表单预填与选项；前端不拼多个管理端组织接口；与提交校验共用同一份班主任/辅导员解析逻辑；权限沿用 `campus.leave.create` | 新增一个只读端点与响应契约 | 返回教师姓名属于组织内可见信息，最小字段输出；无写操作 | `docs/design.md` §5.10 `/campus/leaves` 路由补 1 行 |
| B | 复用 B 端 `GET /school/classes` 等组织接口 | 后端零新增 | 学生没有 `school.*` 权限且数据范围 `self`，需放宽 RBAC；会把全校班级/教师暴露给学生；分页/字段裁剪都不合适 | 权限放宽属安全红线倒退 | 需改 RBAC，不选 |
| C | 前端不提供选项，让学生手输审批人 UUID | 零后端改动 | 学生拿不到 UUID，不可用；体验与验收都不成立 | 无法完成 C 端页面 | 不选 |

## 3. 选择结论

选 A。只读端点、权限沿用既有 `campus.leave.create`，把档案快照、可审批人、阻塞原因收口在服务端一次返回；审批人集合与 `submit_leave` 的 `allowed_approvers` 同源（`classes.head_teacher_id` / `classes.counselor_id`，排除本人），避免前后端两套规则。不选 B 因为会突破租户内 RBAC 与数据范围；不选 C 因为学生无法获得 UUID。

## 4. 实现顺序（TDD 红→绿→重构）

1. 服务层：`app/leave/service.py` 新增 `ApproverOption` / `LeaveFormContext` 与 `get_form_context(tenant_id, student_id)`，复用 `_profile`、`_user_repo`，按班主任→辅导员顺序去重；定义阻塞码。
2. API 层：`app/api/campus_leaves.py` 在 `GET /{leave_id}` 之前注册 `GET /form-context`（避免被 UUID 路径吞掉），响应模型 `LeaveFormContextResponse`。
3. 测试：`tests/integration/test_leave_approval.py` 新增表单上下文用例（正常/未分班/无档案/无审批人/同一人兼任去重/无权限 403 平台 403/跨租隔离/不回显 login_id 与 email）；必要时补单元纯函数测试（审批人合并）。
4. 本地验证：受影响集成测试 + 纯单测 + ruff/mypy/alembic check（无迁移，确认无漂移）；独立审查；PR + CI。

## 5. 测试策略

- 集成（真实 PG + RLS 应用角色）：`tests/integration/test_leave_approval.py` 新增用例，复用 `LeaveEnv`。
- 单元：`tests/test_leave_status_unit.py` 如新增纯合并函数则补表驱动单测；否则仅集成覆盖。
- 业务场景：BS-M5-01 已覆盖提交→审批主链，本点只读端点不新增业务链路；在 `docs/test-plan.md` 注明 C 端 UI 留待下一功能点。
- 回归：`test_leave_status_unit.py`、`test_leave_approval.py`、路由权限清单单测（新增路由必须挂权限）。
- 静态：ruff、mypy、bandit（`uvx --from bandit bandit -q -r app -x tests`）、`alembic check`。

## 6. 预判技术债

| 编号 | 内容 | 处置 |
|---|---|---|
| 沿用 D4-A 取舍 | 可选审批人未校验是否已持 `school.approval.leave`，可能出现「可提交但审批人无权限」 | 沿用已确认口径；后续在管理端权限提示优化 |
| 新 TD（实施时登记） | 教师 `display_name` 为空时前端只能显示角色占位文案；学校人员档案补全后自然改善 | 已延后 / 前端用角色名兜底 |
| 新 TD（实施时登记） | 表单上下文与提交校验的班主任/辅导员集合是两处查询，若未来增加「审批人必须为 active 教师」规则需同步 | 已采纳/由服务层共享常量函数收口 |

## 7. 高风险确认

本点新增只读端点，不改变认证、租户隔离、写路径权限或状态机；沿用现有学生权限码与 RLS。用户已明确要求自主推进下一功能点，本点直接实施并在 CI 通过后合并。

## 8. 实施记录（2026-12-18）

- 代码：`backend/app/leave/service.py`（`ApproverOption`/`LeaveFormContext`、`_approver_options`、`get_form_context` 与阻塞码常量）、`backend/app/api/campus_leaves.py`（`GET /campus/leaves/form-context`，注册在 `GET /{leave_id}` 之前；`LeaveApproverOptionResponse`/`LeaveFormContextResponse`）。
- 测试：`backend/tests/integration/test_leave_approval.py` 新增 2 例（`test_form_context_profile_options_and_scope`、`test_form_context_merges_dual_role_and_reports_missing_approvers`）；本地 `test_leave_approval.py` 15 + `test_leave_status_unit.py` 19 + `test_route_permission_manifest_unit.py` 10 共 **44 passed**。
- 静态门禁：`ruff check app tests` 通过；`mypy app` 170 文件 0 错误；`bandit -q -r app -x tests` 通过；`git diff --check` 通过；无迁移，不改模型。
- 文档：`docs/design.md` §5.10 路由表补 1 行；`docs/handoff.md` §1、`README.md` 当前状态、`docs/test-plan.md` BS-27 已回写；`docs/tech-debt.md` 登记 TD-551（教师 display_name 空占位）与 TD-552（审批人解析待收口单点）。
- 独立审查：首轮发现 `_approver_options` 未排除学生本人（与简报 §3「排除本人」及提交校验 `approver_id != student_id` 不一致）→ 修复：新增 `student_id` 参数跳过本人，唯一候选为本人时返回 `approvers=[]` + `LEAVE_APPROVER_UNAVAILABLE`，并在集成用例补断言；复审 **0 Blocker / 0 Major / 3 Minor（流程/文档类，非阻塞），通过**。
- 待提交 PR 与 CI 验证。