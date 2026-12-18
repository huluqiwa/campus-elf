<!-- C 端请假表单（M5-LEAVE-04）：新建/编辑草稿 + 校验 + 幂等保存/提交。 -->

<script setup lang="ts">
import type { LeaveApproverOption, LeaveFormContext, LeaveView } from "@campus-elf/api-client";
import { showToast } from "vant";
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import { leaveApi } from "../leave-api";
import {
  approverDisplayLabel,
  approverOptionLabel,
  computeLeaveDays,
  LEAVE_REASON_MAX,
  LEAVE_REASON_MIN,
  leaveBlockersText,
  leaveErrorCode,
  leaveErrorText,
  leaveReasonLength,
  newLeaveIdempotencyKey,
  validateLeaveForm,
} from "../leave-logic";

const route = useRoute();
const router = useRouter();

const leaveId = computed(() => (typeof route.params.id === "string" ? route.params.id : null));
const isEdit = computed(() => leaveId.value !== null);

const loading = ref(true);
const loadError = ref<string | null>(null);
const context = ref<LeaveFormContext | null>(null);
const existing = ref<LeaveView | null>(null);
const draftId = ref<string | null>(null);

const approverId = ref<string | null>(null);
const startDate = ref("");
const endDate = ref("");
const reason = ref("");
const saving = ref<"draft" | "submit" | null>(null);
const formError = ref<string | null>(null);

// 创建/提交幂等键在首次调用时生成并随重试复用；表单字段变动后重置，避免旧键配新载荷。
let createKey: string | null = null;
const submitKey = ref<string | null>(null);
/** 最近一次成功保存（创建或 PATCH）的表单快照；用于响应丢失后跳过 PATCH、直接重放提交。 */
const savedSnapshot = ref<string | null>(null);

watch([approverId, startDate, endDate, reason], () => {
  createKey = null;
  submitKey.value = null;
});

const title = computed(() => (isEdit.value ? "编辑请假" : "新建请假"));
const canEdit = computed(() => !existing.value || existing.value.status === "DRAFT");
const blockerText = computed(() =>
  context.value ? leaveBlockersText(context.value.blockers) : null,
);

const approverOptions = computed<LeaveApproverOption[]>(() => {
  const options = [...(context.value?.approvers ?? [])];
  const current = approverId.value;
  if (current && !options.some((item) => item.id === current)) {
    options.push({
      id: current,
      displayName: `原审批人（尾号 ${current.slice(-4)}）`,
      roles: [],
    });
  }
  return options;
});

const studentName = computed(
  () => context.value?.studentName ?? existing.value?.studentName ?? "—",
);
const studentNo = computed(() => context.value?.studentNo ?? existing.value?.studentNo ?? "—");
const className = computed(() => context.value?.className ?? existing.value?.className ?? "—");

const days = computed(() => computeLeaveDays(startDate.value, endDate.value));
const reasonLength = computed(() => leaveReasonLength(reason.value.trim()));
const savingBusy = computed(() => saving.value !== null);
const actionsDisabled = computed(
  () => savingBusy.value || Boolean(blockerText.value) || !canEdit.value,
);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  try {
    const [ctx, leave] = await Promise.all([
      leaveApi.getFormContext(),
      leaveId.value ? leaveApi.getLeave(leaveId.value) : Promise.resolve(null),
    ]);
    context.value = ctx;
    if (leave) {
      existing.value = leave;
      draftId.value = leave.id;
      approverId.value = leave.approverId;
      startDate.value = leave.startDate ?? "";
      endDate.value = leave.endDate ?? "";
      reason.value = leave.reason ?? "";
    }
  } catch (error) {
    loadError.value = leaveErrorText(error, "请假信息加载失败，请稍后重试");
  } finally {
    loading.value = false;
  }
}

function back(): void {
  if (draftId.value) {
    void router.push({ name: "leave-detail", params: { id: draftId.value } });
    return;
  }
  void router.push({ name: "leaves" });
}

function snapshotKey(payload: {
  approverId: string | null;
  reason: string;
  days: number;
  startDate: string;
  endDate: string;
}): string {
  return JSON.stringify(payload);
}

/** 校验并保存草稿：已有草稿且字段未变时跳过 PATCH；返回草稿 id（校验/无权限失败返回 null）。 */
async function persistDraft(): Promise<string | null> {
  if (!canEdit.value) return null;
  const validation = validateLeaveForm({
    approverId: approverId.value,
    reason: reason.value,
    startDate: startDate.value,
    endDate: endDate.value,
  });
  if (!validation.ok) {
    formError.value = validation.message;
    return null;
  }
  formError.value = null;
  const payload = {
    approverId: approverId.value,
    reason: validation.reason,
    days: validation.days,
    startDate: startDate.value,
    endDate: endDate.value,
  };
  const payloadKey = snapshotKey(payload);
  if (draftId.value) {
    if (savedSnapshot.value === payloadKey) return draftId.value;
    const updated = await leaveApi.updateDraft(draftId.value, payload);
    savedSnapshot.value = payloadKey;
    return updated.id;
  }
  createKey ??= newLeaveIdempotencyKey("create");
  const created = await leaveApi.createDraft(payload, createKey);
  createKey = null;
  draftId.value = created.id;
  savedSnapshot.value = payloadKey;
  return created.id;
}

async function saveDraft(): Promise<void> {
  if (actionsDisabled.value) return;
  saving.value = "draft";
  try {
    const savedId = await persistDraft();
    if (!savedId) return;
    showToast("草稿已保存");
    await router.push({ name: "leave-detail", params: { id: savedId } });
  } catch (error) {
    formError.value = leaveErrorText(error, "保存草稿失败，请稍后重试");
  } finally {
    saving.value = null;
  }
}

async function saveAndSubmit(): Promise<void> {
  if (actionsDisabled.value) return;
  saving.value = "submit";
  try {
    let leaveToSubmit: string | null;
    if (draftId.value && savedSnapshot.value !== null && submitKey.value !== null) {
      // 上次提交可能已在服务端成功但响应丢失：字段未变则跳过 PATCH，直接用原幂等键重放提交。
      const currentKey = snapshotKey({
        approverId: approverId.value,
        reason: reason.value.trim(),
        days: days.value ?? 0,
        startDate: startDate.value,
        endDate: endDate.value,
      });
      leaveToSubmit =
        savedSnapshot.value === currentKey && days.value !== null
          ? draftId.value
          : await persistDraft();
    } else {
      leaveToSubmit = await persistDraft();
    }
    if (!leaveToSubmit) return;
    submitKey.value ??= newLeaveIdempotencyKey("submit");
    await leaveApi.submitLeave(leaveToSubmit, submitKey.value);
    showToast("请假申请已提交");
    await router.push({ name: "leave-detail", params: { id: leaveToSubmit } });
  } catch (error) {
    if (leaveErrorCode(error) === "LEAVE_NOT_DRAFT" && draftId.value) {
      await router.replace({ name: "leave-detail", params: { id: draftId.value } });
      showToast("申请状态已更新，已为你打开详情");
      return;
    }
    formError.value = leaveErrorText(error, "提交失败，请稍后重试");
  } finally {
    saving.value = null;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <div class="leave-form-page">
    <van-nav-bar :title="title" left-arrow @click-left="back" />

    <div v-if="loading" class="hint" data-testid="leave-form-loading">加载中...</div>
    <div v-else-if="loadError" class="error" data-testid="leave-form-load-error">
      <p>{{ loadError }}</p>
      <van-button round size="small" data-testid="leave-form-retry" @click="load">
        重试
      </van-button>
    </div>
    <template v-else>
      <div v-if="!canEdit" class="notice" data-testid="leave-form-readonly">
        仅草稿状态可编辑，当前状态不可修改。
      </div>
      <div v-if="blockerText" class="notice" data-testid="leave-form-blockers">
        {{ blockerText }}
      </div>

      <van-cell-group inset title="学生信息" style="margin-top: 12px">
        <van-cell title="姓名" :value="studentName" data-testid="leave-profile-name" />
        <van-cell title="学号" :value="studentNo" data-testid="leave-profile-no" />
        <van-cell title="班级" :value="className" data-testid="leave-profile-class" />
      </van-cell-group>

      <van-cell-group inset title="审批人" style="margin-top: 12px">
        <div class="approver-list" data-testid="leave-approver-group">
          <van-radio-group v-model="approverId" :disabled="!canEdit">
            <van-radio
              v-for="option in approverOptions"
              :key="option.id"
              :name="option.id"
              class="approver-item"
              :data-testid="`leave-approver-${option.id}`"
            >
              {{ approverOptionLabel(option) }}
            </van-radio>
          </van-radio-group>
          <p v-if="approverOptions.length === 0" class="hint-inline">暂无可选审批人</p>
          <p v-if="existing?.approverId" class="helper">
            当前审批人：{{ approverDisplayLabel(existing.approverId, context?.approvers ?? []) }}
          </p>
        </div>
      </van-cell-group>

      <van-cell-group inset title="请假信息" style="margin-top: 12px">
        <van-field
          v-model="startDate"
          type="date"
          label="开始日期"
          :disabled="!canEdit"
          data-testid="leave-start-date"
        />
        <van-field
          v-model="endDate"
          type="date"
          label="结束日期"
          :disabled="!canEdit"
          data-testid="leave-end-date"
        />
        <van-cell title="请假天数" :value="days ? `${days} 天` : '—'" data-testid="leave-days" />
        <van-field
          v-model="reason"
          type="textarea"
          rows="5"
          label="请假缘由"
          placeholder="请填写请假缘由（不少于 50 字）"
          :disabled="!canEdit"
          data-testid="leave-reason"
        />
        <div class="helper reason-helper" data-testid="leave-reason-count">
          已填 {{ reasonLength }} 字（至少 {{ LEAVE_REASON_MIN }} 字，最多
          {{ LEAVE_REASON_MAX }} 字）
        </div>
      </van-cell-group>

      <div v-if="formError" class="error" data-testid="leave-form-error">{{ formError }}</div>

      <div class="actions">
        <van-button
          round
          block
          plain
          :loading="saving === 'draft'"
          :disabled="actionsDisabled"
          data-testid="leave-save-draft"
          @click="saveDraft"
        >
          保存草稿
        </van-button>
        <van-button
          round
          block
          type="primary"
          class="submit-btn"
          :loading="saving === 'submit'"
          :disabled="actionsDisabled"
          data-testid="leave-save-submit"
          @click="saveAndSubmit"
        >
          保存并提交
        </van-button>
      </div>
    </template>
  </div>
</template>

<style scoped>
.leave-form-page {
  padding-bottom: 32px;
}
.hint {
  text-align: center;
  color: #969799;
  padding: 32px 16px;
  font-size: 14px;
}
.hint-inline {
  color: #969799;
  font-size: 13px;
  padding: 8px 16px;
  margin: 0;
}
.error {
  margin: 12px 16px 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #ffece8;
  color: #cb2634;
  font-size: 13px;
  line-height: 1.5;
}
.error p {
  text-align: center;
  margin: 0 0 8px;
}
.notice {
  margin: 12px 16px 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #fff7e6;
  color: #ad6800;
  font-size: 13px;
  line-height: 1.5;
}
.approver-list {
  padding: 8px 0;
}
.approver-item {
  display: flex;
  align-items: center;
  padding: 8px 16px;
}
.helper {
  color: #969799;
  font-size: 12px;
  padding: 6px 16px 0;
  margin: 0;
}
.reason-helper {
  padding-bottom: 10px;
}
.actions {
  padding: 16px;
}
.submit-btn {
  margin-top: 12px;
}
</style>
