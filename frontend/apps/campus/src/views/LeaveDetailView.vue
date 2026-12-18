<!-- C 端请假详情（M5-LEAVE-04）：状态/快照/驳回理由 + 草稿编辑/提交/删除、待审批撤回。 -->

<script setup lang="ts">
import type { LeaveApproverOption, LeaveView } from "@campus-elf/api-client";
import { showDialog, showToast } from "vant";
import { computed, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import { leaveApi } from "../leave-api";
import {
  approverDisplayLabel,
  formatLeaveDateTime,
  leaveDateRangeText,
  leaveErrorText,
  leaveStatusLabel,
  newLeaveIdempotencyKey,
} from "../leave-logic";
import { useAuthStore } from "../stores/auth";

const route = useRoute();
const router = useRouter();
const auth = useAuthStore();

const leaveId = computed(() => String(route.params.id ?? ""));
const leave = ref<LeaveView | null>(null);
const approvers = ref<LeaveApproverOption[]>([]);
const loading = ref(true);
const loadError = ref<string | null>(null);
const operation = ref<"submit" | "withdraw" | "delete" | null>(null);
const actionError = ref<string | null>(null);
let submitKey: string | null = null;

const canWithdraw = computed(
  () =>
    leave.value?.status === "PENDING" &&
    (auth.user?.permissions?.includes("campus.leave.withdraw") ?? false),
);
const busy = computed(() => operation.value !== null);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  try {
    const [detail, context] = await Promise.all([
      leaveApi.getLeave(leaveId.value),
      leaveApi.getFormContext().catch(() => null),
    ]);
    leave.value = detail;
    approvers.value = context?.approvers ?? [];
  } catch (error) {
    loadError.value = leaveErrorText(error, "请假详情加载失败，请稍后重试");
  } finally {
    loading.value = false;
  }
}

async function confirmAction(title: string, message: string): Promise<boolean> {
  try {
    const result = await showDialog({ title, message, showCancelButton: true });
    return result === "confirm";
  } catch {
    return false;
  }
}

async function submitDraft(): Promise<void> {
  if (!leave.value || busy.value) return;
  if (!(await confirmAction("提交申请", "提交后将进入审批，是否确认提交？"))) return;
  operation.value = "submit";
  actionError.value = null;
  try {
    submitKey ??= newLeaveIdempotencyKey("submit");
    leave.value = await leaveApi.submitLeave(leave.value.id, submitKey);
    submitKey = null;
    showToast("请假申请已提交");
  } catch (error) {
    actionError.value = leaveErrorText(error, "提交失败，请稍后重试");
  } finally {
    operation.value = null;
  }
}

async function withdraw(): Promise<void> {
  if (!leave.value || busy.value) return;
  if (!(await confirmAction("撤回申请", "撤回后将终止本次审批，是否确认撤回？"))) return;
  operation.value = "withdraw";
  actionError.value = null;
  try {
    leave.value = await leaveApi.withdrawLeave(leave.value.id);
    showToast("已撤回申请");
  } catch (error) {
    actionError.value = leaveErrorText(error, "撤回失败，请稍后重试");
  } finally {
    operation.value = null;
  }
}

async function removeDraft(): Promise<void> {
  if (!leave.value || busy.value) return;
  if (!(await confirmAction("删除草稿", "删除后草稿不可恢复，是否确认删除？"))) return;
  operation.value = "delete";
  actionError.value = null;
  try {
    await leaveApi.deleteDraft(leave.value.id);
    showToast("草稿已删除");
    await router.replace({ name: "leaves" });
  } catch (error) {
    actionError.value = leaveErrorText(error, "删除失败，请稍后重试");
  } finally {
    operation.value = null;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <div class="leave-detail-page">
    <van-nav-bar title="请假详情" left-arrow @click-left="router.replace({ name: 'leaves' })" />

    <div v-if="loading" class="hint" data-testid="leave-detail-loading">加载中...</div>
    <div v-else-if="loadError" class="error-block" data-testid="leave-detail-load-error">
      <p>{{ loadError }}</p>
      <van-button round size="small" data-testid="leave-detail-retry" @click="load">
        重试
      </van-button>
    </div>
    <template v-else-if="leave">
      <div class="summary">
        <span
          class="status"
          :class="`status-${leave.status.toLowerCase()}`"
          data-testid="leave-detail-status"
        >
          {{ leaveStatusLabel(leave.status) }}
        </span>
        <h2 data-testid="leave-detail-dates">{{ leaveDateRangeText(leave) }}</h2>
        <p class="reason" data-testid="leave-detail-reason">
          {{ leave.reason?.trim() || "未填写请假缘由" }}
        </p>
      </div>

      <div
        v-if="leave.status === 'REJECTED'"
        class="reject-box"
        data-testid="leave-detail-rejected"
      >
        <div class="reject-title">驳回理由</div>
        <p data-testid="leave-detail-decision-reason">
          {{ leave.decisionReason?.trim() || "未提供驳回理由" }}
        </p>
      </div>

      <van-cell-group inset style="margin-top: 12px">
        <van-cell title="姓名" :value="leave.studentName ?? '—'" data-testid="leave-detail-name" />
        <van-cell title="学号" :value="leave.studentNo ?? '—'" data-testid="leave-detail-no" />
        <van-cell title="班级" :value="leave.className ?? '—'" data-testid="leave-detail-class" />
        <van-cell
          title="请假天数"
          :value="leave.days ? `${leave.days} 天` : '—'"
          data-testid="leave-detail-days"
        />
        <van-cell
          title="审批人"
          :value="approverDisplayLabel(leave.approverId, approvers)"
          data-testid="leave-detail-approver"
        />
        <van-cell
          title="提交时间"
          :value="formatLeaveDateTime(leave.submittedAt)"
          data-testid="leave-detail-submitted"
        />
        <van-cell
          :title="leave.status === 'WITHDRAWN' ? '撤回时间' : '审批时间'"
          :value="formatLeaveDateTime(leave.decidedAt)"
          data-testid="leave-detail-decided"
        />
      </van-cell-group>

      <div v-if="actionError" class="error-line" data-testid="leave-detail-error">
        {{ actionError }}
      </div>

      <div v-if="leave.status === 'DRAFT'" class="actions">
        <van-button
          round
          block
          plain
          :disabled="busy"
          data-testid="leave-edit"
          @click="router.push({ name: 'leave-edit', params: { id: leave.id } })"
        >
          编辑草稿
        </van-button>
        <van-button
          round
          block
          type="primary"
          class="gap"
          :loading="operation === 'submit'"
          :disabled="busy"
          data-testid="leave-submit"
          @click="submitDraft"
        >
          提交申请
        </van-button>
        <van-button
          round
          block
          plain
          type="danger"
          class="gap"
          :loading="operation === 'delete'"
          :disabled="busy"
          data-testid="leave-delete"
          @click="removeDraft"
        >
          删除草稿
        </van-button>
      </div>

      <div v-if="canWithdraw" class="actions">
        <van-button
          round
          block
          plain
          :loading="operation === 'withdraw'"
          :disabled="busy"
          data-testid="leave-withdraw"
          @click="withdraw"
        >
          撤回申请
        </van-button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.leave-detail-page {
  padding-bottom: 32px;
}
.hint {
  text-align: center;
  color: #969799;
  padding: 32px 16px;
  font-size: 14px;
}
.error-block {
  text-align: center;
  color: #ee0a24;
  padding: 24px 16px;
  font-size: 14px;
}
.summary {
  margin: 12px 16px 0;
  padding: 14px 16px;
  border-radius: 10px;
  background: #f7f8fa;
}
.summary h2 {
  font-size: 16px;
  margin: 8px 0 6px;
}
.reason {
  margin: 0;
  color: #646566;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
.status {
  display: inline-block;
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 10px;
  background: #f2f3f5;
  color: #646566;
}
.status-pending {
  background: #fff7e6;
  color: #ad6800;
}
.status-approved {
  background: #e8f7ee;
  color: #007a3d;
}
.status-rejected {
  background: #ffece8;
  color: #cb2634;
}
.reject-box {
  margin: 12px 16px 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #ffece8;
  color: #cb2634;
  font-size: 13px;
  line-height: 1.5;
}
.reject-title {
  font-weight: 600;
  margin-bottom: 4px;
}
.reject-box p {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
.error-line {
  margin: 12px 16px 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #ffece8;
  color: #cb2634;
  font-size: 13px;
  line-height: 1.5;
}
.actions {
  padding: 16px 16px 0;
}
.gap {
  margin-top: 12px;
}
</style>
