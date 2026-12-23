"""数据模型包：导入所有模型，保证 Alembic autogenerate 能发现全部表。"""

from app.db.models.ai import (
    ChatTrace,
    ChatTraceSpan,
    Conversation,
    ConversationMessage,
    GuardEvent,
    LlmUsage,
)
from app.db.models.approval import (
    ApprovalAction,
    ApprovalCcRecipient,
    ApprovalRequest,
    ApprovalStep,
    ApprovalType,
)
from app.db.models.audit import AuditLog
from app.db.models.config_center import ModelConfig
from app.db.models.identity import (
    MfaRecoveryCode,
    PlatformMfaRecoveryCode,
    PlatformRefreshToken,
    RefreshToken,
    User,
)
from app.db.models.imports import ImportJob, ImportRowError
from app.db.models.kb import (
    KbBuildJob,
    KbChunk,
    KbDocument,
    KbDocumentVersion,
    KbIndexVersion,
    KbTestCase,
    KbTestRun,
    KbTestSet,
    KbUploadBatch,
)
from app.db.models.kb_events import KbBuildEvent
from app.db.models.leave import LeaveRequest, LeaveStatusHistory
from app.db.models.message import Message, MessageDelivery, MessageThread, OutboxEvent
from app.db.models.onboarding import SchoolReviewRecord, TenantRegistrationRequest
from app.db.models.org import (
    Course,
    Department,
    OrgClass,
    Student,
    Teacher,
    TeacherClassCourse,
)
from app.db.models.rbac import (
    PERMISSION_CATALOG,
    DataScope,
    Permission,
    PlatformRole,
    PlatformRolePermission,
    PlatformUserRole,
    RbacBuiltinRole,
    RbacBuiltinRoleDefault,
    RbacBuiltinRoleScopeDefault,
    Role,
    RolePermission,
    UserRole,
)
from app.db.models.settings import SystemSetting
from app.db.models.tenant import PlatformUser, Tenant
from app.db.models.termination import (
    AccountTerminationEvent,
    AccountTerminationRequest,
    DeletionProof,
)

__all__ = [
    "PERMISSION_CATALOG",
    "AccountTerminationEvent",
    "AccountTerminationRequest",
    "ApprovalAction",
    "ApprovalCcRecipient",
    "ApprovalRequest",
    "ApprovalStep",
    "ApprovalType",
    "AuditLog",
    "ChatTrace",
    "ChatTraceSpan",
    "Conversation",
    "ConversationMessage",
    "Course",
    "DataScope",
    "DeletionProof",
    "Department",
    "GuardEvent",
    "ImportJob",
    "ImportRowError",
    "KbBuildEvent",
    "KbBuildJob",
    "KbChunk",
    "KbDocument",
    "KbDocumentVersion",
    "KbIndexVersion",
    "KbTestCase",
    "KbTestRun",
    "KbTestSet",
    "KbUploadBatch",
    "LeaveRequest",
    "LeaveStatusHistory",
    "LlmUsage",
    "Message",
    "MessageDelivery",
    "MessageThread",
    "MfaRecoveryCode",
    "ModelConfig",
    "OrgClass",
    "OutboxEvent",
    "Permission",
    "PlatformMfaRecoveryCode",
    "PlatformRefreshToken",
    "PlatformRole",
    "PlatformRolePermission",
    "PlatformUser",
    "PlatformUserRole",
    "RbacBuiltinRole",
    "RbacBuiltinRoleDefault",
    "RbacBuiltinRoleScopeDefault",
    "RefreshToken",
    "Role",
    "RolePermission",
    "SchoolReviewRecord",
    "Student",
    "SystemSetting",
    "Teacher",
    "TeacherClassCourse",
    "Tenant",
    "TenantRegistrationRequest",
    "User",
    "UserRole",
]
