/** 校园陪伴精灵 API 客户端骨架。 */

export interface HealthResponse {
  status: string;
  service: string;
  version: string;
  env: string;
}

export interface ApiClientOptions {
  /** API 根地址；留空表示同源相对路径（由 Vite/Nginx 代理）。 */
  baseUrl: string;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

export interface ApiClient {
  getHealth(): Promise<HealthResponse>;
}

const DEFAULT_TIMEOUT_MS = 5000;

/** 创建 API 客户端；后续按 OpenAPI 生成类型替换。 */
export function createApiClient(options: ApiClientOptions): ApiClient {
  const fetchImpl = options.fetchImpl ?? fetch;
  const baseUrl = options.baseUrl.replace(/\/+$/, "");
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  return {
    async getHealth(): Promise<HealthResponse> {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const response = await fetchImpl(`${baseUrl}/health/live`, {
          signal: controller.signal,
        });
        if (!response.ok) {
          throw new Error(`health request failed: ${response.status}`);
        }
        return (await response.json()) as HealthResponse;
      } finally {
        clearTimeout(timer);
      }
    },
  };
}

export {
  ApiError,
  createAuthSession,
  passwordPolicyError,
  toUserMessage,
  type AuthSession,
  type AuthSessionOptions,
  type AuthTokens,
  type AuthUser,
  type LoginOutcome,
  type MfaActivation,
  type MfaChallengeOutcome,
  type MfaEnrollment,
  type MfaEnrollmentOutcome,
  type PasswordResetRequestInput,
  type PlatformLoginInput,
  type Realm,
  type TenantLoginInput,
} from "./auth";

export {
  buildQuery,
  createOrgApi,
  type AssignmentView,
  type ClassCreateInput,
  type ClassUpdateInput,
  type ClassView,
  type CourseView,
  type DepartmentCreateInput,
  type DepartmentUpdateInput,
  type DepartmentView,
  type GradeChange,
  type IdCardFull,
  type OrgApi,
  type Page,
  type PersonnelView,
  type RolloverAdvance,
  type RolloverInput,
  type RolloverResult,
  type StudentCreateInput,
  type StudentView,
  type TeacherCreateInput,
  type TeacherView,
} from "./org";

export {
  createImportsApi,
  type ImportErrorsPage,
  type ImportJobView,
  type ImportRowErrorView,
  type ImportUploadInput,
} from "./imports";

export {
  createKbApi,
  type KbApi,
  type KbChunkDetailView,
  type KbChunkListQuery,
  type KbAudienceInput,
  type KbAudienceItem,
  type KbAudienceView,
  type KbChunkEditRequest,
  type KbChunkEditResponse,
  type KbChunkRef,
  type KbDeriveResponse,
  type KbChunkSectionStat,
  type KbChunkStatsView,
  type KbChunkView,
  type KbDocumentDetailView,
  type KbDocumentView,
  type KbFileMetadataInput,
  type KbRetrievalTestInput,
  type KbRetrievalTestResult,
  type KbRetrievalTestResultRow,
  type KbRetrievalTestRouteHit,
  type KbRerankStatus,
  type KbScanStateView,
  type KbUploadInput,
  type KbUploadResult,
  type KbVersionView,
} from "./kb";

export {
  createRbacApi,
  type BindableRoleView,
  type BindingUpdateInput,
  type BindingUpdateResult,
  type BoundRoleView,
  type DeactivateInput,
  type MfaResetInput,
  type PermissionAccountView,
  type PermissionView,
  type RbacApi,
  type ResetPreview,
  type RoleCreateInput,
  type RoleDeleteInput,
  type RoleDeletionPreview,
  type RolePermissionsInput,
  type RoleResetInput,
  type RoleScopeInput,
  type RoleScopeRow,
  type RoleView,
  type ScopeChangePreview,
  type UserBindingsView,
  type UserLookupView,
} from "./rbac";

export {
  createApprovalsApi,
  type ApprovalActionView,
  type ApprovalCcCandidateList,
  type ApprovalCcCandidatesQuery,
  type ApprovalCcCandidateView,
  type ApprovalCcRecipientView,
  type ApprovalCcReplaceResult,
  type ApprovalDecideInput,
  type ApprovalDetailView,
  type ApprovalListQuery,
  type ApprovalRequestView,
  type ApprovalStepView,
  type ApprovalTypeConfigUpdateInput,
  type ApprovalTypeConfigView,
  type ApprovalsApi,
  type KbApprovalSubmitResult,
  type KbBuildJobResult,
} from "./approvals";

export {
  createTestApi,
  type KbTestApi,
  type KbTestRunDetail,
  type KbTestRunStartResult,
  type KbTestSetCreateResult,
  type KbVersionApprovalView,
} from "./testSet";

export {
  ChatAbortError,
  ChatApiError,
  createCampusChatApi,
  type CampusChatApi,
  type CampusChatApiOptions,
  type CampusConversationPage,
  type CampusConversationView,
  type CampusMessageView,
  type ChatCitationEvent,
  type ChatDeltaEvent,
  type ChatDoneEvent,
  type ChatErrorEvent,
  type ChatMetaEvent,
  type ChatReasoningEvent,
  type ChatStreamEvent,
  type ChatStepEvent,
  type ChatToolCallEvent,
  type ChatToolResultEvent,
  type StreamTurnInput,
} from "./campus-chat";

export {
  createFeedbackApi,
  FEEDBACK_RATINGS,
  FEEDBACK_TAGS,
  type FeedbackApi,
  type FeedbackRating,
  type FeedbackSubmitInput,
  type FeedbackSubmitResult,
  type FeedbackTag,
} from "./campus-feedback";

export {
  createLeaveApi,
  type LeaveApi,
  type LeaveApproverOption,
  type LeaveApproverRole,
  type LeaveDraftInput,
  type LeaveFormContext,
  type LeaveStatus,
  type LeaveView,
} from "./leave";

export {
  createMessagesApi,
  type MessageDeliveryView,
  type MessageListQuery,
  type MessageListResponse,
  type MessageRecipientCandidateList,
  type MessageRecipientCandidateView,
  type MessageRecipientCandidatesQuery,
  type MessagesApi,
  type MessageView,
  type SchoolMessageListQuery,
  type SendSchoolMessageInput,
} from "./messages";

export {
  createAccountTerminationApi,
  type AccountTerminationApi,
  type AccountTerminationSubmitView,
  type AppealReviewDecision,
  type FreezeTerminationInput,
  type MyTerminationEventView,
  type MyTerminationListResponse,
  type MyTerminationView,
  type ReviewAppealInput,
  type SchoolTerminationListQuery,
  type SubmitAdminTerminationInput,
  type SubmitSelfAppealInput,
  type SubmitSelfTerminationInput,
  type TerminationDetailView,
  type TerminationEventView,
  type TerminationListItemView,
  type TerminationListQuery,
  type TerminationListResponse,
  type TerminationStatus,
  type TerminationSubjectCandidateList,
  type TerminationSubjectCandidatesQuery,
  type TerminationSubjectCandidateView,
  type UnfreezeTerminationInput,
} from "./account-termination";
