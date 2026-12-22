<!-- C 端账号删除与保留期页（M5-DEL-UI）：查看本人进度、提交自助删除申请、保留期内提交一次申诉。 -->

<script setup lang="ts">
import type { MyTerminationView } from "@campus-elf/api-client";
import { showConfirmDialog, showToast } from "vant";
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import { useAuthStore } from "../stores/auth";
import { terminationApi } from "../termination-api";
import {
  appealableTermination,
  campusTerminationErrorText,
  campusTerminationEventLabel,
  campusTerminationInitiatorLabel,
  campusTerminationOutcomeText,
  campusTerminationStatusMeta,
  formatCampusTerminationDateTime,
  hasCampusTerminationAccess,
  hasCampusTerminationRequestPermission,
  newCampusTerminationIdempotencyKey,
  submitSelfGate,
  validateAppealReason,
  validateSelfTerminationReason,
} from "../termination-logic";

const PAGE_SIZE = 20;

const router = useRouter();
const auth = useAuthStore();
const permissions = computed(() => auth.user?.permissions ?? []);
const canAccess = computed(() => hasCampusTerminationAccess(permissions.value));
const canRequest = computed(() => hasCampusTerminationRequestPermission(permissions.value));
const canAppeal = computed(() => permissions.value.includes("campus.account_termination.appeal"));

const items = ref<MyTerminationView[]>([]);
const nextCursor = ref<string | null>(null);
const loading = ref(false);
const loadingMore = ref(false);
const loadError = ref<string | null>(null);
const loadMoreError = ref<string | null>(null);
let listSeq = 0;

const submitGate = computed(() => submitSelfGate(items.value, permissions.value));
const appealTarget = computed(() => appealableTermination(items.value, permissions.value));

const submitVisible = ref(false);
const submitReason = ref("");
const submitError = ref<string | null>(null);
const submitting = ref(false);
const submitKey = ref("");
const submitLength = computed(() => Array.from(submitReason.value.trim()).length);

const appealVisible = ref(false);
const appealReason = ref("");
const appealError = ref<string | null>(null);
const appealing = ref(false);
const appealKey = ref("");
const appealLength = computed(() => Array.from(appealReason.value.trim()).length);

async function loadPage(cursor: string | null, append: boolean): Promise<void> {
  if (!canAccess.value) return;
  const seq = ++listSeq;
  if (append) {
    loadingMore.value = true;
    loadMoreError.value = null;
  } else {
    loading.value = true;
    loadError.value = null;
  }
  try {
    const page = await terminationApi.getMyAccountTermination({
      limit: PAGE_SIZE,
      cursor: cursor ?? undefined,
    });
    if (seq !== listSeq) return;
    items.value = append ? items.value.concat(page.items) : page.items;
    nextCursor.value = page.next_cursor;
  } catch (error) {
    if (seq !== listSeq) return;
    const message = campusTerminationErrorText(error, "申请进度加载失败，请稍后重试");
    if (append) loadMoreError.value = message;
    else loadError.value = message;
  } finally {
    if (seq === listSeq) {
      if (append) loadingMore.value = false;
      else loading.value = false;
    }
  }
}

function reload(): void {
  void loadPage(null, false);
}

function loadMore(): void {
  if (!nextCursor.value || loadingMore.value) return;
  void loadPage(nextCursor.value, true);
}

function openSubmit(): void {
  if (!submitGate.value.allowed || !canRequest.value) return;
  submitReason.value = "";
  submitError.value = null;
  submitKey.value = newCampusTerminationIdempotencyKey();
  submitVisible.value = true;
}

async function onSubmitSelf(): Promise<void> {
  if (submitting.value) return;
  const reasonError = validateSelfTerminationReason(submitReason.value);
  if (reasonError) {
    submitError.value = reasonError;
    return;
  }
  const trimmed = submitReason.value.trim();
  try {
    await showConfirmDialog({
      title: "确认申请删除账号",
      message:
        "提交后需学校审批；审批通过后账号将强制退出登录并进入 5 天只读保留期，到期后删除或匿名化且不可恢复。",
      confirmButtonText: "确认提交",
      cancelButtonText: "再想想",
    });
  } catch {
    return;
  }
  submitting.value = true;
  submitError.value = null;
  try {
    await terminationApi.submitSelfAccountTermination(
      { reason: trimmed || undefined },
      submitKey.value,
    );
    submitVisible.value = false;
    showToast("申请已提交，等待学校审批");
    await loadPage(null, false);
  } catch (error) {
    submitError.value = campusTerminationErrorText(error, "提交失败，请稍后重试");
  } finally {
    submitting.value = false;
  }
}

function openAppeal(): void {
  if (!appealTarget.value) return;
  appealReason.value = "";
  appealError.value = null;
  appealKey.value = newCampusTerminationIdempotencyKey();
  appealVisible.value = true;
}

async function onSubmitAppeal(): Promise<void> {
  if (appealing.value) return;
  const reasonError = validateAppealReason(appealReason.value);
  if (reasonError) {
    appealError.value = reasonError;
    return;
  }
  appealing.value = true;
  appealError.value = null;
  try {
    await terminationApi.submitSelfAccountTerminationAppeal(
      { reason: appealReason.value.trim() },
      appealKey.value,
    );
    appealVisible.value = false;
    showToast("申诉已提交，等待学校复核");
    await loadPage(null, false);
  } catch (error) {
    appealError.value = campusTerminationErrorText(error, "申诉提交失败，请稍后重试");
  } finally {
    appealing.value = false;
  }
}

onMounted(() => {
  if (canAccess.value) reload();
});
</script>

<template>
  <div class="termination-page">
    <van-nav-bar title="账号删除与保留期" left-arrow @click-left="router.push({ name: 'home' })" />

    <div v-if="!canAccess" class="notice" data-testid="campus-termination-forbidden">
      当前账号无查看账号删除与保留期的权限
    </div>

    <template v-else>
      <div class="intro">
        <p>
          账号删除/撤权申请经学校审批通过后，账号会进入
          <strong>5 天只读保留期</strong
          >：期间可登录查看，但不能修改数据；保留期届满后账号数据将被删除或匿名化。
        </p>
        <p>如认为处理有误，可在保留期内提交一次申诉，等待学校复核；复核撤销后账号恢复启用。</p>
      </div>

      <div v-if="canRequest" class="submit-block">
        <van-button
          round
          block
          type="danger"
          :disabled="!submitGate.allowed"
          data-testid="campus-termination-submit-btn"
          @click="openSubmit"
        >
          申请删除账号
        </van-button>
        <div
          v-if="submitGate.hint"
          class="submit-hint"
          data-testid="campus-termination-submit-hint"
        >
          {{ submitGate.hint }}
        </div>
      </div>

      <div class="section-title">我的申请进度</div>

      <div v-if="loading" class="hint" data-testid="campus-termination-loading">加载中...</div>
      <div v-else-if="loadError" class="error" data-testid="campus-termination-error">
        <p>{{ loadError }}</p>
        <van-button round size="small" data-testid="campus-termination-retry" @click="reload">
          重试
        </van-button>
      </div>
      <div v-else-if="items.length === 0" class="hint" data-testid="campus-termination-empty">
        暂无账号删除/撤权申请
      </div>
      <div v-else class="list">
        <div
          v-for="item in items"
          :key="item.id"
          class="item-card"
          :data-testid="`campus-termination-item-${item.id}`"
        >
          <div class="card-top">
            <van-tag
              :type="campusTerminationStatusMeta(item.status).tone"
              :data-testid="`campus-termination-status-${item.id}`"
            >
              {{ campusTerminationStatusMeta(item.status).label }}
            </van-tag>
            <span class="time">{{ formatCampusTerminationDateTime(item.created_at) }}</span>
          </div>

          <div class="meta-row">
            发起方式：{{ campusTerminationInitiatorLabel(item.initiator_type) }}
          </div>
          <div
            v-if="item.retention_start_at || item.retention_end_at"
            class="meta-row"
            :data-testid="`campus-termination-retention-${item.id}`"
          >
            保留期：{{ formatCampusTerminationDateTime(item.retention_start_at) }} 至
            {{ formatCampusTerminationDateTime(item.retention_end_at) }}
          </div>
          <div
            v-if="item.freeze_started_at"
            class="meta-row"
            :data-testid="`campus-termination-freeze-${item.id}`"
          >
            冻结时间：{{ formatCampusTerminationDateTime(item.freeze_started_at) }}
          </div>
          <div
            v-if="item.appeal_submitted_at"
            class="meta-row"
            :data-testid="`campus-termination-appeal-at-${item.id}`"
          >
            申诉提交时间：{{ formatCampusTerminationDateTime(item.appeal_submitted_at) }}
          </div>

          <div
            v-if="campusTerminationOutcomeText(item)"
            class="outcome"
            :data-testid="`campus-termination-outcome-${item.id}`"
          >
            {{ campusTerminationOutcomeText(item) }}
          </div>

          <ul
            v-if="item.events.length"
            class="events"
            :data-testid="`campus-termination-events-${item.id}`"
          >
            <li v-for="(event, index) in item.events" :key="`${event.event_type}-${index}`">
              <span>{{ campusTerminationEventLabel(event.event_type) }}</span>
              <span class="event-time">{{
                formatCampusTerminationDateTime(event.created_at)
              }}</span>
            </li>
          </ul>

          <div v-if="canAppeal && appealTarget?.id === item.id" class="appeal-action">
            <van-button
              round
              block
              plain
              type="primary"
              data-testid="campus-termination-appeal-btn"
              @click="openAppeal"
            >
              提交申诉
            </van-button>
          </div>
        </div>

        <div
          v-if="loadMoreError"
          class="more-error"
          data-testid="campus-termination-load-more-error"
        >
          <p>{{ loadMoreError }}</p>
          <van-button
            round
            size="small"
            :loading="loadingMore"
            data-testid="campus-termination-load-more-retry"
            @click="loadMore"
          >
            重试
          </van-button>
        </div>
        <div v-else-if="nextCursor" class="more">
          <van-button
            round
            block
            plain
            :loading="loadingMore"
            data-testid="campus-termination-load-more"
            @click="loadMore"
          >
            加载更多
          </van-button>
        </div>
      </div>
    </template>

    <van-popup
      v-model:show="submitVisible"
      position="bottom"
      round
      class="form-popup"
      data-testid="campus-termination-submit-popup"
    >
      <div class="popup-body">
        <div class="popup-head">
          <span class="popup-title">申请删除账号</span>
          <button
            type="button"
            class="popup-close"
            data-testid="campus-termination-submit-close"
            @click="submitVisible = false"
          >
            关闭
          </button>
        </div>
        <p class="popup-hint">
          提交后由学校审批；审批通过后账号强制退出并进入 5 天只读保留期。理由可选，最多 500 字。
        </p>
        <van-field
          v-model="submitReason"
          type="textarea"
          rows="4"
          placeholder="可填写申请理由（选填，最多 500 字）"
          data-testid="campus-termination-submit-reason"
        />
        <div class="counter" data-testid="campus-termination-submit-counter">
          {{ submitLength }}/500
        </div>
        <div v-if="submitError" class="popup-error" data-testid="campus-termination-submit-error">
          {{ submitError }}
        </div>
        <van-button
          round
          block
          type="danger"
          :loading="submitting"
          data-testid="campus-termination-submit-confirm"
          @click="onSubmitSelf"
        >
          确认提交
        </van-button>
      </div>
    </van-popup>

    <van-popup
      v-model:show="appealVisible"
      position="bottom"
      round
      class="form-popup"
      data-testid="campus-termination-appeal-popup"
    >
      <div class="popup-body">
        <div class="popup-head">
          <span class="popup-title">提交申诉</span>
          <button
            type="button"
            class="popup-close"
            data-testid="campus-termination-appeal-close"
            @click="appealVisible = false"
          >
            关闭
          </button>
        </div>
        <p class="popup-hint">
          请说明认为处理有误的原因，学校会人工复核；申诉理由必填，最多 500 字。
        </p>
        <van-field
          v-model="appealReason"
          type="textarea"
          rows="4"
          placeholder="请填写申诉理由（必填，1–500 字）"
          data-testid="campus-termination-appeal-reason"
        />
        <div class="counter" data-testid="campus-termination-appeal-counter">
          {{ appealLength }}/500
        </div>
        <div v-if="appealError" class="popup-error" data-testid="campus-termination-appeal-error">
          {{ appealError }}
        </div>
        <van-button
          round
          block
          type="primary"
          :loading="appealing"
          data-testid="campus-termination-appeal-confirm"
          @click="onSubmitAppeal"
        >
          提交申诉
        </van-button>
      </div>
    </van-popup>
  </div>
</template>

<style scoped>
.termination-page {
  padding-bottom: 32px;
}
.notice {
  margin: 16px;
  padding: 12px;
  border-radius: 8px;
  background: #fff7e6;
  color: #ad6800;
  font-size: 13px;
  line-height: 1.5;
  text-align: center;
}
.intro {
  margin: 12px;
  padding: 12px;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  font-size: 13px;
  line-height: 1.6;
  color: #323233;
}
.intro p {
  margin: 0 0 6px;
}
.intro p:last-child {
  margin-bottom: 0;
}
.submit-block {
  padding: 4px 12px 8px;
}
.submit-hint {
  margin-top: 8px;
  text-align: center;
  font-size: 12px;
  color: #969799;
}
.section-title {
  padding: 10px 16px 6px;
  font-size: 14px;
  font-weight: 600;
  color: #323233;
}
.hint {
  text-align: center;
  color: #969799;
  padding: 24px 16px;
  font-size: 14px;
}
.error,
.more-error {
  text-align: center;
  color: #ee0a24;
  padding: 20px 16px;
  font-size: 14px;
}
.list {
  padding: 0 12px;
}
.item-card {
  background: #fff;
  border-radius: 10px;
  padding: 12px;
  margin-bottom: 10px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
}
.card-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.time {
  font-size: 12px;
  color: #969799;
  white-space: nowrap;
}
.meta-row {
  font-size: 13px;
  color: #646566;
  line-height: 1.6;
  word-break: break-word;
}
.outcome {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: #f7f8fa;
  font-size: 13px;
  line-height: 1.5;
  color: #323233;
  word-break: break-word;
}
.events {
  list-style: none;
  padding: 8px 0 0;
  margin: 8px 0 0;
  border-top: 1px solid #f2f3f5;
  font-size: 12px;
  color: #646566;
}
.events li {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 0;
}
.event-time {
  color: #969799;
  white-space: nowrap;
}
.appeal-action {
  margin-top: 10px;
}
.more {
  padding: 8px 4px 0;
}
.form-popup {
  max-height: 85vh;
  overflow-y: auto;
}
.popup-body {
  padding: 16px 16px 24px;
}
.popup-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}
.popup-title {
  font-size: 15px;
  font-weight: 600;
  color: #323233;
}
.popup-close {
  border: none;
  background: transparent;
  color: #1989fa;
  font-size: 14px;
  cursor: pointer;
}
.popup-hint {
  margin: 0 0 10px;
  font-size: 12px;
  line-height: 1.5;
  color: #969799;
}
.counter {
  text-align: right;
  font-size: 12px;
  color: #969799;
  padding: 4px 4px 8px;
}
.popup-error {
  color: #ee0a24;
  font-size: 13px;
  padding: 0 0 10px;
  line-height: 1.5;
}
</style>
