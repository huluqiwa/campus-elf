<!-- C 端消息中心（M5-MSG-UI）：只读收件箱 + 加载更多 + 底部详情弹窗。 -->

<script setup lang="ts">
import type { MessageView } from "@campus-elf/api-client";
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import { messageApi } from "../message-api";
import {
  campusMessageErrorText,
  campusMessageSenderLabel,
  campusMessageSubjectLabel,
  campusMessageSummary,
  formatCampusMessageDateTime,
} from "../message-logic";
import { useAuthStore } from "../stores/auth";

const PAGE_SIZE = 20;

const router = useRouter();
const auth = useAuthStore();
const canView = computed(() => auth.user?.permissions?.includes("campus.message.view") ?? false);

const items = ref<MessageView[]>([]);
const nextCursor = ref<string | null>(null);
const loading = ref(false);
const loadingMore = ref(false);
const loadError = ref<string | null>(null);
const loadMoreError = ref<string | null>(null);

const detailVisible = ref(false);
const activeMessage = ref<MessageView | null>(null);

async function loadPage(cursor: string | null, append: boolean): Promise<void> {
  if (!canView.value) return;
  if (append) {
    loadingMore.value = true;
    loadMoreError.value = null;
  } else {
    loading.value = true;
    loadError.value = null;
  }
  try {
    const page = await messageApi.listCampusMessages({
      limit: PAGE_SIZE,
      cursor,
    });
    items.value = append ? items.value.concat(page.messages) : page.messages;
    nextCursor.value = page.next_cursor;
  } catch (error) {
    const message = campusMessageErrorText(error, "消息加载失败，请稍后重试");
    if (append) {
      loadMoreError.value = message;
    } else {
      loadError.value = message;
    }
  } finally {
    if (append) {
      loadingMore.value = false;
    } else {
      loading.value = false;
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

function openDetail(message: MessageView): void {
  activeMessage.value = message;
  detailVisible.value = true;
}

onMounted(() => {
  if (canView.value) reload();
});
</script>

<template>
  <div class="messages-page">
    <van-nav-bar title="消息中心" left-arrow @click-left="router.push({ name: 'home' })" />

    <div v-if="!canView" class="notice" data-testid="campus-messages-forbidden">
      当前账号无查看消息权限
    </div>

    <template v-else>
      <div v-if="loading" class="hint" data-testid="campus-messages-loading">加载中...</div>
      <div v-else-if="loadError" class="error" data-testid="campus-messages-error">
        <p>{{ loadError }}</p>
        <van-button round size="small" data-testid="campus-messages-retry" @click="reload">
          重试
        </van-button>
      </div>
      <div v-else-if="items.length === 0" class="hint" data-testid="campus-messages-empty">
        暂无消息
      </div>
      <div v-else class="list">
        <div
          v-for="item in items"
          :key="item.id"
          class="message-card"
          :data-testid="`campus-message-item-${item.id}`"
          @click="openDetail(item)"
        >
          <div class="card-top">
            <span class="sender" :data-testid="`campus-message-sender-${item.id}`">
              {{ campusMessageSenderLabel(item) }}
            </span>
            <span class="time">{{ formatCampusMessageDateTime(item.created_at) }}</span>
          </div>
          <div class="subject" :data-testid="`campus-message-subject-${item.id}`">
            {{ campusMessageSubjectLabel(item.subject) }}
          </div>
          <div class="summary">{{ campusMessageSummary(item.content) }}</div>
        </div>

        <div v-if="loadMoreError" class="more-error" data-testid="campus-messages-load-more-error">
          <p>{{ loadMoreError }}</p>
          <van-button
            round
            size="small"
            :loading="loadingMore"
            data-testid="campus-messages-load-more-retry"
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
            data-testid="campus-messages-load-more"
            @click="loadMore"
          >
            加载更多
          </van-button>
        </div>
      </div>
    </template>

    <van-popup
      v-model:show="detailVisible"
      position="bottom"
      round
      class="detail-popup"
      data-testid="campus-message-detail"
    >
      <div v-if="activeMessage" class="detail-body">
        <div class="detail-head">
          <span class="detail-title">消息详情</span>
          <button
            type="button"
            class="detail-close"
            data-testid="campus-message-detail-close"
            @click="detailVisible = false"
          >
            关闭
          </button>
        </div>
        <div class="detail-subject" data-testid="campus-message-detail-subject">
          {{ campusMessageSubjectLabel(activeMessage.subject) }}
        </div>
        <div class="detail-meta">
          <span data-testid="campus-message-detail-sender">
            {{ campusMessageSenderLabel(activeMessage) }}
          </span>
          <span data-testid="campus-message-detail-time">
            {{ formatCampusMessageDateTime(activeMessage.created_at) }}
          </span>
        </div>
        <div class="detail-content" data-testid="campus-message-detail-content">
          {{ activeMessage.content }}
        </div>
      </div>
    </van-popup>
  </div>
</template>

<style scoped>
.messages-page {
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
.hint {
  text-align: center;
  color: #969799;
  padding: 32px 16px;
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
  padding: 12px 12px 0;
}
.message-card {
  background: #fff;
  border-radius: 10px;
  padding: 12px;
  margin-bottom: 10px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
  cursor: pointer;
}
.card-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.sender {
  font-size: 13px;
  color: #1989fa;
  font-weight: 500;
}
.time {
  font-size: 12px;
  color: #969799;
  white-space: nowrap;
}
.subject {
  margin-top: 6px;
  font-size: 15px;
  font-weight: 600;
  color: #323233;
  word-break: break-word;
}
.summary {
  margin-top: 6px;
  font-size: 13px;
  color: #646566;
  line-height: 1.5;
  word-break: break-word;
}
.more {
  padding: 8px 4px 0;
}
.detail-popup {
  max-height: 80vh;
  overflow-y: auto;
}
.detail-body {
  padding: 16px 16px 24px;
}
.detail-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}
.detail-title {
  font-size: 15px;
  font-weight: 600;
  color: #323233;
}
.detail-close {
  border: none;
  background: transparent;
  color: #1989fa;
  font-size: 14px;
  cursor: pointer;
}
.detail-subject {
  font-size: 17px;
  font-weight: 600;
  color: #323233;
  word-break: break-word;
}
.detail-meta {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin: 8px 0 14px;
  font-size: 12px;
  color: #969799;
}
.detail-content {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 14px;
  line-height: 1.7;
  color: #323233;
  background: #f7f8fa;
  border-radius: 8px;
  padding: 12px;
}
</style>
