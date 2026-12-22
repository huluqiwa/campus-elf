<script setup lang="ts">
/**
 * 账号删除/撤权管理页（M5-DEL-UI）：
 * - 列表筛选（状态/发起方式）+ 游标分页；
 * - 详情抽屉 + 按状态/权限的冻结、解冻复核、申诉复核；
 * - 持 school.account_termination.request 可向同校其他启用账号发起；
 * - 待审批单只提示去审批中心处理，本页不另设第二套通过/驳回入口。
 */
import type {
  AccountTerminationSubmitView,
  TerminationDetailView,
  TerminationListItemView,
} from "@campus-elf/api-client";
import { ElMessage } from "element-plus";
import { computed, onMounted, ref } from "vue";

import { terminationApi } from "../api";
import TerminationActionDialog from "../components/TerminationActionDialog.vue";
import type { TerminationActionKind } from "../components/TerminationActionDialog.vue";
import TerminationDetailDrawer from "../components/TerminationDetailDrawer.vue";
import TerminationSubmitDialog from "../components/TerminationSubmitDialog.vue";
import { useAuthStore } from "../stores/auth";
import {
  INITIATOR_TYPE_LABELS,
  TERMINATION_PAGE_SIZE,
  TERMINATION_REQUEST_CODE,
  TERMINATION_STATUS_META,
  formatTerminationDateTime,
  hasTerminationViewPermission,
  initiatorTypeLabel,
  subjectUserTypeLabel,
  terminationErrorText,
  terminationStatusMeta,
  terminationUserLabel,
} from "../termination-logic";

const auth = useAuthStore();
const permissions = computed(() => auth.user?.permissions ?? []);
const canView = computed(() => hasTerminationViewPermission(permissions.value));
const canCreate = computed(() => permissions.value.includes(TERMINATION_REQUEST_CODE));

const STATUS_FILTER_OPTIONS = Object.entries(TERMINATION_STATUS_META).map(([value, meta]) => ({
  value,
  label: meta.label,
}));
const INITIATOR_FILTER_OPTIONS = Object.entries(INITIATOR_TYPE_LABELS).map(([value, label]) => ({
  value,
  label,
}));

const statusFilter = ref("");
const initiatorFilter = ref("");
const items = ref<TerminationListItemView[]>([]);
const nextCursor = ref<string | null>(null);
const cursorStack = ref<(string | null)[]>([null]);
const currentPage = ref(0);
const loading = ref(false);
const loaded = ref(false);
const lastLoadedAt = ref<Date | null>(null);
const failedPage = ref<number | null>(null);
const failureMessage = ref<string | null>(null);
let listSeq = 0;

const submitVisible = ref(false);

const detailVisible = ref(false);
const activeId = ref<string | null>(null);
const detail = ref<TerminationDetailView | null>(null);
const detailLoading = ref(false);
const detailError = ref<string | null>(null);
let detailSeq = 0;

const actionVisible = ref(false);
const actionKind = ref<TerminationActionKind>("freeze");

function clockOf(at: Date): string {
  return [at.getHours(), at.getMinutes(), at.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

const staleHint = computed<string | null>(() => {
  if (failedPage.value === null) return null;
  const at = lastLoadedAt.value;
  return at ? `数据可能不是最新（上次成功 ${clockOf(at)}）` : "数据可能不是最新（尚未成功加载过）";
});

const emptyText = computed(() => {
  if (failedPage.value !== null && items.value.length === 0) return "加载失败，请点击重试";
  return "暂无账号删除/撤权申请";
});

async function loadPage(index: number): Promise<void> {
  if (!canView.value) return;
  const seq = ++listSeq;
  loading.value = true;
  try {
    const cursor = cursorStack.value[index] ?? null;
    const data = await terminationApi.listSchoolAccountTerminations({
      status: statusFilter.value || undefined,
      initiator_type: initiatorFilter.value || undefined,
      limit: TERMINATION_PAGE_SIZE,
      cursor: cursor ?? undefined,
    });
    if (seq !== listSeq) return;
    items.value = data.items;
    nextCursor.value = data.next_cursor;
    const nextStack = cursorStack.value.slice(0, index + 1);
    if (data.next_cursor) nextStack[index + 1] = data.next_cursor;
    cursorStack.value = nextStack;
    currentPage.value = index;
    lastLoadedAt.value = new Date();
    failedPage.value = null;
    failureMessage.value = null;
    loaded.value = true;
  } catch (error) {
    if (seq !== listSeq) return;
    failedPage.value = index;
    failureMessage.value = terminationErrorText(error, "申请列表加载失败，请稍后重试");
  } finally {
    if (seq === listSeq) loading.value = false;
  }
}

function reload(): void {
  void loadPage(currentPage.value);
}

function reloadFirstPage(): void {
  cursorStack.value = [null];
  currentPage.value = 0;
  void loadPage(0);
}

function retryFailedPage(): void {
  void loadPage(failedPage.value ?? currentPage.value);
}

function goPrev(): void {
  if (currentPage.value <= 0 || loading.value) return;
  void loadPage(currentPage.value - 1);
}

function goNext(): void {
  if (!nextCursor.value || loading.value) return;
  void loadPage(currentPage.value + 1);
}

function onFilterChange(): void {
  reloadFirstPage();
}

async function loadDetail(terminationId: string): Promise<void> {
  const seq = ++detailSeq;
  detailLoading.value = true;
  detailError.value = null;
  try {
    const data = await terminationApi.getSchoolAccountTermination(terminationId);
    if (seq !== detailSeq) return;
    detail.value = data;
  } catch (error) {
    if (seq !== detailSeq) return;
    detail.value = null;
    detailError.value = terminationErrorText(error, "申请详情加载失败，请稍后重试");
  } finally {
    if (seq === detailSeq) detailLoading.value = false;
  }
}

function openDetail(row: TerminationListItemView): void {
  activeId.value = row.id;
  detail.value = null;
  detailError.value = null;
  detailVisible.value = true;
  void loadDetail(row.id);
}

function retryDetail(): void {
  if (activeId.value) void loadDetail(activeId.value);
}

function openSubmit(): void {
  submitVisible.value = true;
}

function onSubmitted(view: AccountTerminationSubmitView): void {
  ElMessage.success(
    view.replayed
      ? "已发起账号删除/撤权申请（重复提交已合并）"
      : "已发起账号删除/撤权申请，等待审批中心处理",
  );
  reloadFirstPage();
}

function openAction(kind: TerminationActionKind): void {
  actionKind.value = kind;
  actionVisible.value = true;
}

async function refreshAfterAction(): Promise<void> {
  const id = activeId.value;
  if (id) await loadDetail(id);
  await loadPage(currentPage.value);
}

async function onActionDone(
  kind: TerminationActionKind,
  view: AccountTerminationSubmitView,
): Promise<void> {
  if (kind === "freeze") ElMessage.success("已冻结保留期，倒计时已暂停");
  else if (kind === "unfreeze") ElMessage.success("已解冻并恢复保留期");
  else if (view.status === "REJECTED") ElMessage.success("已撤销删除并恢复账号");
  else ElMessage.success("已维持删除并恢复保留期倒计时");
  await refreshAfterAction();
}

onMounted(() => {
  if (canView.value) reload();
});
</script>

<template>
  <div class="page">
    <el-card>
      <template #header>
        <div class="card-head">
          <span>账号删除/撤权</span>
          <span class="hint">
            保留期默认 5 天只读；待审批单请到审批中心处理，本页负责查询、发起与保留期/申诉处理。
          </span>
          <el-button
            v-if="canCreate"
            type="danger"
            data-testid="termination-create-btn"
            @click="openSubmit"
          >
            发起删除/撤权
          </el-button>
        </div>
      </template>

      <div v-if="!canView" class="forbidden" data-testid="admin-terminations-forbidden">
        当前账号无查看账号删除/撤权权限
      </div>

      <template v-else>
        <div class="toolbar">
          <el-select
            v-model="statusFilter"
            clearable
            placeholder="全部状态"
            class="filter-select"
            data-testid="termination-status-filter"
            @change="onFilterChange"
          >
            <el-option label="全部状态" value="" />
            <el-option
              v-for="option in STATUS_FILTER_OPTIONS"
              :key="option.value"
              :label="option.label"
              :value="option.value"
            />
          </el-select>
          <el-select
            v-model="initiatorFilter"
            clearable
            placeholder="全部发起方式"
            class="filter-select"
            data-testid="termination-initiator-filter"
            @change="onFilterChange"
          >
            <el-option label="全部发起方式" value="" />
            <el-option
              v-for="option in INITIATOR_FILTER_OPTIONS"
              :key="option.value"
              :label="option.label"
              :value="option.value"
            />
          </el-select>
          <el-button data-testid="termination-reload" @click="reload">刷新</el-button>
        </div>

        <div v-if="loading && !loaded" class="state-hint" data-testid="admin-terminations-loading">
          加载中...
        </div>
        <template v-else>
          <el-alert
            v-if="staleHint"
            class="stale-alert"
            type="warning"
            :closable="false"
            show-icon
            data-testid="admin-terminations-stale-alert"
          >
            <div class="stale-body">
              <span>{{ staleHint }}</span>
              <span
                v-if="failureMessage"
                class="stale-message"
                data-testid="admin-terminations-stale-message"
              >
                {{ failureMessage }}
              </span>
              <el-button
                size="small"
                data-testid="admin-terminations-stale-retry"
                @click="retryFailedPage"
              >
                重试
              </el-button>
            </div>
          </el-alert>

          <el-table
            v-loading="loading"
            :data="items"
            :empty-text="emptyText"
            data-testid="admin-terminations-table"
          >
            <el-table-column label="状态" width="150">
              <template #default="{ row }">
                <el-tag
                  size="small"
                  :type="terminationStatusMeta((row as TerminationListItemView).status).tone"
                  :data-testid="`termination-status-${(row as TerminationListItemView).id}`"
                >
                  {{ terminationStatusMeta((row as TerminationListItemView).status).label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="被处理人" min-width="150">
              <template #default="{ row }">
                <span :data-testid="`termination-subject-${(row as TerminationListItemView).id}`">
                  {{
                    terminationUserLabel(
                      (row as TerminationListItemView).subject_display_name,
                      (row as TerminationListItemView).subject_user_id,
                    )
                  }}
                </span>
                <span class="type-text">
                  （{{ subjectUserTypeLabel((row as TerminationListItemView).subject_user_type) }}）
                </span>
              </template>
            </el-table-column>
            <el-table-column label="发起方式" width="110">
              <template #default="{ row }">
                {{ initiatorTypeLabel((row as TerminationListItemView).initiator_type) }}
              </template>
            </el-table-column>
            <el-table-column label="发起人" min-width="140">
              <template #default="{ row }">
                {{
                  terminationUserLabel(
                    (row as TerminationListItemView).requested_by_display_name,
                    (row as TerminationListItemView).requested_by,
                  )
                }}
              </template>
            </el-table-column>
            <el-table-column label="保留期截止" min-width="170">
              <template #default="{ row }">
                {{ formatTerminationDateTime((row as TerminationListItemView).retention_end_at) }}
              </template>
            </el-table-column>
            <el-table-column label="创建时间" min-width="170">
              <template #default="{ row }">
                {{ formatTerminationDateTime((row as TerminationListItemView).created_at) }}
              </template>
            </el-table-column>
            <el-table-column label="操作" width="90">
              <template #default="{ row }">
                <el-button
                  size="small"
                  :data-testid="`termination-detail-btn-${(row as TerminationListItemView).id}`"
                  @click="openDetail(row as TerminationListItemView)"
                >
                  详情
                </el-button>
              </template>
            </el-table-column>
          </el-table>

          <div class="pager">
            <el-button
              :disabled="currentPage === 0 || loading"
              data-testid="termination-prev"
              @click="goPrev"
            >
              上一页
            </el-button>
            <span class="page-info" data-testid="termination-page-info">
              第 {{ currentPage + 1 }} 页
            </span>
            <el-button
              :disabled="!nextCursor || loading"
              data-testid="termination-next"
              @click="goNext"
            >
              下一页
            </el-button>
          </div>
        </template>
      </template>
    </el-card>

    <TerminationDetailDrawer
      v-model="detailVisible"
      :detail="detail"
      :loading="detailLoading"
      :load-error="detailError"
      :permissions="permissions"
      @retry="retryDetail"
      @freeze="openAction('freeze')"
      @unfreeze="openAction('unfreeze')"
      @review-appeal="openAction('review-appeal')"
    />

    <TerminationSubmitDialog v-model="submitVisible" @submitted="onSubmitted" />

    <TerminationActionDialog
      v-model="actionVisible"
      :kind="actionKind"
      :termination-id="activeId"
      @done="onActionDone"
    />
  </div>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.card-head {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.hint {
  flex: 1;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.toolbar {
  display: flex;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.filter-select {
  width: 190px;
}
.type-text {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.stale-alert {
  margin-bottom: 12px;
}
.stale-body {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.stale-message {
  color: var(--el-color-danger);
}
.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 12px 0 0;
}
.page-info {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.state-hint {
  text-align: center;
  color: var(--el-text-color-secondary);
  padding: 24px 0;
}
.forbidden {
  text-align: center;
  color: var(--el-color-danger);
  padding: 24px 0;
}
</style>
