"""认证依赖：把访问令牌解析为请求主体（Principal），并强制 realm↔连接绑定。

关键约束（TD-074）：
- **租户 realm** 的请求只使用租户连接（`db_session(tenant_id=...)`），身份与权限全部在
  RLS 上下文内读取；
- **平台 realm** 的请求只使用平台连接（`db_session(platform=True)`）；
- 两种令牌的 `aud` 不同，`decode_access_token` 会拒绝跨 realm 混用；
- 身份/权限/状态**每次请求从数据库读取**（不放进令牌快照），因此 `token_version` 自增、
  账号停用、权限变更都能立即生效；`must_change_password` 门禁只用令牌 claim（改密接口
  会自增 `token_version`，不会出现"改完还被挡"）。
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import revocation
from app.auth.tokens import Realm, TokenError, decode_access_token
from app.config import get_settings
from app.db.session import db_session
from app.rbac.scopes import DataScopeContext, scope_context_from_rows
from app.tenant import context as tenant_context

logger = logging.getLogger(__name__)

# 首登改密期间仍然允许访问的接口（**精确路径**，不做后缀匹配，避免未来路由误放行）
_GATE_ALLOWED_SUFFIXES = (
    "/auth/change-password",
    "/auth/logout",
    "/auth/me",
)

# 账号删除/撤权保留期只读态（DEL-03/04）：除安全方法（GET/HEAD/OPTIONS）与精确白名单
# 路径外，所有请求一律 403。白名单只放登出与本人申诉提交（DEL-04）。
_READONLY_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_READONLY_ALLOWED_SUFFIXES = ("/auth/logout", "/campus/account-termination/appeal")


def _is_readonly_path_allowed(path: str) -> bool:
    """只读态白名单（去尾斜杠后精确比较，前缀取配置的 api_prefix）。"""

    prefix = get_settings().api_prefix.rstrip("/")
    normalized = path.rstrip("/") or "/"
    return normalized in {f"{prefix}{suffix}" for suffix in _READONLY_ALLOWED_SUFFIXES}


# 每请求解析当前主体数据范围的 SQL（RBAC-02；判据本身在 `app/rbac/scopes.py`）。
# 为什么在租户连接里查：`data_scopes` 是租户级表，RLS 已经挡掉跨租，所以不额外拼 tenant 条件；
# 角色范围与用户范围**取并集**（矩阵 §2：用户级授权是"额外给"，不是"收窄"）。
DATA_SCOPE_SELECT_SQL: str = """
    select distinct s.scope_type, s.scope_id::text
    from data_scopes s
    where s.user_id = :uid
       or exists (
           select 1 from user_roles ur
           where ur.user_id = :uid and ur.role_id = s.role_id
       )
"""


def _is_gate_allowed(path: str) -> bool:
    """路径是否在首登改密白名单内（去尾斜杠后精确比较，前缀取配置的 api_prefix）。"""

    prefix = get_settings().api_prefix.rstrip("/")
    normalized = path.rstrip("/") or "/"
    return normalized in {f"{prefix}{suffix}" for suffix in _GATE_ALLOWED_SUFFIXES}


@dataclass(frozen=True, slots=True)
class Principal:
    """已认证主体（每次请求从数据库解析，不缓存权限快照）。"""

    user_id: UUID
    realm: Realm
    tenant_id: UUID | None
    jti: UUID
    session_id: UUID
    expires_at: datetime
    must_change_password: bool
    roles: frozenset[str]
    permissions: frozenset[str]
    # 数据范围类型（RBAC-02，M1-E2 口径 ⑨⑩）：角色 + 用户两条绑定取并集；
    # 平台主体恒为空集（平台不按"学校/本人"划数据，跨租可见性由 `platform.*` 权限单独决定）。
    scope_types: frozenset[str] = frozenset()
    # class 范围的 scope_id 集合（M2-ORG01-03 D1；空集 = 没有班级范围授权）
    class_ids: frozenset[UUID] = frozenset()
    # 认证租户的权威学校名称/代码（TD-361 范围分类；不接受请求体覆盖）
    school_names: frozenset[str] = frozenset()
    # 当前会话是否完成过 MFA（来自访问令牌 amr；改密重签时原样保留）
    mfa_verified: bool = False
    # 是否处于账号删除/撤权保留期只读态（DEL-03；每次请求从 users.status 读取）
    read_only: bool = False

    def has_permission(self, code: str) -> bool:
        """是否具备某权限码。"""

        return code in self.permissions

    @property
    def scope_context(self) -> DataScopeContext:
        """当前主体的数据范围判据（传给仓储做服务端过滤）。

        解析不到任何范围行 → 空集 → 看不到数据（fail-closed，不回退成全校）。
        """

        return DataScopeContext(
            subject_user_id=self.user_id, scope_types=self.scope_types,
            class_ids=self.class_ids,
        )


@dataclass(frozen=True, slots=True)
class _Identity:
    """一次数据库读取的结果（状态、令牌版本、角色、权限码、数据范围）。"""

    active: bool
    read_only: bool
    token_version: int
    roles: frozenset[str]
    permissions: frozenset[str]
    scope_types: frozenset[str] = frozenset()
    class_ids: frozenset[UUID] = frozenset()
    school_names: frozenset[str] = frozenset()


async def _must_change_password(
    session: AsyncSession, user_id: UUID, *, tenant: bool
) -> bool:
    """以数据库为准判断是否处于首登改密状态（claim 可能滞后 ≤15 分钟）。"""

    table = "users" if tenant else "platform_users"
    value = await session.scalar(
        text(f"select must_change_password from {table} where id = :uid"),  # nosec B608 - 表名来自布尔分支
        {"uid": user_id},
    )
    return bool(value)


def _unauthorized(message: str) -> HTTPException:
    """统一的 401 响应（不回显令牌内容）。"""

    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=message,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _parse_bearer(authorization: str | None) -> str:
    """从 Authorization 头提取 Bearer 令牌。"""

    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("缺少访问令牌")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise _unauthorized("缺少访问令牌")
    return token


async def _tenant_identity(session: AsyncSession, user_id: UUID) -> _Identity:
    """在租户连接内读取用户状态、token_version、角色、权限码与数据范围。"""

    row = (
        await session.execute(
            text(
                "select u.status, u.token_version, t.name as school_name, "
                "t.school_code from users u "
                "join tenants t on t.id = u.tenant_id where u.id = :uid"
            ),
            {"uid": user_id},
        )
    ).mappings().one_or_none()
    if row is None:
        raise _unauthorized("令牌无效")

    role_rows: Sequence[str] = (
        await session.execute(
            text(
                "select r.code from user_roles ur "
                "join roles r on r.id = ur.role_id and r.tenant_id = ur.tenant_id "
                "where ur.user_id = :uid"
            ),
            {"uid": user_id},
        )
    ).scalars().all()
    permission_rows: Sequence[str] = (
        await session.execute(
            text(
                "select distinct p.code from user_roles ur "
                "join role_permissions rp on rp.role_id = ur.role_id "
                "and rp.tenant_id = ur.tenant_id "
                "join permissions p on p.id = rp.permission_id "
                "where ur.user_id = :uid"
            ),
            {"uid": user_id},
        )
    ).scalars().all()
    scope_rows = (await session.execute(text(DATA_SCOPE_SELECT_SQL), {"uid": user_id})).all()
    # 未知的 scope_type 在这里会抛 ValueError：脏数据宁可让请求 500，也不能退化成「不过滤」放行整表
    scope = scope_context_from_rows(
        subject_user_id=user_id,
        rows=[
            (str(scope_row[0]), None if scope_row[1] is None else str(scope_row[1]))
            for scope_row in scope_rows
        ],
    )
    # retention_readonly 允许登录（只读会话）；其余非 active 状态仍按不可用拒绝。
    read_only = row["status"] == "retention_readonly"
    return _Identity(
        active=row["status"] == "active" or read_only,
        read_only=read_only,
        token_version=int(row["token_version"]),
        roles=frozenset(str(code) for code in role_rows),
        permissions=frozenset(str(code) for code in permission_rows),
        scope_types=scope.scope_types,
        class_ids=scope.class_ids,
        school_names=frozenset(
            value for value in (row["school_name"], row["school_code"]) if value
        ),
    )


async def _platform_identity(session: AsyncSession, user_id: UUID) -> _Identity:
    """在平台连接内读取平台账号状态、token_version、角色与权限码。

    平台主体没有 `data_scopes`（矩阵 §5-11：范围是租户侧概念），`scope_types` 恒为空集。
    """

    row = (
        await session.execute(
            text("select status, token_version from platform_users where id = :uid"),
            {"uid": user_id},
        )
    ).mappings().one_or_none()
    if row is None:
        raise _unauthorized("令牌无效")

    role_rows: Sequence[str] = (
        await session.execute(
            text(
                "select r.code from platform_user_roles ur "
                "join platform_roles r on r.id = ur.platform_role_id "
                "where ur.platform_user_id = :uid"
            ),
            {"uid": user_id},
        )
    ).scalars().all()
    permission_rows: Sequence[str] = (
        await session.execute(
            text(
                "select distinct p.code from platform_user_roles ur "
                "join platform_role_permissions rp on rp.platform_role_id = ur.platform_role_id "
                "join permissions p on p.id = rp.permission_id "
                "where ur.platform_user_id = :uid"
            ),
            {"uid": user_id},
        )
    ).scalars().all()
    return _Identity(
        active=row["status"] == "active",
        read_only=False,
        token_version=int(row["token_version"]),
        roles=frozenset(str(code) for code in role_rows),
        permissions=frozenset(str(code) for code in permission_rows),
    )


async def get_current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """解析并校验访问令牌，返回请求主体。

    异常:
        HTTPException: 401（令牌缺失/无效/过期/账号停用/版本不匹配/已登出）、
            403（首登未改密访问受限接口）。
    """

    settings = get_settings()
    token = _parse_bearer(authorization)
    try:
        claims = decode_access_token(settings, token)
    except TokenError as exc:
        raise _unauthorized(exc.message) from exc

    if not await revocation.is_active(
        str(claims.jti), claims.session_id, realm=claims.realm
    ):
        raise _unauthorized("该设备已被退出登录")

    must_change_password = claims.must_change_password
    if claims.realm == "tenant":
        if claims.tenant_id is None:
            raise _unauthorized("令牌无效")
        async with db_session(tenant_id=claims.tenant_id) as session:
            identity = await _tenant_identity(session, claims.subject)
            must_change_password = await _must_change_password(session, claims.subject, tenant=True)
    else:
        async with db_session(platform=True) as session:
            identity = await _platform_identity(session, claims.subject)
            must_change_password = await _must_change_password(
                session, claims.subject, tenant=False
            )

    if not identity.active:
        raise _unauthorized("账号不可用，请联系管理员")
    if identity.token_version != claims.token_version:
        raise _unauthorized("登录已失效，请重新登录")

    tenant_context.bind_context(
        tenant_context.RequestContext(
            realm=claims.realm,
            user_id=claims.subject,
            tenant_id=claims.tenant_id,
            roles=identity.roles,
            permissions=identity.permissions,
            request_id=getattr(request.state, "request_id", None),
        )
    )

    if (
        identity.read_only
        and request.method.upper() not in _READONLY_SAFE_METHODS
        and not _is_readonly_path_allowed(request.url.path)
    ):
        await _audit_readonly_denied(
            claims.subject, claims.tenant_id, request
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号处于删除保留期，仅可查看与申诉",
            headers={"X-Auth-Error": "ACCOUNT_RETENTION_READONLY"},
        )

    if (
        must_change_password
        and not identity.read_only
        and not _is_gate_allowed(request.url.path)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="首次登录必须修改密码后才能使用其他功能",
            headers={"X-Auth-Error": "PASSWORD_CHANGE_REQUIRED"},
        )

    return Principal(
        user_id=claims.subject,
        realm=claims.realm,
        tenant_id=claims.tenant_id,
        must_change_password=must_change_password,
        jti=claims.jti,
        session_id=claims.session_id,
        expires_at=claims.expires_at,
        roles=identity.roles,
        permissions=identity.permissions,
        scope_types=identity.scope_types,
        class_ids=identity.class_ids,
        school_names=identity.school_names,
        mfa_verified=claims.mfa_verified,
        read_only=identity.read_only,
    )


CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


async def get_optional_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal | None:
    """可选主体：无/无效令牌时返回 None（供"仅凭 HttpOnly Cookie 登出"这类接口使用）。

    注意：这类接口**不得**依赖主体做安全判定——真正凭证是刷新令牌（哈希比对后才撤销）。
    """

    if not authorization:
        return None
    try:
        return await get_current_principal(request, authorization)
    except HTTPException:
        return None


OptionalPrincipal = Annotated[Principal | None, Depends(get_optional_principal)]


async def ensure_permission(
    principal: Principal, code: str, request: Request, *, realm: Realm = "tenant"
) -> None:
    """命令式权限检查（供按审批类型动态分发等场景复用同一拒绝审计口径）。

    与 `require_permission` 依赖检查保持同一行为：realm 不符或缺少权限码时，
    记录 `auth.permission.denied` 审计（best-effort）并抛出 403。
    """

    if principal.realm != realm:
        await _audit_denied(principal, code, request, reason="realm_mismatch")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="当前身份不允许访问该接口",
        )
    if not principal.has_permission(code):
        await _audit_denied(principal, code, request, reason="missing_permission")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"缺少权限：{code}",
        )


async def ensure_any_permission(
    principal: Principal,
    codes: Sequence[str],
    request: Request,
    *,
    realm: Realm = "tenant",
) -> None:
    """命令式"任一权限码"检查（用于按审批类型动态分发前的入口门禁）。

    与 `ensure_permission` 同一拒绝审计口径；拒绝时把候选码以 `|` 连接作为
    `resource_id`，表明需要其中任意一个权限。
    """

    candidates = tuple(codes)
    if not candidates:
        raise ValueError("codes 不能为空")
    audit_code = "|".join(candidates)
    if principal.realm != realm:
        await _audit_denied(principal, audit_code, request, reason="realm_mismatch")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="当前身份不允许访问该接口",
        )
    if not any(principal.has_permission(code) for code in candidates):
        await _audit_denied(principal, audit_code, request, reason="missing_permission")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"缺少权限：{' 或 '.join(candidates)}",
        )


def require_permission(code: str, *, realm: Realm) -> object:
    """构造"需要某权限码且限定 realm"的依赖。

    **realm 必传**：权限目录是全局的（platform.* 与校方/C 端码同表），数据库层也不能保证
    租户角色不会引用 platform.* 码；因此平台路由必须传 `realm="platform"`，租户/C 端路由必须
    传 `realm="tenant"`，仅靠权限码不足以构成路由级边界（审查 B1、M1-E1 简报 §3.3）。

    校验失败时写 `auth.permission.denied` 审计（含真实主体与拒绝原因），再返回 403；
    审计写入失败不影响拒绝结果（权限校验绝不因审计故障放行）。

    依赖函数上带 `__rbac_permission__`/`__rbac_realm__` 标记，供路由鉴权清单测试
    （`tests/test_route_permission_manifest_unit.py`）从依赖树读回声明，避免装饰器双写漂移。
    """

    async def _dependency(request: Request, principal: CurrentPrincipal) -> Principal:
        await ensure_permission(principal, code, request, realm=realm)
        return principal

    _dependency.__rbac_permission__ = code  # type: ignore[attr-defined]
    _dependency.__rbac_realm__ = realm  # type: ignore[attr-defined]
    return Depends(_dependency)


async def _audit_denied(
    principal: "Principal", code: str, request: Request, *, reason: str = "missing_permission"
) -> None:
    """记录一次权限拒绝（best-effort）。"""

    from app.audit.writer import append_audit
    from app.core.metrics import record_audit_write_failure, record_permission_denial

    # 指标先记：即使审计写失败，"拒绝发生了"这件事也要在 /metrics 上可见。
    record_permission_denial(principal.realm, reason)
    flushed = False
    try:
        if principal.realm == "platform":
            async with db_session(platform=True) as session:
                await append_audit(
                    session,
                    action="auth.permission.denied",
                    resource_type="permission",
                    resource_id=code,
                    actor_realm="platform",
                    actor_id=principal.user_id,
                    result="failure",
                    metadata={"path": request.url.path, "reason": reason},
                    request_id=getattr(request.state, "request_id", None),
                )
                flushed = True
        elif principal.tenant_id is not None:
            async with db_session(tenant_id=principal.tenant_id) as session:
                await append_audit(
                    session,
                    action="auth.permission.denied",
                    resource_type="permission",
                    resource_id=code,
                    actor_realm="tenant",
                    actor_id=principal.user_id,
                    tenant_id=principal.tenant_id,
                    result="failure",
                    metadata={"path": request.url.path, "reason": reason},
                    request_id=getattr(request.state, "request_id", None),
                )
                flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断权限拒绝
        if flushed:
            # append_audit 已成功 flush，异常只能来自事务提交；它记不到这里，补一次计数。
            record_audit_write_failure("auth.permission.denied")
        # 拒绝仍然生效，但"谁在什么时候被挡了"必须留下痕迹供运维排查——静默吞掉
        # 等于安全事件失去可观测性。
        # 只记异常类型，不用 exc_info：SQLAlchemy 会把 `[SQL: ...] [parameters: ...]` 拼进
        # 异常字符串，打开 traceback 就等于把 SQL 参数（路径、主体 id）写进日志（红线）。
        logger.warning(
            "权限拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"permission": code},
        )
        return


async def _audit_readonly_denied(
    actor_id: UUID, tenant_id: UUID | None, request: Request
) -> None:
    """保留期只读账号的写请求被拒留痕（best-effort，不改变 403 结果）。

    metadata 只落方法与路径（不含查询串/请求体，避免把申诉理由等正文写进审计）。
    """

    from app.audit.writer import append_audit
    from app.core.metrics import record_audit_write_failure, record_permission_denial

    record_permission_denial("tenant", "account_retention_readonly")
    if tenant_id is None:
        return
    flushed = False
    try:
        async with db_session(tenant_id=tenant_id) as session:
            await append_audit(
                session,
                action="auth.account_retention_readonly.denied",
                resource_type="session",
                resource_id=str(actor_id),
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="failure",
                metadata={"method": request.method.upper(), "path": request.url.path},
                request_id=getattr(request.state, "request_id", None),
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断拒绝
        if flushed:
            record_audit_write_failure("auth.account_retention_readonly.denied")
        logger.warning(
            "只读保留期拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
        )
