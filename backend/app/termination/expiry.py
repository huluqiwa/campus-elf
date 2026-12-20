"""账号删除/撤权到期匿名化、删除证明与后台 worker（M5-DEL-05）。

口径见 `docs/design-briefs/M5-DEL-05.md`（D1–D8）：

- 只处理 `account_termination_requests.status='RETENTION_READONLY'` 且
  `retention_end_at <= now()` 的申请；`APPEALED`/`FROZEN` 天然不在扫描范围。
- 每笔申请一个租户事务：申请行 `FOR UPDATE SKIP LOCKED` → 用户行 `FOR UPDATE`
  → 原地匿名化（`users.status='deleted'` 墓碑）+ 按 A5 矩阵清理/脱敏 → 写对象证据
  → 插入 `deletion_proofs`、申请转 `ANONYMIZED`、写 `anonymized` 事件与系统审计 → 提交。
- 对象先写、数据库后提交；任一步失败回滚事务并 best-effort 删除证据对象，下轮重试。
- 单申请失败隔离（计 `failed`）；锁内申请已不在到期集合或用户状态异常计 `skipped`，
  不写业务副作用。
- 日志只含租户/申请 ID 与错误类型，不含旧登录名、邮箱、姓名、聊天正文或理由。
"""

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.writer import append_audit
from app.auth import revocation
from app.config import get_settings
from app.db.session import db_session
from app.storage.objects import ObjectStore, build_object_store

logger = logging.getLogger(__name__)

EXPIRY_BATCH_SIZE = 50
BACKUP_RETENTION_DAYS = 180
DELETION_SCOPE_POLICY = "A5"
DELETION_SCOPE_SCHEMA_VERSION = 1

AUDIT_ACTION_ANONYMIZED = "school.account_termination.anonymized"
RESOURCE_TYPE_REQUEST = "account_termination_request"

ANONYMIZED_DISPLAY_NAME = "已注销用户"
ANONYMIZED_LEAVE_REASON = "[已匿名化]"

# `deletion_scope_json.counts` 的固定键集合（含 0 也入账）。
COUNT_KEYS: tuple[str, ...] = (
    "users_anonymized",
    "refresh_tokens_revoked",
    "password_history_deleted",
    "password_reset_tokens_deleted",
    "mfa_recovery_codes_deleted",
    "user_roles_deleted",
    "data_scopes_deleted",
    "class_references_cleared",
    "teacher_profiles_deleted",
    "student_profiles_deleted",
    "conversations_anonymized",
    "conversation_messages_anonymized",
    "ai_feedback_anonymized",
    "leave_requests_redacted",
    "leave_approvals_redacted",
    "termination_approvals_redacted",
)

# 仅断链到墓碑 UUID、保留自由文本/合规记录的留存表清单（TD-573；非穷尽，其余表同样仅保留墓碑引用）。
RETAINED_TABLES: tuple[str, ...] = (
    "academic_year_rollovers",
    "ai_feedback_replies",
    "approval_actions",
    "approval_requests",
    "approval_steps",
    "audit_logs",
    "chat_trace_spans",
    "chat_traces",
    "import_jobs",
    "import_row_errors",
    "kb_build_events",
    "kb_build_jobs",
    "kb_chunk_edits",
    "kb_chunks",
    "kb_document_audiences",
    "kb_document_versions",
    "kb_documents",
    "kb_index_versions",
    "kb_publish_aliases",
    "kb_test_runs",
    "leave_status_history",
    "message_deliveries",
    "message_threads",
    "messages",
    "outbox_events",
)

SCOPE_ACTIONS: dict[str, str] = {
    "users": "anonymized_in_place",
    "refresh_tokens": "revoked_active_families",
    "auth_auxiliary": "deleted",
    "profiles": "deleted",
    "conversations": "anonymized_and_soft_deleted",
    "conversation_messages": "content_cleared_and_soft_deleted",
    "ai_feedback": "anonymized_per_a6",
    "leave_requests": "direct_identifier_snapshots_redacted",
    "leave_approvals": "snapshot_redacted",
    "termination_approvals": "payload_direct_identifiers_redacted",
    "other_records": "retained_by_tombstone_uuid",
}


def _json_default(value: Any) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"对象无法序列化为 JSON：{type(value).__name__}")


def canonical_json_bytes(payload: Any) -> bytes:
    """规范 JSON：键排序、紧凑分隔、UTF-8、不转义非 ASCII。"""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    ).encode("utf-8")


def compute_scope_hash(scope: Mapping[str, Any]) -> str:
    """对规范 JSON 的 UTF-8 字节取 SHA-256 十六进制。"""

    return hashlib.sha256(canonical_json_bytes(dict(scope))).hexdigest()


def build_deletion_scope(counts: Mapping[str, int]) -> dict[str, Any]:
    """组装 `deletion_scope_json`：只含行为、计数、留存清单与策略版本，不含任何 PII。"""

    normalized_counts = {key: int(counts.get(key, 0)) for key in COUNT_KEYS}
    return {
        "schema_version": DELETION_SCOPE_SCHEMA_VERSION,
        "policy": DELETION_SCOPE_POLICY,
        "counts": normalized_counts,
        "actions": dict(SCOPE_ACTIONS),
        "retained": list(RETAINED_TABLES),
    }


def backup_expiry_at(generated_at: datetime) -> datetime:
    """备份到期时间 = 生成时间 + 180 天。"""

    return generated_at + timedelta(days=BACKUP_RETENTION_DAYS)


def evidence_object_key(tenant_id: UUID, request_id: UUID) -> str:
    """删除证明对象 key（按租户与申请隔离，重试覆盖同一 key）。"""

    return f"account-termination/{tenant_id}/{request_id}/deletion-proof.json"


def build_deletion_evidence(
    scope: Mapping[str, Any],
    *,
    scope_hash: str,
    generated_at: datetime,
    backup_expiry_at: datetime,
    request_id: UUID,
    tenant_id: UUID,
) -> dict[str, Any]:
    """证据对象体：范围 JSON 附加哈希、时间、申请与租户标识（不含旧 PII）。"""

    evidence: dict[str, Any] = dict(scope)
    evidence.update(
        {
            "scope_hash": scope_hash,
            "generated_at": generated_at.isoformat(),
            "backup_expiry_at": backup_expiry_at.isoformat(),
            "request_id": str(request_id),
            "tenant_id": str(tenant_id),
        }
    )
    return evidence


def anon_subject_no(subject_user_id: UUID) -> str:
    """合规记录中的匿名占位编号：`ANON-<user_uuid 前 12 位>`。"""

    return f"ANON-{subject_user_id.hex[:12]}"


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def _execute_count(
    session: AsyncSession, sql: str, params: dict[str, Any]
) -> int:
    result = await session.execute(text(sql), params)
    return _rowcount(result)


async def _anonymize_subject_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    subject_user_id: UUID,
    request_id: UUID,
) -> tuple[dict[str, int], list[UUID]]:
    """在已锁定申请与用户的事务内执行 A5 匿名化/脱敏；返回计数与待清会话家族。"""

    params: dict[str, Any] = {"tid": tenant_id, "uid": subject_user_id}
    anon_no = anon_subject_no(subject_user_id)
    anon_login = f"anon-{subject_user_id}"
    deleted_password = f"!deleted-{subject_user_id}"
    counts = {key: 0 for key in COUNT_KEYS}

    # 1) 用户行原地匿名化为墓碑（锁内已确认 status='retention_readonly'）。
    users_updated = await _execute_count(
        session,
        """
        update users
           set status = 'deleted',
               login_id = :anon_login,
               display_name = null,
               email = null,
               password_hash = :deleted_password,
               must_change_password = false,
               mfa_secret_enc = null,
               mfa_enabled = false,
               mfa_last_used_step = null,
               last_login_at = null,
               failed_login_attempts = 0,
               failed_login_window_started_at = null,
               locked_until = null,
               password_changed_at = null,
               token_version = token_version + 1,
               updated_at = now()
         where tenant_id = :tid and id = :uid and status = 'retention_readonly'
        """,
        {**params, "anon_login": anon_login, "deleted_password": deleted_password},
    )
    if users_updated != 1:
        raise RuntimeError(
            f"到期匿名化更新用户行数异常（期望 1，实际 {users_updated}）"
        )
    counts["users_anonymized"] = users_updated

    # 2) 撤销未撤销且未过期的刷新令牌（不物理删除），收集家族 id 供提交后清 Redis。
    family_result = await session.execute(
        text(
            """
            update refresh_tokens
               set revoked_at = now(), revoked_reason = 'account_deleted'
             where tenant_id = :tid
               and user_id = :uid
               and revoked_at is null
               and expires_at > now()
            returning family_id
            """
        ),
        params,
    )
    family_rows: list[UUID] = list(family_result.scalars().all())
    counts["refresh_tokens_revoked"] = len(family_rows)
    families = sorted(set(family_rows))

    # 3) 删除认证附属表本人行（固定表名 + 静态 SQL，避免动态拼接）。
    auth_aux_deletes: tuple[tuple[str, str], ...] = (
        (
            "password_history_deleted",
            "delete from password_history where tenant_id = :tid and user_id = :uid",
        ),
        (
            "password_reset_tokens_deleted",
            "delete from password_reset_tokens where tenant_id = :tid and user_id = :uid",
        ),
        (
            "mfa_recovery_codes_deleted",
            "delete from mfa_recovery_codes where tenant_id = :tid and user_id = :uid",
        ),
        (
            "user_roles_deleted",
            "delete from user_roles where tenant_id = :tid and user_id = :uid",
        ),
        (
            "data_scopes_deleted",
            "delete from data_scopes where tenant_id = :tid and user_id = :uid",
        ),
    )
    for key, sql in auth_aux_deletes:
        counts[key] = await _execute_count(session, sql, params)

    # 4) 班级班主任/辅导员引用只清除指向主体的列；再删除教师/学生档案。
    counts["class_references_cleared"] = await _execute_count(
        session,
        """
        update classes
           set head_teacher_id = case when head_teacher_id = :uid then null else head_teacher_id end,
               counselor_id = case when counselor_id = :uid then null else counselor_id end,
               updated_at = now()
         where tenant_id = :tid
           and (head_teacher_id = :uid or counselor_id = :uid)
        """,
        params,
    )
    counts["teacher_profiles_deleted"] = await _execute_count(
        session,
        "delete from teachers where tenant_id = :tid and user_id = :uid",
        params,
    )
    counts["student_profiles_deleted"] = await _execute_count(
        session,
        "delete from students where tenant_id = :tid and user_id = :uid",
        params,
    )

    # 5) AI 会话/消息立即匿名化（保留行壳与 token 统计；trace 无正文只留墓碑引用）。
    counts["conversations_anonymized"] = await _execute_count(
        session,
        """
        update conversations
           set title = null, status = 'deleted', updated_at = now()
         where tenant_id = :tid and user_id = :uid
        """,
        params,
    )
    counts["conversation_messages_anonymized"] = await _execute_count(
        session,
        """
        update conversation_messages cm
           set content = '',
               reasoning_summary = null,
               citations_json = null,
               status = 'deleted',
               updated_at = now()
          from conversations c
         where cm.tenant_id = :tid
           and c.tenant_id = :tid
           and cm.conversation_id = c.id
           and c.user_id = :uid
        """,
        params,
    )

    # 6) AI 反馈复用 A6 匿名化不变量。
    counts["ai_feedback_anonymized"] = await _execute_count(
        session,
        """
        update ai_feedback
           set user_id = null,
               comment = null,
               content_snapshot_enc = null,
               status = 'anonymized',
               updated_at = now()
         where tenant_id = :tid and user_id = :uid
        """,
        params,
    )

    # 7) 请假记录保留，脱敏直接标识快照；对应审批单标题与载荷同步脱敏。
    counts["leave_requests_redacted"] = await _execute_count(
        session,
        """
        update leave_requests
           set student_name = cast(:anon_name as text),
               student_no = cast(:anon_no as text),
               reason = cast(:anon_reason as text),
               updated_at = now()
         where tenant_id = :tid and student_id = :uid
        """,
        {
            **params,
            "anon_name": ANONYMIZED_DISPLAY_NAME,
            "anon_no": anon_no,
            "anon_reason": ANONYMIZED_LEAVE_REASON,
        },
    )
    counts["leave_approvals_redacted"] = await _execute_count(
        session,
        """
        update approval_requests ar
           set title = cast(:anon_name as text)
                   || ' 请假申请（' || coalesce(lr.days::text, '') || '天）',
               payload_json = coalesce(ar.payload_json, '{}'::jsonb)
                   || jsonb_build_object(
                       'student_name', cast(:anon_name as text),
                       'student_no', cast(:anon_no as text),
                       'reason', cast(:anon_reason as text)
                   ),
               updated_at = now()
          from leave_requests lr
         where ar.tenant_id = :tid
           and lr.tenant_id = :tid
           and ar.leave_request_id = lr.id
           and lr.student_id = :uid
        """,
        {
            **params,
            "anon_name": ANONYMIZED_DISPLAY_NAME,
            "anon_no": anon_no,
            "anon_reason": ANONYMIZED_LEAVE_REASON,
        },
    )

    # 8) 终止审批单保留结果，脱敏直接标识快照并移除理由键（同一主体的所有终止审批
    #    载荷均属该主体的直接标识快照，一并断链）。
    counts["termination_approvals_redacted"] = await _execute_count(
        session,
        """
        update approval_requests ar
           set payload_json = (
                   coalesce(ar.payload_json, '{}'::jsonb) - 'reason'
               ) || jsonb_build_object(
                   'subject_login_id', cast(:anon_no as text),
                   'subject_display_name', cast(:anon_name as text)
               ),
               updated_at = now()
          from account_termination_requests r
         where ar.tenant_id = :tid
           and r.tenant_id = :tid
           and ar.account_termination_request_id = r.id
           and r.subject_user_id = :uid
        """,
        {**params, "anon_name": ANONYMIZED_DISPLAY_NAME, "anon_no": anon_no},
    )

    return counts, families


async def _process_expired_request(
    *,
    store: ObjectStore,
    tenant_id: UUID,
    request_id: UUID,
) -> str:
    """处理单笔到期申请（独立租户事务）；返回 `processed` 或 `skipped`，异常向上抛。"""

    object_key: str | None = None
    families: list[UUID] = []
    try:
        async with db_session(tenant_id=tenant_id) as session:
            request_row = (
                await session.execute(
                    text(
                        """
                        select id, subject_user_id
                          from account_termination_requests
                         where tenant_id = :tid
                           and id = :rid
                           and status = 'RETENTION_READONLY'
                           and retention_end_at <= now()
                         for update skip locked
                        """
                    ),
                    {"tid": tenant_id, "rid": request_id},
                )
            ).mappings().first()
            if request_row is None:
                return "skipped"
            subject_user_id: UUID = request_row["subject_user_id"]

            user_row = (
                await session.execute(
                    text(
                        """
                        select id, status
                          from users
                         where tenant_id = :tid and id = :uid
                         for update
                        """
                    ),
                    {"tid": tenant_id, "uid": subject_user_id},
                )
            ).mappings().first()
            if user_row is None:
                logger.warning(
                    "到期匿名化跳过：主体不存在（request_id=%s, reason=subject_missing）",
                    request_id,
                )
                return "skipped"
            if user_row["status"] != "retention_readonly":
                logger.warning(
                    "到期匿名化跳过：主体状态异常（request_id=%s, reason=subject_status_mismatch）",
                    request_id,
                )
                return "skipped"

            counts, families = await _anonymize_subject_in_session(
                session,
                tenant_id=tenant_id,
                subject_user_id=subject_user_id,
                request_id=request_id,
            )
            scope = build_deletion_scope(counts)
            scope_hash = compute_scope_hash(scope)
            generated_at = datetime.now(UTC)
            expires_at = backup_expiry_at(generated_at)
            proof_id = uuid4()
            object_key = evidence_object_key(tenant_id, request_id)
            evidence = build_deletion_evidence(
                scope,
                scope_hash=scope_hash,
                generated_at=generated_at,
                backup_expiry_at=expires_at,
                request_id=request_id,
                tenant_id=tenant_id,
            )

            await store.put(
                object_key, canonical_json_bytes(evidence), "application/json"
            )

            await session.execute(
                text(
                    """
                    insert into deletion_proofs (
                        id, tenant_id, request_id, scope_hash,
                        backup_expiry_at, generated_at, evidence_object_key
                    ) values (
                        :proof_id, :tid, :rid, :scope_hash,
                        :backup_expiry_at, :generated_at, :object_key
                    )
                    """
                ),
                {
                    "proof_id": proof_id,
                    "tid": tenant_id,
                    "rid": request_id,
                    "scope_hash": scope_hash,
                    "backup_expiry_at": expires_at,
                    "generated_at": generated_at,
                    "object_key": object_key,
                },
            )
            updated = await session.execute(
                text(
                    """
                    update account_termination_requests
                       set status = 'ANONYMIZED',
                           proof_id = :proof_id,
                           deletion_scope_json = cast(cast(:scope_json as text) as jsonb),
                           updated_at = now()
                     where tenant_id = :tid
                       and id = :rid
                       and status = 'RETENTION_READONLY'
                    """
                ),
                {
                    "proof_id": proof_id,
                    "tid": tenant_id,
                    "rid": request_id,
                    "scope_json": json.dumps(
                        scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                },
            )
            if _rowcount(updated) != 1:
                raise RuntimeError(
                    f"到期申请终态更新行数异常（期望 1，实际 {_rowcount(updated)}）"
                )
            await session.execute(
                text(
                    """
                    insert into account_termination_events (
                        tenant_id, request_id, event_type, actor_id,
                        reason, idempotency_key, request_hash
                    ) values (
                        :tid, :rid, 'anonymized', null, null, null, null
                    )
                    """
                ),
                {"tid": tenant_id, "rid": request_id},
            )
            await append_audit(
                session,
                action=AUDIT_ACTION_ANONYMIZED,
                resource_type=RESOURCE_TYPE_REQUEST,
                resource_id=str(request_id),
                actor_realm="system",
                actor_id=None,
                tenant_id=tenant_id,
                result="success",
                metadata={
                    "subject_user_id": str(subject_user_id),
                    "proof_id": str(proof_id),
                    "scope_hash": scope_hash,
                    "backup_expiry_at": expires_at.isoformat(),
                    "replaced_user_status": "retention_readonly",
                    "final_user_status": "deleted",
                    "counts": counts,
                    "notified": False,
                },
            )
    except Exception:
        if object_key is not None:
            try:
                await store.delete(object_key)
            except Exception as cleanup_exc:
                logger.warning(
                    "删除证明临时对象清理失败（request_id=%s, error=%s）",
                    request_id,
                    type(cleanup_exc).__name__,
                )
        raise

    # 提交后 best-effort 清 Redis 会话标记（失败由已落库的 refresh 撤销兜底）。
    try:
        await revocation.delete_sessions(families, realm="tenant")
    except Exception as cleanup_exc:
        logger.warning(
            "到期匿名化会话标记清理失败（request_id=%s, error=%s）",
            request_id,
            type(cleanup_exc).__name__,
        )
    return "processed"


async def _list_tenant_ids() -> list[UUID]:
    async with db_session(platform=True) as platform_session:
        result = await platform_session.execute(text("select id from tenants order by id"))
        return list(result.scalars().all())


async def _list_due_request_ids(
    tenant_id: UUID,
    *,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, datetime]]:
    """按 `(retention_end_at, id)` keyset 分页取到期候选（每页最多 50 条）。"""

    params: dict[str, Any] = {"tid": tenant_id, "batch_size": EXPIRY_BATCH_SIZE}
    if after is None:
        sql = """
            select id, retention_end_at
              from account_termination_requests
             where tenant_id = :tid
               and status = 'RETENTION_READONLY'
               and retention_end_at <= now()
             order by retention_end_at asc, id asc
             limit :batch_size
            """
    else:
        sql = """
            select id, retention_end_at
              from account_termination_requests
             where tenant_id = :tid
               and status = 'RETENTION_READONLY'
               and retention_end_at <= now()
               and (
                   retention_end_at > :after_end
                   or (retention_end_at = :after_end and id > :after_id)
               )
             order by retention_end_at asc, id asc
             limit :batch_size
            """
        params["after_end"], params["after_id"] = after
    async with db_session(tenant_id=tenant_id) as session:
        result = await session.execute(text(sql), params)
        return [(row[0], row[1]) for row in result.all()]


async def process_due_account_terminations(
    *,
    store: ObjectStore,
    tenant_ids: Sequence[UUID] | None = None,
) -> dict[str, int]:
    """逐租户扫描并处理到期申请；单申请失败隔离，返回汇总计数。

    参数:
        store: 对象存储实现（生产 S3 / 开发测试本地目录 / 测试注入假实现）。
        tenant_ids: 可选租户列表覆盖（测试用）；缺省经平台连接列出全部租户。

    返回值:
        `{"tenants", "candidates", "processed", "skipped", "failed"}` 计数。
    """

    resolved_tenant_ids = (
        list(tenant_ids) if tenant_ids is not None else await _list_tenant_ids()
    )
    candidates = 0
    processed = 0
    skipped = 0
    failed = 0
    for tenant_id in resolved_tenant_ids:
        cursor: tuple[datetime, UUID] | None = None
        while True:
            try:
                due_page = await _list_due_request_ids(tenant_id, after=cursor)
            except Exception as exc:
                logger.warning(
                    "到期扫描失败（tenant_id=%s, error=%s）", tenant_id, type(exc).__name__
                )
                failed += 1
                break
            if not due_page:
                break
            candidates += len(due_page)
            for request_id, _due_at in due_page:
                try:
                    outcome = await _process_expired_request(
                        store=store, tenant_id=tenant_id, request_id=request_id
                    )
                except Exception as exc:
                    logger.warning(
                        "到期匿名化失败（request_id=%s, error=%s）",
                        request_id,
                        type(exc).__name__,
                    )
                    failed += 1
                    continue
                if outcome == "processed":
                    processed += 1
                else:
                    skipped += 1
            cursor = (due_page[-1][1], due_page[-1][0])
            if len(due_page) < EXPIRY_BATCH_SIZE:
                break
    return {
        "tenants": len(resolved_tenant_ids),
        "candidates": candidates,
        "processed": processed,
        "skipped": skipped,
        "failed": failed,
    }


async def process_account_termination_expiry(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Arq cron 入口：按当前配置构造对象存储并处理到期申请。"""

    _ = ctx
    store = build_object_store(get_settings())
    return await process_due_account_terminations(store=store)