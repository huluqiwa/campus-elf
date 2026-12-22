<script setup lang="ts">
/**
 * 审批单详情抽屉（M3 KB-02B 简报 D1/D3）。
 *
 * - 打开即取详情（`GET /school/approvals/{id}`），generation 守卫防切换串数据（KB 抽屉同款）；
 * - 通过/驳回/撤销的门禁见 `decideGate`/`cancelGate`——后端是唯一门禁，这里只把
 *   必然失败的按钮从界面上拿掉（自批不做前端预判：上传者归属前端没有数据，403 交给后端）；
 * - 驳回理由前端先拦（strip 非空 + ≤500 码点），通过是一次确认（动作终态不可撤）；
 * - 409 `APPROVAL_ALREADY_DECIDED` 说明别人已处理：提示后重读详情，不让用户对着旧状态操作。
 */
import type { ApprovalCcCandidateView, ApprovalDetailView } from "@campus-elf/api-client";
import { ApiError, toUserMessage } from "@campus-elf/api-client";
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, ref, watch } from "vue";

import { approvalsApi } from "../api";
import { reportError } from "../error-toast";
import {
  actionLabel,
  approvalReasonError,
  approvalStatusMeta,
  approvalTypeLabel,
  approveConfirmText,
  approveSuccessText,
  cancelGate,
  decideGate,
  leaveSnapshot,
  rejectSuccessText,
  terminationSnapshot,
  userDisplayName,
} from "../approval-logic";
import { initiatorTypeLabel, terminationUserLabel } from "../termination-logic";

const props = defineProps<{
  modelValue: boolean;
  requestId: string | null;
  selfUserId: string | null;
  permissions: string[];
}>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  /** 任一写动作成功或单据不可见：父页面重读当前 tab 当前页。 */
  changed: [];
}>();

const detail = ref<ApprovalDetailView | null>(null);
const loading = ref(false);
/** 每次打开自增；迟到的响应一律作废（KbDocumentDrawer 同款）。 */
let loadGeneration = 0;

const rejectReason = ref("");
const deciding = ref(false);
const cancelling = ref(false);

const ccDialogVisible = ref(false);
const ccSelectedIds = ref<string[]>([]);
const ccOptions = ref<ApprovalCcCandidateView[]>([]);
const ccCandidatesLoading = ref(false);
const ccCandidatesHasMore = ref(false);
const ccSaving = ref(false);
const ccNameCache = new Map<string, string | null>();
let ccSearchSeq = 0;
let ccSearchTimer: ReturnType<typeof setTimeout> | null = null;

const request = computed(() => detail.value?.request ?? null);
const ccRecipients = computed(() => detail.value?.cc_recipients ?? []);
const gates = computed(() => {
  const current = request.value;
  return {
    approve: current ? decideGate(current, props.permissions) : { allowed: false, hint: null },
    cancel: current
      ? cancelGate(current, props.selfUserId, props.permissions)
      : { allowed: false, hint: null },
  };
});
const statusMeta = computed(() =>
  request.value ? approvalStatusMeta(request.value.status) : null,
);

/** 提交时快照里的已知字段（`_version_snapshot`）；快照是提交时的定格，缺失字段显示 —。 */
const snapshot = computed(() => {
  const payload = request.value?.payload;
  if (!payload) return null;
  const text = (key: string): string | null => {
    const value = payload[key];
    return typeof value === "string" && value ? value : null;
  };
  const versionNo = payload["version_no"];
  const tags = payload["tags"];
  return {
    documentTitle: text("document_title"),
    versionNo: typeof versionNo === "number" ? versionNo : null,
    filename: text("source_filename"),
    sourceHash: text("source_hash"),
    mime: text("mime"),
    scanEngine: text("scan_engine"),
    description: text("description"),
    tags: Array.isArray(tags) ? tags.filter((tag): tag is string => typeof tag === "string") : [],
  };
});

const leaveInfo = computed(() =>
  request.value?.type_code === "LEAVE" ? leaveSnapshot(request.value.payload) : null,
);

const terminationInfo = computed(() =>
  request.value?.type_code === "ACCOUNT_TERMINATION"
    ? terminationSnapshot(request.value.payload)
    : null,
);

const terminationSubjectLabel = computed(() => {
  const info = terminationInfo.value;
  if (!info) return "—";
  if (info.subjectName?.trim()) return info.subjectName.trim();
  if (info.subjectUserId) return terminationUserLabel(null, info.subjectUserId);
  return "—";
});

const terminationInitiatorLabel = computed(() => {
  const info = terminationInfo.value;
  return info ? initiatorTypeLabel(info.initiatorType) : "—";
});

const leavePeriod = computed(() => {
  const info = leaveInfo.value;
  if (!info?.startDate && !info?.endDate) return "—";
  return `${info.startDate ?? "—"} 至 ${info.endDate ?? "—"}`;
});

async function loadDetail(requestId: string, generation: number): Promise<void> {
  loading.value = true;
  try {
    const fresh = await approvalsApi.getDetail(requestId);
    if (generation !== loadGeneration) return;
    detail.value = fresh;
    rejectReason.value = "";
    for (const recipient of fresh.cc_recipients) {
      ccNameCache.set(recipient.user_id, recipient.display_name);
    }
  } catch (error) {
    if (generation !== loadGeneration) return;
    detail.value = null;
    if (error instanceof ApiError && error.status === 404) {
      ElMessage.warning("审批单不存在或已不可见，列表已刷新");
      emit("changed");
      emit("update:modelValue", false);
      return;
    }
    reportError(error, "审批单详情加载失败");
  } finally {
    if (generation === loadGeneration) loading.value = false;
  }
}

watch(
  [() => props.modelValue, () => props.requestId],
  ([open, id]) => {
    loadGeneration += 1;
    const generation = loadGeneration;
    detail.value = null;
    rejectReason.value = "";
    loading.value = false;
    ccDialogVisible.value = false;
    ccSelectedIds.value = [];
    ccOptions.value = [];
    ccCandidatesHasMore.value = false;
    ccSearchSeq += 1;
    if (ccSearchTimer) {
      clearTimeout(ccSearchTimer);
      ccSearchTimer = null;
    }
    if (!open || id === null) return;
    void loadDetail(id, generation);
  },
  { immediate: true },
);

function optionFor(id: string): ApprovalCcCandidateView {
  return { id, display_name: ccNameCache.get(id) ?? null };
}

function mergeSelectedOptions(results: ApprovalCcCandidateView[]): void {
  const resultIds = new Set(results.map((item) => item.id));
  for (const item of results) ccNameCache.set(item.id, item.display_name);
  const selectedOnly = ccSelectedIds.value
    .filter((id) => !resultIds.has(id))
    .map((id) => optionFor(id));
  ccOptions.value = [...selectedOnly, ...results];
}

function openCcDialog(): void {
  if (!detail.value?.can_edit_cc || !request.value) return;
  for (const recipient of detail.value.cc_recipients) {
    ccNameCache.set(recipient.user_id, recipient.display_name);
  }
  ccSelectedIds.value = detail.value.cc_recipients.map((item) => item.user_id);
  ccOptions.value = ccSelectedIds.value.map((id) => optionFor(id));
  ccCandidatesHasMore.value = false;
  ccDialogVisible.value = true;
  void searchCcCandidates("");
}

async function searchCcCandidates(query: string): Promise<void> {
  const id = props.requestId;
  if (!id) return;
  const seq = ++ccSearchSeq;
  ccCandidatesLoading.value = true;
  try {
    const q = query.trim();
    const data = await approvalsApi.listCcCandidates(id, {
      q: q || undefined,
      limit: 20,
    });
    if (seq !== ccSearchSeq) return;
    ccCandidatesHasMore.value = data.has_more;
    mergeSelectedOptions(data.items);
  } catch (error) {
    if (seq !== ccSearchSeq) return;
    reportError(error, "抄送候选人搜索失败");
  } finally {
    if (seq === ccSearchSeq) ccCandidatesLoading.value = false;
  }
}

function onCcSearch(query: string): void {
  if (ccSearchTimer) clearTimeout(ccSearchTimer);
  ccSearchTimer = setTimeout(() => {
    ccSearchTimer = null;
    void searchCcCandidates(query);
  }, 250);
}

async function onSaveCc(): Promise<void> {
  const current = request.value;
  if (!current) return;
  if (ccSelectedIds.value.length > 20) {
    ElMessage.warning("最多设置 20 位抄送人");
    return;
  }
  ccSaving.value = true;
  try {
    const result = await approvalsApi.replaceCc(current.id, ccSelectedIds.value);
    if (detail.value) {
      detail.value = {
        ...detail.value,
        cc_recipients: result.recipients,
      };
    }
    for (const recipient of result.recipients) {
      ccNameCache.set(recipient.user_id, recipient.display_name);
    }
    ccDialogVisible.value = false;
    ElMessage.success("已更新抄送人");
    emit("changed");
    await reload();
  } catch (error) {
    await handleCcError(error);
  } finally {
    ccSaving.value = false;
  }
}

async function handleCcError(error: unknown): Promise<void> {
  if (error instanceof ApiError && error.status === 409) {
    ElMessage.warning(toUserMessage(error, "审批单状态已变化，已刷新为最新状态"));
    ccDialogVisible.value = false;
    emit("changed");
    await reload();
    return;
  }
  if (error instanceof ApiError && error.status === 422) {
    ElMessage.error(toUserMessage(error, "抄送人设置不合法"));
    await reload();
    return;
  }
  if (error instanceof ApiError && error.status === 403) {
    await reload();
    if (!detail.value?.can_edit_cc) ccDialogVisible.value = false;
    return;
  }
  reportError(error, "保存抄送失败");
}

/** 终态后重读详情：状态、步骤与动作留痕都以服务端为准。 */
async function reload(): Promise<void> {
  const id = props.requestId;
  if (id === null) return;
  await loadDetail(id, loadGeneration);
}

async function onApprove(): Promise<void> {
  const current = request.value;
  if (!current) return;
  const confirmed = await ElMessageBox.confirm(approveConfirmText(current), "通过确认", {
    type: "warning",
  }).catch(() => false);
  if (!confirmed) return;
  deciding.value = true;
  try {
    await approvalsApi.approve(current.id, {});
    ElMessage.success(approveSuccessText(current));
    emit("changed");
    await reload();
  } catch (error) {
    await handleActionError(error, "通过失败");
  } finally {
    deciding.value = false;
  }
}

async function onReject(): Promise<void> {
  const current = request.value;
  if (!current) return;
  const reasonError = approvalReasonError(rejectReason.value);
  if (reasonError) {
    ElMessage.warning(reasonError);
    return;
  }
  deciding.value = true;
  try {
    await approvalsApi.reject(current.id, { reason: rejectReason.value.trim() });
    ElMessage.success(rejectSuccessText(current));
    emit("changed");
    await reload();
  } catch (error) {
    await handleActionError(error, "驳回失败");
  } finally {
    deciding.value = false;
  }
}

async function onCancel(): Promise<void> {
  const current = request.value;
  if (!current) return;
  const confirmed = await ElMessageBox.confirm(
    `确认撤销「${current.title}」？撤销后可重新提交审批。`,
    "撤销确认",
    { type: "warning" },
  ).catch(() => false);
  if (!confirmed) return;
  cancelling.value = true;
  try {
    await approvalsApi.cancel(current.id);
    ElMessage.success("已撤销该审批单，版本回到待审批");
    emit("changed");
    await reload();
  } catch (error) {
    await handleActionError(error, "撤销失败");
  } finally {
    cancelling.value = false;
  }
}

/** 409 = 别人已处理（状态已变）：提示服务端文案并重读详情；403 全局已提示（TD-258），这里不再叠。 */
async function handleActionError(error: unknown, fallback: string): Promise<void> {
  if (error instanceof ApiError && error.status === 409) {
    ElMessage.warning(toUserMessage(error, "该审批单已被他人处理，已刷新为最新状态"));
    // 列表也要重同步：单据已终态化，留在待办/已办的旧行会误导（与成功路径同一 emit）
    emit("changed");
    await reload();
    return;
  }
  reportError(error, fallback);
}

function actorLabel(actorId: string | null): string {
  if (!actorId) return "—";
  return `ID 尾号 ${actorId.slice(-6)}`;
}

function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function scanEngineLabel(engine: string | null): string {
  if (!engine) return "—";
  if (engine === "clamav") return "ClamAV";
  if (engine === "dev-skip") return "开发环境跳过扫描";
  if (engine === "dev-degraded") return "扫描不可用，开发环境降级";
  return engine;
}

function stepStatusMeta(status: string) {
  return approvalStatusMeta(status);
}
</script>

<template>
  <el-drawer
    :model-value="modelValue"
    size="560px"
    data-testid="approval-drawer"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <template #header>
      <div class="drawer-head">
        <span class="title">{{ request?.title ?? "审批单详情" }}</span>
        <el-tag
          v-if="statusMeta"
          :type="statusMeta.tone"
          size="small"
          data-testid="approval-status"
        >
          {{ statusMeta.label }}
        </el-tag>
      </div>
    </template>

    <div v-loading="loading" class="drawer-body">
      <template v-if="request">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="类型">
            {{ approvalTypeLabel(request.type_code) }}
          </el-descriptions-item>
          <el-descriptions-item label="提交人">
            {{ actorLabel(request.submitter_id) }}
          </el-descriptions-item>
          <el-descriptions-item label="提交时间">
            {{ formatDateTime(request.created_at) }}
          </el-descriptions-item>
          <el-descriptions-item label="完成时间">
            {{ formatDateTime(request.completed_at) }}
          </el-descriptions-item>
          <el-descriptions-item v-if="request.reject_reason" label="驳回理由">
            <span class="reject-reason" data-testid="approval-reject-reason">{{
              request.reject_reason
            }}</span>
          </el-descriptions-item>
        </el-descriptions>

        <section
          v-if="request.type_code === 'KB_DOCUMENT'"
          class="section"
          data-testid="approval-snapshot"
        >
          <h3>提交时版本快照</h3>
          <template v-if="snapshot">
            <el-descriptions :column="1" border size="small">
              <el-descriptions-item label="文档标题">
                {{ snapshot.documentTitle ?? "—" }}
              </el-descriptions-item>
              <el-descriptions-item label="版本">
                {{ snapshot.versionNo !== null ? `v${snapshot.versionNo}` : "—" }}
              </el-descriptions-item>
              <el-descriptions-item label="文件名">
                {{ snapshot.filename ?? "—" }}
              </el-descriptions-item>
              <el-descriptions-item label="标签">
                <template v-if="snapshot.tags.length > 0">
                  <el-tag v-for="tag in snapshot.tags" :key="tag" size="small" class="tag">
                    {{ tag }}
                  </el-tag>
                </template>
                <span v-else>—</span>
              </el-descriptions-item>
              <el-descriptions-item label="描述">{{
                snapshot.description ?? "—"
              }}</el-descriptions-item>
              <el-descriptions-item label="扫描引擎">
                {{ scanEngineLabel(snapshot.scanEngine) }}
              </el-descriptions-item>
              <el-descriptions-item label="文件哈希">
                <span class="mono">{{ snapshot.sourceHash ?? "—" }}</span>
              </el-descriptions-item>
            </el-descriptions>
          </template>
          <p v-else class="muted">该审批单没有版本快照。</p>
        </section>

        <section
          v-else-if="request.type_code === 'LEAVE'"
          class="section"
          data-testid="approval-leave-snapshot"
        >
          <h3>请假信息</h3>
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item label="学生姓名">
              {{ leaveInfo?.studentName ?? "—" }}
            </el-descriptions-item>
            <el-descriptions-item label="学号">
              {{ leaveInfo?.studentNo ?? "—" }}
            </el-descriptions-item>
            <el-descriptions-item label="班级">
              {{ leaveInfo?.className ?? "—" }}
            </el-descriptions-item>
            <el-descriptions-item label="请假时间">{{ leavePeriod }}</el-descriptions-item>
            <el-descriptions-item label="天数">
              {{
                leaveInfo?.days !== null && leaveInfo?.days !== undefined
                  ? `${leaveInfo.days} 天`
                  : "—"
              }}
            </el-descriptions-item>
            <el-descriptions-item label="审批人">
              {{ actorLabel(leaveInfo?.approverId ?? null) }}
            </el-descriptions-item>
            <el-descriptions-item label="请假缘由">
              <span class="leave-reason" data-testid="approval-leave-reason">{{
                leaveInfo?.reason ?? "—"
              }}</span>
            </el-descriptions-item>
          </el-descriptions>
        </section>

        <section
          v-else-if="request.type_code === 'ACCOUNT_TERMINATION'"
          class="section"
          data-testid="approval-termination-snapshot"
        >
          <h3>账号删除/撤权信息</h3>
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item label="目标账号">
              <span data-testid="approval-termination-subject">
                {{ terminationSubjectLabel }}
              </span>
            </el-descriptions-item>
            <el-descriptions-item label="发起方式">
              <span data-testid="approval-termination-initiator">
                {{ terminationInitiatorLabel }}
              </span>
            </el-descriptions-item>
            <el-descriptions-item label="申请理由">
              <span class="leave-reason" data-testid="approval-termination-reason">
                {{ terminationInfo?.reason ?? "—" }}
              </span>
            </el-descriptions-item>
          </el-descriptions>
          <el-alert
            v-if="request.status === 'PENDING'"
            class="termination-warning"
            type="warning"
            :closable="false"
            show-icon
            data-testid="approval-termination-warning"
          >
            通过后目标账号将被强制退出并进入 5
            天只读保留期，到期后删除/匿名化，且不能再撤销，请谨慎处理。
          </el-alert>
        </section>

        <section class="section" data-testid="approval-steps">
          <h3>审批步骤</h3>
          <p class="gate-hint" data-testid="approval-timeout-hint">超时仅提醒/升级，不会自动过期</p>
          <div v-for="step in detail?.steps ?? []" :key="step.id" class="step-block">
            <p class="step-row">
              第 {{ step.step_no }} 步 · {{ stepStatusMeta(step.status).label }}
              <template v-if="step.acted_by"> · {{ actorLabel(step.acted_by) }}</template>
              <template v-if="step.acted_at"> · {{ formatDateTime(step.acted_at) }}</template>
              <template v-if="step.comment"> · 理由：{{ step.comment }}</template>
            </p>
            <div v-if="step.reminded_at || step.escalated_at" class="timeout-tags">
              <el-tag
                v-if="step.reminded_at"
                size="small"
                type="warning"
                data-testid="approval-step-reminded"
              >
                已催办 {{ formatDateTime(step.reminded_at) }}
              </el-tag>
              <el-tag
                v-if="step.escalated_at"
                size="small"
                type="danger"
                data-testid="approval-step-escalated"
              >
                已升级 {{ formatDateTime(step.escalated_at) }}
              </el-tag>
            </div>
          </div>
        </section>

        <section class="section" data-testid="approval-actions">
          <h3>动作留痕</h3>
          <p v-for="action in detail?.actions ?? []" :key="action.id" class="step-row">
            {{ actionLabel(action.action) }} · {{ actorLabel(action.actor_id) }} ·
            {{ formatDateTime(action.created_at) }}
            <template v-if="action.reason"> · 理由：{{ action.reason }}</template>
          </p>
        </section>

        <section class="section" data-testid="approval-cc">
          <div class="section-head">
            <h3>抄送人</h3>
            <el-button
              v-if="detail?.can_edit_cc"
              size="small"
              data-testid="approval-cc-edit"
              @click="openCcDialog"
            >
              编辑抄送
            </el-button>
          </div>
          <template v-if="ccRecipients.length > 0">
            <p
              v-for="recipient in ccRecipients"
              :key="recipient.id"
              class="step-row"
              data-testid="approval-cc-item"
            >
              {{ userDisplayName(recipient.display_name, recipient.user_id) }}
            </p>
          </template>
          <p v-else class="muted" data-testid="approval-cc-empty">暂无抄送人</p>
        </section>

        <section
          v-if="
            gates.approve.allowed || gates.cancel.allowed || gates.approve.hint || gates.cancel.hint
          "
          class="section"
          data-testid="approval-act"
        >
          <h3>处理</h3>
          <template v-if="gates.approve.allowed">
            <el-input
              v-model="rejectReason"
              type="textarea"
              :rows="2"
              placeholder="驳回理由（必填，最长 500 个字；写入审批单与审计）"
              data-testid="approval-reject-reason-input"
            />
            <div class="act-row">
              <el-button
                type="primary"
                :loading="deciding"
                data-testid="approval-approve"
                @click="onApprove"
              >
                通过
              </el-button>
              <el-button
                type="danger"
                plain
                :loading="deciding"
                data-testid="approval-reject"
                @click="onReject"
              >
                驳回
              </el-button>
            </div>
          </template>
          <p v-else-if="gates.approve.hint" class="gate-hint" data-testid="approval-decide-hint">
            {{ gates.approve.hint }}
          </p>
          <p
            v-if="request.type_code === 'LEAVE'"
            class="gate-hint"
            data-testid="approval-leave-cancel-hint"
          >
            请假申请由学生在 C 端撤回，审批中心不支持撤销
          </p>
          <template v-if="gates.cancel.allowed">
            <el-button plain :loading="cancelling" data-testid="approval-cancel" @click="onCancel">
              撤销我的提交
            </el-button>
          </template>
          <p
            v-else-if="
              gates.cancel.hint && !gates.approve.allowed && request.type_code === 'KB_DOCUMENT'
            "
            class="gate-hint"
          >
            {{ gates.cancel.hint }}
          </p>
        </section>

        <div class="footer">
          <el-button data-testid="approval-drawer-close" @click="emit('update:modelValue', false)">
            关闭
          </el-button>
        </div>
      </template>
    </div>
  </el-drawer>

  <el-dialog
    v-model="ccDialogVisible"
    title="编辑抄送"
    width="520px"
    data-testid="approval-cc-dialog"
  >
    <div class="cc-dialog-body">
      <p class="gate-hint">按姓名搜索并选择抄送人，最多 20 人；不选人保存可清空抄送。</p>
      <el-select
        v-model="ccSelectedIds"
        multiple
        filterable
        remote
        :remote-method="onCcSearch"
        :loading="ccCandidatesLoading"
        :multiple-limit="20"
        collapse-tags
        collapse-tags-tooltip
        placeholder="输入姓名搜索"
        class="cc-select"
        data-testid="approval-cc-select"
      >
        <el-option
          v-for="option in ccOptions"
          :key="option.id"
          :label="userDisplayName(option.display_name, option.id)"
          :value="option.id"
        />
      </el-select>
      <p v-if="ccCandidatesHasMore" class="gate-hint" data-testid="approval-cc-has-more">
        候选结果较多，请输入姓名缩小范围
      </p>
    </div>
    <template #footer>
      <el-button data-testid="approval-cc-cancel" @click="ccDialogVisible = false">取消</el-button>
      <el-button
        type="primary"
        :loading="ccSaving"
        data-testid="approval-cc-save"
        @click="onSaveCc"
      >
        保存
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.drawer-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.title {
  font-weight: 600;
}
.drawer-body {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
}
.section h3 {
  margin: 0;
  font-size: 14px;
}
.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.step-block {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.timeout-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.cc-dialog-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.cc-select {
  width: 100%;
}
.step-row {
  margin: 0;
  font-size: 12px;
  line-height: 1.8;
}
.act-row {
  display: flex;
  gap: 8px;
}
.gate-hint,
.muted {
  margin: 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.reject-reason {
  color: var(--el-color-danger);
}
.leave-reason {
  white-space: pre-wrap;
  word-break: break-word;
}
.tag {
  margin-right: 6px;
}
.mono {
  font-family: monospace;
  font-size: 12px;
  word-break: break-all;
}
.footer {
  display: flex;
  justify-content: flex-end;
}
</style>
