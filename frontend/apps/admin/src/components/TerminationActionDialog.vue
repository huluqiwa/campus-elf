<script setup lang="ts">
/**
 * 账号删除/撤权写操作弹窗（M5-DEL-UI）：冻结 / 解冻复核 / 申诉复核。
 * - 理由必填 1–500 字；解冻顺延天数 0–30 整数；申诉决定 maintain|revoke；
 * - 幂等键在打开弹窗时生成一次，同一弹窗重试复用，关闭重开重新生成；
 * - 失败保留已填内容并用错误码兜底文案。
 */
import type { AppealReviewDecision, AccountTerminationSubmitView } from "@campus-elf/api-client";
import { ElMessageBox } from "element-plus";
import { computed, ref, watch } from "vue";

import { terminationApi } from "../api";
import { codePointLength } from "../logic";
import {
  extendDaysError,
  newTerminationIdempotencyKey,
  terminationErrorText,
  validateTerminationReason,
} from "../termination-logic";

export type TerminationActionKind = "freeze" | "unfreeze" | "review-appeal";

const props = defineProps<{
  modelValue: boolean;
  kind: TerminationActionKind;
  terminationId: string | null;
}>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  done: [kind: TerminationActionKind, view: AccountTerminationSubmitView];
}>();

const reason = ref("");
const extendDays = ref<number | null>(0);
const decision = ref<AppealReviewDecision>("maintain");
const submitError = ref<string | null>(null);
const submitting = ref(false);
const idempotencyKey = ref("");

const reasonLength = computed(() => codePointLength(reason.value.trim()));

const title = computed(() => {
  if (props.kind === "freeze") return "冻结保留期";
  if (props.kind === "unfreeze") return "解冻并恢复保留期";
  return "处理申诉";
});
const hint = computed(() => {
  if (props.kind === "freeze") {
    return "冻结后删除倒计时暂停，申请转入人工复核；解冻时可选择是否顺延保留期。";
  }
  if (props.kind === "unfreeze") return "解冻后保留期倒计时恢复，可按需顺延 0–30 天。";
  return "维持：恢复只读保留期倒计时；撤销：账号恢复启用，本次删除申请结束。";
});
const confirmText = computed(() => {
  if (props.kind === "freeze") return "确认冻结";
  if (props.kind === "unfreeze") return "确认解冻";
  return "提交复核";
});

function resetForOpen(): void {
  reason.value = "";
  extendDays.value = 0;
  decision.value = "maintain";
  submitError.value = null;
  submitting.value = false;
  idempotencyKey.value = newTerminationIdempotencyKey();
}

watch(
  () => [props.modelValue, props.kind, props.terminationId] as const,
  ([open]) => {
    if (open) resetForOpen();
  },
);

async function onSubmit(): Promise<void> {
  if (submitting.value) return;
  const terminationId = props.terminationId;
  if (!terminationId) {
    submitError.value = "未选择要处理的申请";
    return;
  }
  const reasonError = validateTerminationReason(reason.value, { required: true });
  if (reasonError) {
    submitError.value = reasonError;
    return;
  }
  if (props.kind === "unfreeze") {
    const extendError = extendDaysError(extendDays.value);
    if (extendError) {
      submitError.value = extendError;
      return;
    }
  }
  if (props.kind === "review-appeal" && decision.value === "revoke") {
    try {
      await ElMessageBox.confirm(
        "撤销后将立即恢复该账号为启用状态，本次账号删除/撤权申请结束；该操作不可撤回。",
        "确认撤销删除/撤权",
        {
          type: "warning",
          confirmButtonText: "确认撤销",
          cancelButtonText: "取消",
        },
      );
    } catch {
      return;
    }
  }
  submitting.value = true;
  submitError.value = null;
  const trimmed = reason.value.trim();
  try {
    let view: AccountTerminationSubmitView;
    if (props.kind === "freeze") {
      view = await terminationApi.freezeSchoolAccountTermination(
        terminationId,
        { reason: trimmed },
        idempotencyKey.value,
      );
    } else if (props.kind === "unfreeze") {
      view = await terminationApi.unfreezeSchoolAccountTermination(
        terminationId,
        { reason: trimmed, extendDays: extendDays.value as number },
        idempotencyKey.value,
      );
    } else {
      view = await terminationApi.reviewSchoolAccountTerminationAppeal(
        terminationId,
        { decision: decision.value, reason: trimmed },
        idempotencyKey.value,
      );
    }
    emit("done", props.kind, view);
    emit("update:modelValue", false);
  } catch (error) {
    submitError.value = terminationErrorText(error, "操作失败，请稍后重试");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="title"
    width="520px"
    :close-on-click-modal="false"
    data-testid="termination-action-dialog"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="dialog-body">
      <el-alert type="info" :closable="false" show-icon>{{ hint }}</el-alert>

      <template v-if="kind === 'review-appeal'">
        <label class="field-label">复核决定</label>
        <el-radio-group v-model="decision" data-testid="termination-review-decision">
          <el-radio value="maintain" data-testid="termination-review-maintain">
            维持（恢复保留期倒计时）
          </el-radio>
          <el-radio value="revoke" data-testid="termination-review-revoke">
            撤销（恢复账号为启用）
          </el-radio>
        </el-radio-group>
      </template>

      <template v-if="kind === 'unfreeze'">
        <label class="field-label" for="termination-action-extend-days">顺延天数</label>
        <el-input-number
          id="termination-action-extend-days"
          v-model="extendDays"
          :min="0"
          :max="30"
          :step="1"
          :precision="0"
          data-testid="termination-action-extend-days"
        />
        <div class="hint">顺延 0 表示不延长，直接恢复原到期时间；最多 30 天。</div>
      </template>

      <label class="field-label" for="termination-action-reason">理由</label>
      <el-input
        id="termination-action-reason"
        v-model="reason"
        type="textarea"
        :rows="4"
        placeholder="请输入理由（1–500 个字）"
        data-testid="termination-action-reason"
      />
      <div class="counter" data-testid="termination-action-reason-counter">
        {{ reasonLength }}/500
      </div>

      <el-alert
        v-if="submitError"
        type="error"
        :closable="false"
        show-icon
        data-testid="termination-action-error"
      >
        {{ submitError }}
      </el-alert>
    </div>

    <template #footer>
      <el-button data-testid="termination-action-cancel" @click="emit('update:modelValue', false)">
        取消
      </el-button>
      <el-button
        type="primary"
        :loading="submitting"
        data-testid="termination-action-confirm"
        @click="onSubmit"
      >
        {{ confirmText }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.dialog-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.field-label {
  margin-top: 8px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}
.counter {
  text-align: right;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
