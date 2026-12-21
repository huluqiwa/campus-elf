"""裸 SQL / 裸 ORM 绕过仓储基类的守卫（简报 §2-E，用户口径 ④）。

数据范围过滤只在 `TenantScopedRepository` 里注入一次，因此**任何**直接查租户级表的模块
都必须被显式登记在这里：新增一处直连查询 = 本测试变红，逼作者要么走仓储（自带范围谓词），
要么写清「为什么这里可以不带范围」并让复审看到。豁免清单同时限制条目上限，
防止清单变成随手登记的通行证墙。
"""

import re
from pathlib import Path
from typing import Any

import app.db.models  # noqa: F401  显式注册全部模型（守卫从 registry 推导表清单，不依赖收集顺序）
from app.db.base import Base, TenantScopedMixin

BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT / "app"

# 允许直连租户级表的模块 → (理由, 允许触碰的表)。
# 理由必须写清"为什么它不需要数据范围"，而不是"它就是不需要"。
SCOPE_EXEMPTIONS: dict[str, dict[str, str]] = {
    "app/db/repository.py": {"*": "仓储基类本身：范围谓词与租户过滤在这里生成"},
    "app/auth/principal.py": {
        "*": (
            "认证主体解析：读的是身份与授权判据本身（users/user_roles/roles/role_permissions），"
            "数据范围判据也从这里产出，不能反过来被范围限制"
        )
    },
    "app/auth/service.py": {
        "*": (
            "登录/改密/锁定/MFA：全部按 user_id 精确操作本人凭证行，"
            "属于 self 范围内唯一可见的那一行，无需角色级范围"
        )
    },
    "app/auth/sessions.py": {
        "refresh_tokens": "会话设备管理：只操作调用者自己的刷新令牌族（按 user_id 过滤）"
    },
    "app/db/selfcheck.py": {
        "*": "启动自检：迁移后一次性只读核对，无请求上下文，因此没有可绑定的范围"
    },
    "app/rbac/__init__.py": {
        "*": "RBAC 定义同步：管理连接上的幂等维护任务，运行时无租户上下文"
    },
    "app/harness/persistence.py": {
        "*": (
            "会话持久化（M4-AI06/07）：按 user_id/conversation_id 精确操作本人会话行，"
            "属于 self 范围内唯一可见的数据，无需角色级范围；"
            "且 conversation_id 由服务端创建/归属校验，不存在伪造面"
        )
    },
    "app/workers/tasks.py": {
        "refresh_tokens": "后台清理任务：跨租户清理过期令牌，属运维写路径而非业务读路径"
    },
    "app/org/scopes_sync.py": {
        "*": (
            "class 范围行同步（M2-ORG01-03 D1）：按租户聚合组织关系推导期望范围行并差量增删，"
            "无单一请求主体的范围语义（与 rbac 定义同步同类）；写路径只在组织关系变更的同一事务内调用"
        )
    },
    "app/org/departments.py": {
        "*": (
            "部门树（M2-ORG05）：子树移动的 path 重写与沿父链的成环检测是跨行树操作，"
            "无仓储原语覆盖；delete/exists 探针只读主键与计数。"
            "行级写入仍走仓储；path 重写在组织变更的同一事务内"
        )
    },
    "app/org/id_card_service.py": {
        "*": (
            "身份证查重与受控查看（M2-ORG04）：HMAC 查重需查 Teacher/Student 两表的指纹列，"
            "受控查看需读密文列；写入走仓储。明文不落日志/审计。"
        )
    },
    "app/org/academic_year.py": {
        "*": (
            "学年流转（M2-ORG06）：按年级匹配整批活跃班级的集合 UPDATE（无仓储行原语）；"
            "规划为纯函数、执行按 id 集合应用；单班 CRUD 仍走仓储；行级影响全部进审计"
        )
    },
    "app/rbac/admin.py": {
        "*": (
            "角色权限配置（M2-UI2 TD-137/143）：RBAC 映射与角色版本本身就是授权判据，"
            "不能反过来被数据范围限制（与 `app/auth/principal.py` 同类）；"
            "全部语句在租户连接内 + 逐条显式 `tenant_id = :tid`，RLS 为第二道防线；"
            "改锁定角色/非法转授在独立事务写 denied 审计"
        )
    },
    "app/personnel/mfa_admin.py": {
        "*": (
            "管理员 MFA 重置（M2-UI2 TD-126）：按 user_id/login_id 精确定位单个目标账号的"
            "凭证与安全状态行（users/refresh_tokens/mfa_recovery_codes/user_roles），"
            "属凭证操作而非业务数据读取（与 `app/auth/service.py` 同类）；"
            "每条语句显式 `tenant_id`，租户连接 + RLS 双重隔离"
        )
    },
    "app/rbac/binding.py": {
        "roles": "用户↔多角色绑定（M2-UI3 TD-187d）：roles/user_roles 就是授权判据本身，不能反过来被数据范围限制",
        "user_roles": "同上：全量替换绑定集需要按角色集合读旧行、按 unnest 批量写新行，无仓储原语",
        "role_permissions": "同上：绑定 diff 要做两次「角色集合 → 权限码并集」（替换前后各一次）",
        "users": (
            "同上：目标账号的存在性/类型/状态与 `roles_version` CAS 都在同一把 `FOR UPDATE` 行锁内；"
            "另有 TD-187g 决策 1 的**只读列表**（`GET /school/permission-accounts`）——那是租户级的"
            "权限账号管理，按账号类型（教师/校方管理员）过滤、不按人员数据范围裁剪（TD-237 已登记），"
            "每条语句显式 `tenant_id`，租户连接 + RLS 双重隔离"
        ),
    },
    "app/personnel/account_admin.py": {
        "*": (
            "权限账号停用/启用（M2-UI3 TD-187e）：写的是 `users.status`/`token_version` 与 "
            "`refresh_tokens` 撤销——安全状态迁移与凭证吊销，不是业务数据读取（与 "
            "`app/auth/service.py`、`app/personnel/mfa_admin.py` 同类）；目标行按 user_id + "
            "显式 `tenant_id` 在无锁归属探针 → advisory lock → `FOR UPDATE` 行锁内定位，"
            "租户连接 + RLS 双重隔离；拒绝路径在独立事务写 denied 审计"
        )
    },
    "app/termination/service.py": {
        "users": (
            "账号删除/撤权审批通过（M5 DEL-03）：在同一事务内把被处理人 `users.status` 改为 "
            "`retention_readonly` 并 `token_version + 1`（条件 `status='active'`），属安全状态"
            "迁移而非业务数据读取；目标行先经仓储 `FOR UPDATE` 行锁定位，显式 `tenant_id`，"
            "租户连接 + RLS 双重隔离"
        ),
        "refresh_tokens": (
            "同上：通过时撤销该账号全部未撤销未过期刷新令牌家族（`revoked_reason='account_deleted'`），"
            "与账号停用同口径的凭证吊销；谓词带 user_id + tenant_id"
        ),
        "roles": "唯一活跃超管判定（D8）：`roles`/`user_roles` 是授权判据本身，只读计数、显式 tenant_id",
        "user_roles": "同上：只读统计持 `school_super_admin` 的活跃账号数",
        "role_permissions": (
            "M5 DEL-04 申诉通知收件人：按 `school.account_termination.appeal` 只读查询同租"
            "角色授权映射，显式 tenant_id + 租户连接 RLS 双重隔离"
        ),
    },
    "app/termination/expiry.py": {
        "account_termination_requests": (
            "到期匿名化 worker（M5-DEL-05）：每申请单事务、申请行 FOR UPDATE SKIP LOCKED 锁内"
            "复核状态与截止时间，再更新终态/证明字段；显式 tenant_id + 租户连接 RLS 双重隔离"
        ),
        "account_termination_events": "同上：同事务追加系统事件（actor_id=NULL），显式 tenant_id",
        "deletion_proofs": "同上：同事务插入不可变删除证明行，显式 tenant_id",
        "users": "同上：锁用户行后原地匿名化为墓碑（属安全状态迁移而非业务读路径），显式 tenant_id",
        "refresh_tokens": "同上：撤销主体未撤销且未过期的刷新令牌（凭证吊销），显式 tenant_id+user_id",
        "password_history": "同上：删除主体认证附属行；按 tenant_id+user_id 精确过滤",
        "password_reset_tokens": "同上：删除主体密码重置令牌；按 tenant_id+user_id 精确过滤",
        "mfa_recovery_codes": "同上：删除主体 MFA 恢复码；按 tenant_id+user_id 精确过滤",
        "user_roles": "同上：删除主体角色绑定；按 tenant_id+user_id 精确过滤",
        "data_scopes": "同上：删除主体数据范围绑定；按 tenant_id+user_id 精确过滤",
        "classes": "同上：只清空指向主体的班主任/辅导员引用列（不触碰其他教师），按 tenant_id 过滤",
        "teachers": "同上：删除主体教师档案（含身份证三件套），按 tenant_id+user_id 精确过滤",
        "students": "同上：删除主体学生档案（含身份证三件套），按 tenant_id+user_id 精确过滤",
        "conversations": "同上：按 A5 匿名化并软删主体会话；按 tenant_id+user_id 精确过滤",
        "conversation_messages": "同上：清空主体会话下消息正文/引用并软删；经会话归属 join + 显式 tenant_id",
        "ai_feedback": "同上：按 A6 匿名化主体反馈；按 tenant_id+user_id 精确过滤",
        "leave_requests": "同上：保留请假记录但脱敏直接标识快照；按 tenant_id+student_id 精确过滤",
        "approval_requests": (
            "同上：脱敏主体请假/终止审批载荷中的直接标识快照；经请假/终止申请归属 join + 显式 tenant_id"
        ),
    },
    "app/approval/notify.py": {
        "users": "审批系统通知收件人解析（M5-APV-05）：按权限/内置角色查同租 active 用户，授权判据本身不按数据范围裁剪；显式 tenant_id + 租户连接 RLS 双重隔离",
        "user_roles": "同上：收件人权限/角色判定需读取用户↔角色绑定（授权判据，不能反过来被范围限制）；显式 tenant_id",
        "roles": "同上：超时升级收件人按内置角色 school_super_admin 只读筛选；显式 tenant_id",
        "role_permissions": "同上：按权限码查可审批人/回退收件人的只读授权映射；显式 tenant_id",
        "account_termination_requests": "同上：终止审批通知需读取 subject_user_id 以排除被处理人（只读单行），显式 tenant_id",
        "approval_requests": "同上：KB 审批通知需经审批单关联文档版本读取上传者并排除（只读单行），显式 tenant_id",
        "kb_document_versions": "同上：读取 KB 文档版本 created_by 以排除上传者（只读单行），显式 tenant_id",
    },
    "app/approval/timeout.py": {
        "approval_requests": "审批超时 worker（M5-APV-05）：每单租户事务 FOR UPDATE SKIP LOCKED 锁单复核 PENDING 与超时阈值；显式 tenant_id + RLS 双重隔离",
        "approval_steps": "同上：联表锁定当前步骤并落 reminded_at/escalated_at 时间戳；显式 tenant_id",
        "approval_types": "同上：联表读取每类型提醒/升级阈值；显式 tenant_id",
    },
}

# 豁免条目上限：超过就说明"直连"正在变成常态，必须回头收敛到仓储。
# M2-UI2 +2（rbac/admin.py 与 personnel/mfa_admin.py 都是授权判据/凭证本身，无仓储原语）。
# M2-UI3 +1（rbac/binding.py 同理：绑定行就是授权判据，且需按集合批量读写）。
# M2-UI3 +1（personnel/account_admin.py：状态迁移与凭证吊销，与 auth/service.py 同类）。
# M4-AI06/07：+persistence.py（会话持久化按 user_id 精确操作本人数据）
# M5-DEL-01/02/03：+termination/service.py（账号删除/撤权状态迁移与凭证吊销，同 account_admin）
# M5-DEL-05：+termination/expiry.py（到期匿名化跨 A5 多表同事务，无单一主体仓储原语）
# M5-APV-05：+approval/notify.py + approval/timeout.py（收件人授权判据/超时锁单与多表联查，无单一仓储原语）
MAX_EXEMPT_MODULES = 20

# 已知命名盲区（M2-ORG02 复审登记）：`sa_update(Model)` 形态不匹配下方 update 正则。
# 当前两处使用（retry CAS / 看门狗收口）均为「行经仓储取得 + 条件更新」的正当路径且 RLS 生效；
# 若 CAS 增多，考虑在仓储提供条件更新原语并恢复正则覆盖。
_TABLE_RE = re.compile(r"\b(?:from|into|update|join)\s+(?:public\.)?([a-z_]+)\b", re.IGNORECASE)
_ORM_CALL_TEMPLATE = r"\b(?:select|insert|update|delete|get|exists|scalar)\s*\(\s*(?:[A-Za-z_]+\.)?{name}\b"


def _tenant_scoped_tables() -> tuple[list[str], dict[str, str]]:
    """(租户级表名, 模型类名 → 表名)：从 `TenantScopedMixin` 推，避免手工清单与模型漂移。"""

    tables: list[str] = []
    class_to_table: dict[str, str] = {}
    for mapper in Base.registry.mappers:
        model: Any = mapper.class_
        if issubclass(model, TenantScopedMixin):
            table: str = model.__table__.name
            tables.append(table)
            class_to_table[model.__name__] = table
    return sorted(set(tables)), class_to_table


def _touching_tables(relative: str, class_to_table: dict[str, str], tables: list[str]) -> set[str]:
    """这个源文件引用了哪些租户级表（裸 SQL 表名 + ORM 实体两种形态）。"""

    source = (BACKEND_ROOT / relative).read_text(encoding="utf-8")
    found = {match.group(1).lower() for match in _TABLE_RE.finditer(source)} & set(tables)
    for class_name, table in class_to_table.items():
        if re.search(_ORM_CALL_TEMPLATE.format(name=class_name), source):
            found.add(table)
    return found


def test_exemption_list_only_names_existing_tenant_tables() -> None:
    """豁免清单里登记的表必须真实存在：防止模型改名/删表后清单还留着幽灵条目。"""

    tables, _ = _tenant_scoped_tables()
    known = {*tables, "*"}
    for module, allowed in SCOPE_EXEMPTIONS.items():
        for table in allowed:
            assert table in known, f"{module} 豁免了不存在的表 {table}"
        assert Path(BACKEND_ROOT / module).exists(), f"{module} 已不存在，请从豁免清单删除"


def test_exemption_list_size_is_bounded() -> None:
    """豁免模块数量有上限：新增直连点必须同时抬高上限，等于强迫它在复审里被讨论。"""

    assert len(SCOPE_EXEMPTIONS) <= MAX_EXEMPT_MODULES, (
        f"直连租户级表的模块已达 {len(SCOPE_EXEMPTIONS)} 个（上限 {MAX_EXEMPT_MODULES}）；"
        "请改为通过 TenantScopedRepository 访问，或在简报里说明为什么不能"
    )


def test_only_exempted_modules_touch_tenant_tables() -> None:
    """核心断言：除豁免清单外，`app/` 里不得有任何模块直接查租户级表。"""

    tables, class_to_table = _tenant_scoped_tables()
    offenders: list[str] = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        relative = path.relative_to(BACKEND_ROOT).as_posix()
        found = _touching_tables(relative, class_to_table, tables)
        if not found:
            continue
        allowed = SCOPE_EXEMPTIONS.get(relative)
        if allowed is None:
            offenders.append(f"{relative} 直接访问 {sorted(found)}，但未登记豁免，也未走仓储")
            continue
        if "*" in allowed:
            continue
        unexpected = sorted(found - set(allowed))
        if unexpected:
            offenders.append(f"{relative} 访问了未豁免的表 {unexpected}")

    assert not offenders, "数据范围只能经仓储基类注入（简报 §2-E）：\n" + "\n".join(offenders)


def test_business_read_paths_are_not_exempted() -> None:
    """业务读接口（api/ 与业务服务）不得出现在豁免清单里：它们必须走仓储。"""

    for module in SCOPE_EXEMPTIONS:
        assert not module.startswith("app/api/"), f"接口层 {module} 不应直连租户表"
