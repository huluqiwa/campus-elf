"""账号删除/撤权业务模型（M5 DEL-01/02/03 + APV-04；design §4.5；state-machines §8）。

口径（`docs/design-briefs/M5-DEL-01-03.md` D3-A）：

- `account_termination_requests` 是 5 天保留期状态机主单：提交即 `PENDING_APPROVAL`，
  审批通过进入 `RETENTION_READONLY`（`approved_by/retention_start_at/retention_end_at` 落库），
  驳回进入 `REJECTED`；冻结/申诉/到期删除/匿名化状态在 CHECK 中预留，后续功能点实现；
- 审批单关联以 `approval_requests.account_termination_request_id` 为唯一事实来源（与请假同构，
  不在此表冗余 `approval_request_id`）；同一用户同一时刻最多一份进行中申请（部分唯一索引）；
- 本表比 `design.md` 原列多 `idempotency_key/request_hash`（写操作幂等键 + 唯一约束）；
  `proof_id` 与 `deletion_proofs` 延后到 DEL-05 同迁移（见简报 D3-A）；
- 全表租户级：`tenant_id NOT NULL` + FORCE RLS + 租户角色策略（迁移负责）。
"""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin

INITIATOR_SELF = "SELF"
INITIATOR_ADMIN = "ADMIN"
INITIATORS = (INITIATOR_SELF, INITIATOR_ADMIN)

TERMINATION_REQUESTED = "REQUESTED"
TERMINATION_PENDING_APPROVAL = "PENDING_APPROVAL"
TERMINATION_PENDING_SAAS_REVIEW = "PENDING_SAAS_REVIEW"
TERMINATION_RETENTION_READONLY = "RETENTION_READONLY"
TERMINATION_APPEALED = "APPEALED"
TERMINATION_FROZEN = "FROZEN"
TERMINATION_REJECTED = "REJECTED"
TERMINATION_DELETED = "DELETED"
TERMINATION_ANONYMIZED = "ANONYMIZED"
TERMINATION_CANCELLED = "CANCELLED"
TERMINATION_STATUSES = (
    TERMINATION_REQUESTED,
    TERMINATION_PENDING_APPROVAL,
    TERMINATION_PENDING_SAAS_REVIEW,
    TERMINATION_RETENTION_READONLY,
    TERMINATION_APPEALED,
    TERMINATION_FROZEN,
    TERMINATION_REJECTED,
    TERMINATION_DELETED,
    TERMINATION_ANONYMIZED,
    TERMINATION_CANCELLED,
)
# 进行中的终止流程（占用「同一用户最多一份」的部分唯一索引）。
ACTIVE_TERMINATION_STATUSES = (
    TERMINATION_PENDING_APPROVAL,
    TERMINATION_PENDING_SAAS_REVIEW,
    TERMINATION_RETENTION_READONLY,
    TERMINATION_APPEALED,
    TERMINATION_FROZEN,
)
EVENT_TYPES = (
    "submitted",
    "approved",
    "rejected",
    "saas_approved",
    "saas_rejected",
    "appealed",
    "appeal_maintained",
    "appeal_revoked",
    "frozen",
    "unfrozen",
    "anonymized",
)

# A26 已确认：审批通过后保留期 5 天（只读 + 可申诉）。
RETENTION_PERIOD = timedelta(days=5)

_INITIATOR_SQL = ", ".join(f"'{value}'" for value in INITIATORS)
_STATUS_SQL = ", ".join(f"'{value}'" for value in TERMINATION_STATUSES)
_ACTIVE_STATUS_SQL = ", ".join(f"'{value}'" for value in ACTIVE_TERMINATION_STATUSES)
_EVENT_TYPE_SQL = ", ".join(f"'{value}'" for value in EVENT_TYPES)


class AccountTerminationRequest(
    UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base
):
    """账号删除/撤权申请（5 天保留期状态机主单）。"""

    __tablename__ = "account_termination_requests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="status_valid"),
        CheckConstraint(f"initiator_type IN ({_INITIATOR_SQL})", name="initiator_type_valid"),
        # 管理员不能给自己发起撤权（应走 C 端自助入口）。
        CheckConstraint(
            "NOT (initiator_type = 'ADMIN' AND requested_by = subject_user_id)",
            name="admin_not_self",
        ),
        # 状态与字段一致性：待审批为空；保留期必须齐全且截止晚于开始；
        # APPEALED 记申诉暂停起点；FROZEN 记冻结暂停起点与理由；暂停互斥。
        CheckConstraint(
            "("
            "(status IN ('PENDING_APPROVAL', 'PENDING_SAAS_REVIEW') AND approved_by IS NULL"
            " AND saas_reviewed_by IS NULL"
            " AND retention_start_at IS NULL AND retention_end_at IS NULL"
            " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
            " AND appeal_submitted_at IS NULL)"
            " OR (status = 'RETENTION_READONLY'"
            " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
            " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
            " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
            " AND retention_end_at > retention_start_at"
            " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
            " AND appeal_submitted_at IS NULL)"
            " OR (status = 'APPEALED'"
            " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
            " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
            " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
            " AND retention_end_at > retention_start_at"
            " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
            " AND appeal_submitted_at IS NOT NULL)"
            " OR (status = 'FROZEN'"
            " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
            " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
            " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
            " AND retention_end_at > retention_start_at"
            " AND freeze_started_at IS NOT NULL AND freeze_reason IS NOT NULL"
            " AND appeal_submitted_at IS NULL)"
            " OR (status IN ('REQUESTED', 'REJECTED', 'DELETED', 'ANONYMIZED', 'CANCELLED')"
            " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
            " AND appeal_submitted_at IS NULL)"
            ")",
            name="retention_fields_consistent",
        ),
        CheckConstraint(
            "approved_by IS NULL OR saas_reviewed_by IS NULL",
            name="approver_origin_exclusive",
        ),
        CheckConstraint(
            "(saas_reviewed_by IS NULL AND saas_reviewed_at IS NULL"
            " AND saas_review_decision IS NULL AND saas_review_reason IS NULL"
            " AND saas_review_idempotency_key IS NULL AND saas_review_hash IS NULL)"
            " OR (saas_reviewed_by IS NOT NULL AND saas_reviewed_at IS NOT NULL"
            " AND saas_review_decision IN ('approve', 'reject')"
            " AND saas_review_reason IS NOT NULL AND saas_review_reason <> ''"
            " AND char_length(saas_review_reason) <= 500"
            " AND saas_review_idempotency_key IS NOT NULL"
            " AND char_length(saas_review_idempotency_key) BETWEEN 8 AND 128"
            " AND saas_review_hash IS NOT NULL"
            " AND char_length(saas_review_hash) = 64)",
            name="saas_review_fields_consistent",
        ),
        CheckConstraint(
            "idempotency_key IS NULL OR char_length(idempotency_key) BETWEEN 8 AND 128",
            name="idempotency_key_length",
        ),
        CheckConstraint(
            "request_hash IS NULL OR char_length(request_hash) = 64",
            name="request_hash_length",
        ),
        CheckConstraint(
            "(status <> 'ANONYMIZED' OR (proof_id IS NOT NULL AND deletion_scope_json IS NOT NULL))",
            name="anonymized_proof_consistent",
        ),
        UniqueConstraint(
            "proof_id", name="uq_account_termination_requests_proof_id"
        ),
        UniqueConstraint(
            "id", "tenant_id", name="uq_account_termination_requests_id_tenant_id"
        ),
        ForeignKeyConstraint(
            ["subject_user_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_subject_user_id_users",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["requested_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_requested_by_users",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["approved_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_approved_by_users",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["saas_reviewed_by"],
            ["platform_users.id"],
            name="fk_account_termination_requests_saas_reviewed_by_platform_users",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["proof_id", "tenant_id"],
            ["deletion_proofs.id", "deletion_proofs.tenant_id"],
            name="fk_account_termination_requests_proof_id",
            ondelete="RESTRICT",
        ),
        # 同一用户同一时刻最多一份进行中的终止流程。
        Index(
            "uq_account_termination_requests_tenant_subject_active",
            "tenant_id",
            "subject_user_id",
            unique=True,
            postgresql_where=text(f"status IN ({_ACTIVE_STATUS_SQL})"),
        ),
        # 提交幂等：同租户同发起人同键唯一；同键不同载荷由请求指纹判断。
        Index(
            "uq_account_termination_requests_tenant_requester_key",
            "tenant_id",
            "requested_by",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_account_termination_requests_tenant_subject_created",
            "tenant_id",
            "subject_user_id",
            "created_at",
        ),
        Index(
            "ix_account_termination_requests_tenant_status_created",
            "tenant_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_account_termination_requests_tenant_created",
            "tenant_id",
            "created_at",
        ),
        # 平台复核幂等：同一平台复核人同键全局唯一（跨租也不得复用）；同键异载荷由请求指纹判断。
        Index(
            "uq_account_termination_requests_saas_reviewer_key",
            "saas_reviewed_by",
            "saas_review_idempotency_key",
            unique=True,
            postgresql_where=text(
                "saas_reviewed_by IS NOT NULL AND saas_review_idempotency_key IS NOT NULL"
            ),
        ),
        Index(
            "ix_account_termination_requests_due",
            "tenant_id",
            "retention_end_at",
            postgresql_where=text("status = 'RETENTION_READONLY'"),
        ),
    )

    subject_user_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    initiator_type: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_by: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=TERMINATION_PENDING_APPROVAL
    )
    approved_by: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    saas_reviewed_by: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    saas_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    saas_review_decision: Mapped[str | None] = mapped_column(String(16))
    saas_review_reason: Mapped[str | None] = mapped_column(Text)
    saas_review_idempotency_key: Mapped[str | None] = mapped_column(String(128))
    saas_review_hash: Mapped[str | None] = mapped_column(String(64))
    retention_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retention_end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    freeze_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    freeze_reason: Mapped[str | None] = mapped_column(Text)
    appeal_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_scope_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    proof_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str | None] = mapped_column(String(64))


class DeletionProof(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """账号到期匿名化/删除证明（M5-DEL-05）。"""

    __tablename__ = "deletion_proofs"
    __table_args__ = (
        CheckConstraint("scope_hash ~ '^[0-9a-f]{64}$'", name="scope_hash_length"),
        CheckConstraint(
            "char_length(evidence_object_key) BETWEEN 1 AND 300",
            name="evidence_object_key_length",
        ),
        CheckConstraint(
            "backup_expiry_at > generated_at", name="backup_expiry_after_generated"
        ),
        UniqueConstraint(
            "id", "tenant_id", name="uq_deletion_proofs_id_tenant_id"
        ),
        UniqueConstraint(
            "tenant_id", "request_id", name="uq_deletion_proofs_tenant_request"
        ),
        ForeignKeyConstraint(
            ["request_id", "tenant_id"],
            ["account_termination_requests.id", "account_termination_requests.tenant_id"],
            name="fk_deletion_proofs_request_id",
            ondelete="RESTRICT",
        ),
        Index("ix_deletion_proofs_tenant_generated", "tenant_id", "generated_at"),
    )

    request_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    backup_expiry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evidence_object_key: Mapped[str] = mapped_column(String(300), nullable=False)


class AccountTerminationEvent(
    UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base
):
    """终止申请状态历史（逐笔仅追加）。"""

    __tablename__ = "account_termination_events"
    __table_args__ = (
        CheckConstraint(f"event_type IN ({_EVENT_TYPE_SQL})", name="event_type_valid"),
        CheckConstraint(
            "((event_type IN ('anonymized', 'saas_approved', 'saas_rejected')"
            " AND actor_id IS NULL)"
            " OR (event_type NOT IN ('anonymized', 'saas_approved', 'saas_rejected')"
            " AND actor_id IS NOT NULL))",
            name="event_actor_semantics",
        ),
        CheckConstraint(
            "reason IS NULL OR char_length(reason) <= 500", name="reason_length"
        ),
        CheckConstraint(
            "idempotency_key IS NULL OR char_length(idempotency_key) BETWEEN 8 AND 128",
            name="idempotency_key_length",
        ),
        CheckConstraint(
            "request_hash IS NULL OR char_length(request_hash) = 64",
            name="request_hash_length",
        ),
        UniqueConstraint("id", "tenant_id", name="uq_account_termination_events_id_tenant_id"),
        ForeignKeyConstraint(
            ["request_id", "tenant_id"],
            ["account_termination_requests.id", "account_termination_requests.tenant_id"],
            name="fk_account_termination_events_request_id",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["actor_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_events_actor_id_users",
            ondelete="CASCADE",
        ),
        Index(
            "ix_account_termination_events_tenant_request_created",
            "tenant_id",
            "request_id",
            "created_at",
        ),
        Index(
            "uq_account_termination_events_tenant_actor_key",
            "tenant_id",
            "actor_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    request_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    reason: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str | None] = mapped_column(String(64))