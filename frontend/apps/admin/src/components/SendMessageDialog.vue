<script setup lang="ts">
/**
 * 发消息弹窗（M5-MSG-UI）：
 * - 收件人远程搜索（250ms 防抖 + 请求序号守卫，只展示 id + 显示名，空名回退短 ID）；
 * - 主题可空 ≤200 字、正文必填 1–2000 字（去首尾空白后按码点计）；
 * - Idempotency-Key 打开弹窗时生成一次，同一弹窗重试复用，关闭重开重新生成；
 * - 服务端 403/404/409/422 以服务端 message 为主、错误码兜底；失败保留弹窗内容。
 */
import type { MessageRecipientCandidateView, MessageView } from "@campus-elf/api-client";
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { messagesApi } from "../api";
import {
  MESSAGE_RECIPIENT_QUERY_MAX,
  messageErrorText,
  messageTextLength,
  newMessageIdempotencyKey,
  shortUserId,
  validateSendMessageDraft,
} from "../message-logic";

const props = defineProps<{ modelValue: boolean }>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  sent: [message: MessageView];
}>();

const receiverId = ref<string | null>(null);
const subject = ref("");
const content = ref("");
const candidates = ref<MessageRecipientCandidateView[]>([]);
const candidatesLoading = ref(false);
const candidatesHasMore = ref(false);
const candidateError = ref<string | null>(null);
const submitError = ref<string | null>(null);
const submitting = ref(false);
const idempotencyKey = ref("");

const nameCache = new Map<string, string | null>();
let searchSeq = 0;
let searchTimer: ReturnType<typeof setTimeout> | null = null;

const subjectLength = computed(() => messageTextLength(subject.value.trim()));
const contentLength = computed(() => messageTextLength(content.value.trim()));

function candidateLabel(candidate: MessageRecipientCandidateView): string {
  const name = (candidate.display_name ?? "").trim();
  return name || shortUserId(candidate.id);
}

function mergeSelectedOptions(results: MessageRecipientCandidateView[]): void {
  for (const item of results) nameCache.set(item.id, item.display_name);
  const selectedId = receiverId.value;
  if (selectedId && !results.some((item) => item.id === selectedId)) {
    candidates.value = [
      { id: selectedId, display_name: nameCache.get(selectedId) ?? null },
      ...results,
    ];
    return;
  }
  candidates.value = results;
}

async function searchRecipients(query: string): Promise<void> {
  const seq = ++searchSeq;
  candidatesLoading.value = true;
  candidateError.value = null;
  try {
    const data = await messagesApi.listMessageRecipientCandidates({
      q: query.trim() || undefined,
      limit: 20,
    });
    if (seq !== searchSeq) return;
    candidatesHasMore.value = data.has_more;
    mergeSelectedOptions(data.items);
  } catch (error) {
    if (seq !== searchSeq) return;
    candidatesHasMore.value = false;
    candidateError.value = messageErrorText(error, "收件人搜索失败，请重试");
  } finally {
    if (seq === searchSeq) candidatesLoading.value = false;
  }
}

function onSearchRecipients(query: string): void {
  // 与后端「去首尾空白后按码点 ≤50」口径一致，避免超长原始输入触发 422。
  const normalized = Array.from(query.trim()).slice(0, MESSAGE_RECIPIENT_QUERY_MAX).join("");
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchTimer = null;
    void searchRecipients(normalized);
  }, 250);
}

function resetForOpen(): void {
  receiverId.value = null;
  subject.value = "";
  content.value = "";
  submitError.value = null;
  candidateError.value = null;
  candidates.value = [];
  candidatesHasMore.value = false;
  candidatesLoading.value = false;
  submitting.value = false;
  nameCache.clear();
  idempotencyKey.value = newMessageIdempotencyKey();
  searchSeq += 1;
  if (searchTimer) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  void searchRecipients("");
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
  const validation = validateSendMessageDraft({
    receiverId: receiverId.value,
    subject: subject.value,
    content: content.value,
  });
  if (!validation.ok) {
    submitError.value = validation.message;
    return;
  }
  submitting.value = true;
  submitError.value = null;
  try {
    const message = await messagesApi.sendSchoolMessage(
      {
        receiverId: validation.receiverId,
        subject: validation.subject,
        content: validation.content,
      },
      idempotencyKey.value,
    );
    emit("sent", message);
    emit("update:modelValue", false);
  } catch (error) {
    submitError.value = messageErrorText(error, "发送失败，请稍后重试");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="发送消息"
    width="560px"
    :close-on-click-modal="false"
    data-testid="message-send-dialog"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="send-body">
      <p class="hint">只能向本校启用中的账号发送站内信；收件人仅支持按姓名搜索。</p>

      <label class="field-label" for="message-send-receiver">收件人</label>
      <el-select
        id="message-send-receiver"
        v-model="receiverId"
        filterable
        remote
        :remote-method="onSearchRecipients"
        :loading="candidatesLoading"
        placeholder="输入姓名搜索并选择收件人"
        class="full-width"
        data-testid="message-send-receiver"
      >
        <el-option
          v-for="option in candidates"
          :key="option.id"
          :label="candidateLabel(option)"
          :value="option.id"
        />
      </el-select>
      <div v-if="candidatesHasMore" class="hint" data-testid="message-recipient-has-more">
        候选结果较多，请输入更多姓名缩小范围
      </div>
      <div v-if="candidateError" class="inline-error" data-testid="message-recipient-error">
        {{ candidateError }}
      </div>

      <label class="field-label" for="message-send-subject">主题（可选）</label>
      <el-input
        id="message-send-subject"
        v-model="subject"
        placeholder="最多 200 个字符"
        data-testid="message-send-subject"
      />
      <div class="counter" data-testid="message-subject-counter">{{ subjectLength }}/200</div>

      <label class="field-label" for="message-send-content">正文</label>
      <el-input
        id="message-send-content"
        v-model="content"
        type="textarea"
        :rows="6"
        placeholder="请输入消息正文（1–2000 个字符）"
        data-testid="message-send-content"
      />
      <div class="counter" data-testid="message-content-counter">{{ contentLength }}/2000</div>

      <el-alert
        v-if="submitError"
        type="error"
        :closable="false"
        show-icon
        data-testid="message-send-error"
      >
        {{ submitError }}
      </el-alert>
    </div>

    <template #footer>
      <el-button data-testid="message-send-cancel" @click="emit('update:modelValue', false)">
        取消
      </el-button>
      <el-button
        type="primary"
        :loading="submitting"
        :disabled="submitting"
        data-testid="message-send-submit"
        @click="onSubmit"
      >
        发送
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.send-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.hint {
  margin: 0 0 4px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
}
.field-label {
  margin-top: 6px;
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
