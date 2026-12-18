"""请假业务模型（M5 LEAVE-01/02；design §4.5；state-machines §7）。

口径（`docs/design-briefs/M5-LEAVE-01-02.md` 已确认）：

- `leave_requests` 是学生请假主单：`DRAFT → PENDING → APPROVED/REJECTED`，
  `PENDING → WITHDRAWN`；草稿可编辑/删除，通过后只读。
- 姓名、学号、班级名在提交时从学生档案与班级关系生成**服务端快照**，
  不信任前端传入；未提交的草稿允许字段可空/不完整，提交时完整校验。
- 审批单关联以 `approval_requests.leave_request_id` 为唯一事实来源
  （不在此表冗余 `approval_request_id`）；同一请假单最多一个 PENDING 审批单
  由 `approval_requests` 的部分唯一索引兜底。
- 幂等键：`POST /campus/leaves` 与 `/submit` 在业务表上落键与请求指纹，
  同键同载荷重放原结果，同键不同载荷 409（不新建全局幂等表）。
- 全表租户级：`tenant_id NOT NULL` + FORCE RLS + 租户角色策略（迁移负责）。
"""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin

LEAVE_STATUSES = ("DRAFT", "PENDING", "APPROVED", "REJECTED", "WITHDRAWN")
_LEAVE_STATUS_SQL = ", ".join(f"'{status}'" for status in LEAVE_STATUSES)
_HISTORY_STATUS_SQL = ", ".join(f"'{status}'" for status in LEAVE_STATUSES)


class LeaveRequest(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """学生请假单（草稿/待审批/通过/驳回/撤回）。"""

    __tablename__ = "leave_requests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_LEAVE_STATUS_SQL})", name="status_valid"),
        # 草稿允许部分字段，非空值做基础范围校验；完整校验在提交时由服务层裁决。
        CheckConstraint("days IS NULL OR days >= 1", name="days_positive"),
        CheckConstraint("days IS NULL OR days <= 366", name="days_max"),
        CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date",
            name="date_range_valid",
        ),
        CheckConstraint(
            "reason IS NULL OR char_length(reason) <= 1000",
            name="reason_length",
        ),
        CheckConstraint(
            "approver_id IS NULL OR approver_id <> student_id",
            name="approver_not_student",
        ),
        # 状态与时间一致性：DRAFT 不允许有提交时间；非 DRAFT 必须有提交时间；
        # 终态（APPROVED/REJECTED/WITHDRAWN）必须有办结时间。
        CheckConstraint(
            "("
            "(status = 'DRAFT' AND submitted_at IS NULL AND decided_at IS NULL)"
            " OR (status = 'PENDING' AND submitted_at IS NOT NULL AND decided_at IS NULL)"
            " OR (status IN ('APPROVED', 'REJECTED', 'WITHDRAWN')"
            "     AND submitted_at IS NOT NULL AND decided_at IS NOT NULL)"
            ")",
            name="status_timestamps_consistent",
        ),
        UniqueConstraint("id", "tenant_id", name="uq_leave_requests_id_tenant_id"),
        ForeignKeyConstraint(
            ["student_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_requests_student_id_users",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["approver_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_requests_approver_id_users",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["class_id", "tenant_id"],
            ["classes.id", "classes.tenant_id"],
            name="fk_leave_requests_class_id_classes",
            ondelete="SET NULL",
        ),
        # 创建幂等：同租户同学生同键唯一；同键不同载荷由请求指纹判断。
        Index(
            "uq_leave_requests_tenant_student_create_key",
            "tenant_id",
            "student_id",
            "create_idempotency_key",
            unique=True,
            postgresql_where=text("create_idempotency_key IS NOT NULL"),
        ),
        # 提交幂等：同租户同学生同键唯一；重复提交同键重放原结果。
        Index(
            "uq_leave_requests_tenant_student_submit_key",
            "tenant_id",
            "student_id",
            "submit_idempotency_key",
            unique=True,
            postgresql_where=text("submit_idempotency_key IS NOT NULL"),
        ),
        Index("ix_leave_requests_tenant_student_created", "tenant_id", "student_id", "created_at"),
        Index("ix_leave_requests_tenant_approver_status", "tenant_id", "approver_id", "status"),
        Index("ix_leave_requests_tenant_status_created", "tenant_id", "status", "created_at"),
    )

    student_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    approver_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    student_name: Mapped[str | None] = mapped_column(String(64))
    student_no: Mapped[str | None] = mapped_column(String(32))
    class_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    class_name: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    days: Mapped[int | None] = mapped_column(Integer)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="DRAFT")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    create_idempotency_key: Mapped[str | None] = mapped_column(String(128))
    create_request_hash: Mapped[str | None] = mapped_column(String(64))
    submit_idempotency_key: Mapped[str | None] = mapped_column(String(128))


class LeaveStatusHistory(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """请假状态流转历史（每次状态变更一行，随草稿删除级联清理）。"""

    __tablename__ = "leave_status_history"
    __table_args__ = (
        CheckConstraint(
            f"from_status IS NULL OR from_status IN ({_HISTORY_STATUS_SQL})",
            name="from_status_valid",
        ),
        CheckConstraint(
            f"to_status IN ({_HISTORY_STATUS_SQL})",
            name="to_status_valid",
        ),
        CheckConstraint(
            "from_status IS NULL OR from_status <> to_status",
            name="status_changed",
        ),
        ForeignKeyConstraint(
            ["leave_id", "tenant_id"],
            ["leave_requests.id", "leave_requests.tenant_id"],
            name="fk_leave_status_history_leave_id_leave_requests",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["actor_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_status_history_actor_id_users",
            ondelete="CASCADE",
        ),
        Index("ix_leave_status_history_tenant_leave_created", "tenant_id", "leave_id", "created_at"),
    )

    leave_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)