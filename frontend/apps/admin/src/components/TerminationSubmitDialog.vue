<script setup lang="ts">
/**
 * 管理员发起账号删除/撤权弹窗（M5-DEL-UI）：
 * - 目标账号远程搜索（250ms 防抖 + 请求序号守卫；同租启用中且非本人，仅展示 id/显示名/类型）；
 * - 理由必填 1–500 字（按码点计）；
 * - Idempotency-Key 打开弹窗生成一次，同一弹窗重试复用，关闭重开重新生成；
 * - 失败保留弹窗内容，服务端 message 优先、错误码兜底。
 */
import type {
  AccountTerminationSubmitView,
  TerminationSubjectCandidateView,
} from "@campus-elf/api-client";
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { terminationApi } from "../api";
import { codePointLength } from "../logic";
import {
  normalizeCandidateQuery,
  newTerminationIdempotencyKey,
  subjectUserTypeLabel,
  terminationErrorText,
  terminationUserLabel,
  validateTerminationReason,
} from "../termination-logic";

const props = defineProps<{ modelValue: boolean }>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  submitted: [view: AccountTerminationSubmitView];
}>();

const subjectUserId = ref<string | null>(null);
const reason = ref("");
const candidates = ref<TerminationSubjectCandidateView[]>([]);
const candidatesLoading = ref(false);
const candidatesHasMore = ref(false);
const candidateError = ref<string | null>(null);
const submitError = ref<string | null>(null);
const submitting = ref(false);
const idempotencyKey = ref("");

const nameCache = new Map<string, TerminationSubjectCandidateView>();
let searchSeq = 0;
let searchTimer: ReturnType<typeof setTimeout> | null = null;

const reasonLength = computed(() => codePointLength(reason.value.trim()));

function candidateLabel(candidate: TerminationSubjectCandidateView): string {
  return `${terminationUserLabel(candidate.display_name, candidate.id)}（${subjectUserTypeLabel(
    candidate.user_type,
  )}）`;
}

function mergeSelectedOptions(results: TerminationSubjectCandidateView[]): void {
  for (const item of results) nameCache.set(item.id, item);
  const selectedId = subjectUserId.value;
  if (selectedId && !results.some((item) => item.id === selectedId)) {
    const cached = nameCache.get(selectedId);
    candidates.value = cached ? [cached, ...results] : results;
    return;
  }
  candidates.value = results;
}

async function searchCandidates(query: string): Promise<void> {
  const seq = ++searchSeq;
  candidatesLoading.value = true;
  candidateError.value = null;
  try {
    const data = await terminationApi.listTerminationSubjectCandidates({
      q: query || undefined,
      limit: 20,
    });
    if (seq !== searchSeq) return;
    candidatesHasMore.value = data.has_more;
    mergeSelectedOptions(data.items);
  } catch (error) {
    if (seq !== searchSeq) return;
    candidatesHasMore.value = false;
    candidateError.value = terminationErrorText(error, "候选账号搜索失败，请重试");
  } finally {
    if (seq === searchSeq) candidatesLoading.value = false;
  }
}

function onSearchCandidates(query: string): void {
  const normalized = normalizeCandidateQuery(query);
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchTimer = null;
    void searchCandidates(normalized);
  }, 250);
}

function resetForOpen(): void {
  subjectUserId.value = null;
  reason.value = "";
  submitError.value = null;
  candidateError.value = null;
  candidates.value = [];
  candidatesHasMore.value = false;
  candidatesLoading.value = false;
  submitting.value = false;
  nameCache.clear();
  idempotencyKey.value = newTerminationIdempotencyKey();
  searchSeq += 1;
  if (searchTimer) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  void searchCandidates("");
}

watch(
  () => props.modelValue,
  (open) => {
    if (!open) {
      searchSeq += 1;
      if (searchTimer) {
        clearTimeout(searchTimer);
        searchTimer = null;
      }
      return;
    }
    resetForOpen();
  },
);

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer);
});

async function onSubmit(): Promise<void> {
  if (submitting.value) return;
  const selected = (subjectUserId.value ?? "").trim();
  if (!selected) {
    submitError.value = "请选择要处理的账号";
    return;
  }
  const reasonError = validateTerminationReason(reason.value, { required: true });
  if (reasonError) {
    submitError.value = reasonError;
    return;
  }
  submitting.value = true;
  submitError.value = null;
  try {
    const view = await terminationApi.submitAdminAccountTermination(
      { subjectUserId: selected, reason: reason.value.trim() },
      idempotencyKey.value,
    );
    emit("submitted", view);
    emit("update:modelValue", false);
  } catch (error) {
    submitError.value = terminationErrorText(error, "发起失败，请稍后重试");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="发起账号删除/撤权"
    width="560px"
    :close-on-click-modal="false"
    data-testid="termination-submit-dialog"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="dialog-body">
      <p class="hint">
        只能对同校启用中的其他账号发起；提交后进入审批中心，审批通过后账号进入 5 天只读保留期。
      </p>

      <label class="field-label" for="termination-submit-candidate">目标账号</label>
      <el-select
        id="termination-submit-candidate"
        v-model="subjectUserId"
        filterable
        remote
        :remote-method="onSearchCandidates"
        :loading="candidatesLoading"
        placeholder="输入姓名搜索并选择账号"
        class="full-width"
        data-testid="termination-submit-candidate"
      >
        <el-option
          v-for="option in candidates"
          :key="option.id"
          :label="candidateLabel(option)"
          :value="option.id"
        />
      </el-select>
      <div v-if="candidatesHasMore" class="hint" data-testid="termination-submit-has-more">
        候选结果较多，请输入更多姓名缩小范围
      </div>
      <div
        v-if="candidateError"
        class="inline-error"
        data-testid="termination-submit-candidate-error"
      >
        {{ candidateError }}
      </div>

      <label class="field-label" for="termination-submit-reason">申请理由</label>
      <el-input
        id="termination-submit-reason"
        v-model="reason"
        type="textarea"
        :rows="4"
        placeholder="请输入申请理由（1–500 个字）"
        data-testid="termination-submit-reason"
      />
      <div class="counter" data-testid="termination-submit-reason-counter">
        {{ reasonLength }}/500
      </div>

      <el-alert
        v-if="submitError"
        type="error"
        :closable="false"
        show-icon
        data-testid="termination-submit-error"
      >
        {{ submitError }}
      </el-alert>
    </div>

    <template #footer>
      <el-button data-testid="termination-submit-cancel" @click="emit('update:modelValue', false)">
        取消
      </el-button>
      <el-button
        type="danger"
        :loading="submitting"
        data-testid="termination-submit-confirm"
        @click="onSubmit"
      >
        提交申请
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
  font-size: 13px;
  margin: 0 0 4px;
}
.field-label {
  margin-top: 8px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}
.full-width {
  width: 100%;
}
.counter {
  text-align: right;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.inline-error {
  color: var(--el-color-danger);
  font-size: 12px;
}
</style>
