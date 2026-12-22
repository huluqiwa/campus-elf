<script setup lang="ts">
/**
 * 消息详情抽屉（M5-MSG-UI）：直接展示列表已加载的完整正文（后端无单条详情端点）。
 * - 收件箱：展示发送方/通道/主题/正文/时间/已读状态；未读且持 school.message.read 可手动重试已读；
 * - 发件箱：展示收件人/邮件投递状态；DEAD 且持 school.message.send 可重发邮件（父页面二次确认）。
 */
import type { MessageView } from "@campus-elf/api-client";
import { computed } from "vue";

import {
  deliveryStatusLabel,
  deliveryStatusTagType,
  formatMessageDateTime,
  messageChannelLabel,
  messageCounterpartLabel,
  messageReadStatusLabel,
  messageSenderLabel,
  messageSubjectLabel,
} from "../message-logic";

const props = defineProps<{
  modelValue: boolean;
  message: MessageView | null;
  box: "inbox" | "sent";
  permissions: string[];
  markingRead: boolean;
  readError: string | null;
  resending: boolean;
}>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  "retry-read": [];
  resend: [];
}>();

const canRead = computed(() => props.permissions.includes("school.message.read"));
const canSend = computed(() => props.permissions.includes("school.message.send"));
const delivery = computed(() => props.message?.delivery ?? null);
const canResend = computed(
  () => props.box === "sent" && canSend.value && delivery.value?.status === "DEAD",
);
</script>

<template>
  <el-drawer
    :model-value="modelValue"
    size="520px"
    data-testid="message-detail-drawer"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <template #header>
      <span>消息详情</span>
    </template>

    <div v-if="message" class="detail-body">
      <div class="subject-row">
        <span class="subject" data-testid="message-detail-subject">
          {{ messageSubjectLabel(message.subject) }}
        </span>
        <el-tag size="small" data-testid="message-detail-channel">
          {{ messageChannelLabel(message) }}
        </el-tag>
      </div>

      <el-descriptions :column="1" border size="small">
        <el-descriptions-item label="发送时间">
          <span data-testid="message-detail-time">
            {{ formatMessageDateTime(message.created_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item v-if="box === 'inbox'" label="发送方">
          <span data-testid="message-detail-sender">{{ messageSenderLabel(message) }}</span>
        </el-descriptions-item>
        <el-descriptions-item v-else label="收件人">
          <span data-testid="message-detail-receiver">{{ messageCounterpartLabel(message) }}</span>
        </el-descriptions-item>
        <el-descriptions-item v-if="box === 'inbox'" label="状态">
          <el-tag
            size="small"
            :type="message.read_at ? 'success' : 'warning'"
            data-testid="message-detail-read-status"
          >
            {{ messageReadStatusLabel(message.read_at) }}
          </el-tag>
        </el-descriptions-item>
        <el-descriptions-item v-if="box === 'sent'" label="邮件状态">
          <el-tag
            v-if="delivery"
            size="small"
            :type="deliveryStatusTagType(delivery.status)"
            data-testid="message-detail-delivery-status"
          >
            {{ deliveryStatusLabel(delivery.status) }}
          </el-tag>
          <span v-else data-testid="message-detail-delivery-status">无邮件投递记录</span>
        </el-descriptions-item>
        <el-descriptions-item v-if="box === 'sent' && delivery" label="投递尝试">
          <span data-testid="message-detail-delivery-attempts">{{ delivery.attempts }} 次</span>
        </el-descriptions-item>
      </el-descriptions>

      <section class="content-section">
        <div class="section-label">正文</div>
        <div class="content" data-testid="message-detail-content">{{ message.content }}</div>
      </section>

      <div v-if="box === 'inbox' && !message.read_at" class="read-actions">
        <el-alert
          v-if="readError"
          type="error"
          :closable="false"
          show-icon
          data-testid="message-read-error"
        >
          {{ readError }}
        </el-alert>
        <el-button
          v-if="canRead"
          size="small"
          :loading="markingRead"
          data-testid="message-read-retry"
          @click="emit('retry-read')"
        >
          重试标记已读
        </el-button>
        <span v-else class="hint" data-testid="message-read-hint">当前账号无标记已读权限</span>
      </div>

      <div v-if="box === 'sent'" class="delivery-actions">
        <el-alert
          v-if="delivery?.status === 'DEAD'"
          type="error"
          :closable="false"
          show-icon
          data-testid="message-dead-alert"
        >
          邮件投递失败，可重新发送（仍会走邮件队列重试）。
        </el-alert>
        <el-button
          v-if="canResend"
          type="primary"
          size="small"
          :loading="resending"
          data-testid="message-resend"
          @click="emit('resend')"
        >
          重发邮件
        </el-button>
      </div>
    </div>
    <div v-else class="empty-detail" data-testid="message-detail-empty">消息不存在或已刷新</div>

    <template #footer>
      <el-button data-testid="message-detail-close" @click="emit('update:modelValue', false)">
        关闭
      </el-button>
    </template>
  </el-drawer>
</template>

<style scoped>
.detail-body {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.subject-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.subject {
  font-weight: 600;
  font-size: 16px;
  word-break: break-word;
}
.section-label {
  font-size: 13px;
  color: var(--el-text-color-secondary);
  margin-bottom: 8px;
}
.content {
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.6;
  padding: 12px;
  background: var(--el-fill-color-light);
  border-radius: 6px;
}
.read-actions,
.delivery-actions {
  display: flex;
  flex-direction: column;
  gap: 10px;
  align-items: flex-start;
}
.hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.empty-detail {
  text-align: center;
  color: var(--el-text-color-secondary);
  padding: 32px 0;
}
</style>
