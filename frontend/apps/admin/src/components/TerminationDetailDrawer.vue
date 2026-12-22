<script setup lang="ts">
/**
 * 账号删除/撤权详情抽屉（M5-DEL-UI）：
 * - 展示最小字段详情与事件时间线（含申请理由、审批单号、冻结理由、凭证时间）；
 * - 写操作按钮按状态与权限显隐：RETENTION_READONLY→冻结、FROZEN→解冻、APPEALED→申诉复核；
 * - PENDING_APPROVAL 只提示去审批中心处理、PENDING_SAAS_REVIEW 只提示等待平台复核，本页不另设通过/驳回入口；
 * - 不展示证据对象键/内部哈希等字段（后端已不下发）。
 */
import type { TerminationDetailView } from "@campus-elf/api-client";
import { computed } from "vue";

import {
  awaitingApprovalHint,
  canFreeze,
  canReviewAppeal,
  canUnfreeze,
  formatTerminationDateTime,
  initiatorTypeLabel,
  subjectUserTypeLabel,
  terminationEventActorLabel,
  terminationEventLabel,
  terminationStatusMeta,
  terminationUserLabel,
} from "../termination-logic";

const props = defineProps<{
  modelValue: boolean;
  detail: TerminationDetailView | null;
  loading: boolean;
  loadError: string | null;
  permissions: string[];
}>();

const emit = defineEmits<{
  "update:modelValue": [visible: boolean];
  retry: [];
  freeze: [];
  unfreeze: [];
  "review-appeal": [];
}>();

const statusMeta = computed(() =>
  props.detail ? terminationStatusMeta(props.detail.status) : null,
);
const approvalHint = computed(() =>
  props.detail ? awaitingApprovalHint(props.detail.status) : null,
);
const canFreezeNow = computed(
  () => !!props.detail && canFreeze(props.detail.status, props.permissions),
);
const canUnfreezeNow = computed(
  () => !!props.detail && canUnfreeze(props.detail.status, props.permissions),
);
const canReviewNow = computed(
  () => !!props.detail && canReviewAppeal(props.detail.status, props.permissions),
);
const hasAnyAction = computed(
  () => canFreezeNow.value || canUnfreezeNow.value || canReviewNow.value,
);
</script>

<template>
  <el-drawer
    :model-value="modelValue"
    size="620px"
    data-testid="termination-detail-drawer"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <template #header>
      <span>账号删除/撤权详情</span>
    </template>

    <div v-if="loading" class="state-hint" data-testid="termination-detail-loading">加载中...</div>
    <div v-else-if="loadError" class="state-error" data-testid="termination-detail-error">
      <p>{{ loadError }}</p>
      <el-button size="small" data-testid="termination-detail-retry" @click="emit('retry')">
        重试
      </el-button>
    </div>
    <div v-else-if="!detail" class="state-hint" data-testid="termination-detail-empty">
      申请不存在或已刷新
    </div>
    <div v-else class="detail-body">
      <div class="head-row">
        <span class="subject" data-testid="termination-detail-subject">
          {{ terminationUserLabel(detail.subject_display_name, detail.subject_user_id) }}
        </span>
        <el-tag
          v-if="statusMeta"
          size="small"
          :type="statusMeta.tone"
          data-testid="termination-detail-status"
        >
          {{ statusMeta.label }}
        </el-tag>
      </div>

      <el-descriptions :column="1" border size="small">
        <el-descriptions-item label="账号类型">
          <span data-testid="termination-detail-subject-type">
            {{ subjectUserTypeLabel(detail.subject_user_type) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="发起方式">
          <span data-testid="termination-detail-initiator">
            {{ initiatorTypeLabel(detail.initiator_type) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="发起人">
          <span data-testid="termination-detail-requested-by">
            {{ terminationUserLabel(detail.requested_by_display_name, detail.requested_by) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="申请理由">
          <span data-testid="termination-detail-reason">{{ detail.reason || "—" }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="审批单号">
          <span data-testid="termination-detail-approval-id">
            {{ detail.approval_request_id || "—" }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="创建时间">
          <span data-testid="termination-detail-created-at">
            {{ formatTerminationDateTime(detail.created_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="保留期">
          <span data-testid="termination-detail-retention">
            {{ formatTerminationDateTime(detail.retention_start_at) }}
            —
            {{ formatTerminationDateTime(detail.retention_end_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail.freeze_started_at" label="冻结开始时间">
          <span data-testid="termination-detail-freeze-started">
            {{ formatTerminationDateTime(detail.freeze_started_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail.freeze_reason" label="冻结理由">
          <span data-testid="termination-detail-freeze-reason">{{ detail.freeze_reason }}</span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail.appeal_submitted_at" label="申诉提交时间">
          <span data-testid="termination-detail-appeal-at">
            {{ formatTerminationDateTime(detail.appeal_submitted_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail.proof_generated_at" label="删除凭证生成时间">
          <span data-testid="termination-detail-proof-generated">
            {{ formatTerminationDateTime(detail.proof_generated_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item v-if="detail.proof_backup_expiry_at" label="备份到期时间">
          <span data-testid="termination-detail-proof-expiry">
            {{ formatTerminationDateTime(detail.proof_backup_expiry_at) }}
          </span>
        </el-descriptions-item>
        <el-descriptions-item label="最近更新">
          <span data-testid="termination-detail-updated-at">
            {{ formatTerminationDateTime(detail.updated_at) }}
          </span>
        </el-descriptions-item>
      </el-descriptions>

      <el-alert
        v-if="approvalHint"
        type="info"
        :closable="false"
        show-icon
        data-testid="termination-approval-hint"
      >
        {{ approvalHint }}
      </el-alert>

      <section class="events-section">
        <div class="section-label">处理记录</div>
        <ul v-if="detail.events.length" class="timeline" data-testid="termination-events">
          <li
            v-for="(event, index) in detail.events"
            :key="`${event.event_type}-${event.created_at}-${index}`"
            class="timeline-item"
            data-testid="termination-event-item"
          >
            <div class="event-head">
              <span class="event-type" :data-testid="`termination-event-type-${index}`">
                {{ terminationEventLabel(event.event_type) }}
              </span>
              <span class="event-time">{{ formatTerminationDateTime(event.created_at) }}</span>
            </div>
            <div class="event-meta">
              操作人：
              {{
                terminationEventActorLabel(
                  event.event_type,
                  event.actor_id,
                  event.actor_display_name,
                )
              }}
            </div>
            <div v-if="event.reason" class="event-reason">原因：{{ event.reason }}</div>
          </li>
        </ul>
        <div v-else class="state-hint" data-testid="termination-events-empty">暂无处理记录</div>
      </section>

      <div v-if="hasAnyAction" class="action-row">
        <el-button
          v-if="canFreezeNow"
          type="danger"
          data-testid="termination-freeze-btn"
          @click="emit('freeze')"
        >
          冻结保留期
        </el-button>
        <el-button
          v-if="canUnfreezeNow"
          type="primary"
          data-testid="termination-unfreeze-btn"
          @click="emit('unfreeze')"
        >
          解冻并恢复保留期
        </el-button>
        <el-button
          v-if="canReviewNow"
          type="warning"
          data-testid="termination-review-appeal-btn"
          @click="emit('review-appeal')"
        >
          处理申诉
        </el-button>
      </div>
    </div>

    <template #footer>
      <el-button data-testid="termination-detail-close" @click="emit('update:modelValue', false)">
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
.head-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.subject {
  font-size: 16px;
  font-weight: 600;
}
.section-label {
  font-weight: 600;
  margin-bottom: 8px;
}
.timeline {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.timeline-item {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px;
}
.event-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
}
.event-type {
  font-weight: 600;
}
.event-time,
.event-meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.event-meta {
  margin-top: 4px;
}
.event-reason {
  margin-top: 4px;
  white-space: pre-wrap;
  word-break: break-word;
}
.action-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.state-hint {
  color: var(--el-text-color-secondary);
  text-align: center;
  padding: 24px 0;
}
.state-error {
  color: var(--el-color-danger);
  text-align: center;
  padding: 24px 0;
}
</style>
