<!-- C 端请假列表（M5-LEAVE-04）：本人请假游标分页 + 新建入口 + 阻塞提示。 -->

<script setup lang="ts">
import type { LeaveFormContext, LeaveView } from "@campus-elf/api-client";
import { showToast } from "vant";
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";

import { leaveApi } from "../leave-api";
import {
  leaveBlockersText,
  leaveDateRangeText,
  leaveErrorText,
  leaveReasonSummary,
  leaveStatusLabel,
} from "../leave-logic";
import { useAuthStore } from "../stores/auth";

const router = useRouter();
const auth = useAuthStore();

const canCreate = computed(() => auth.user?.permissions?.includes("campus.leave.create") ?? false);

const items = ref<LeaveView[]>([]);
const nextCursor = ref<string | null>(null);
const loading = ref(true);
const loadingMore = ref(false);
const loadError = ref<string | null>(null);
const context = ref<LeaveFormContext | null>(null);
const contextError = ref<string | null>(null);

const blockerText = computed(() =>
  context.value ? leaveBlockersText(context.value.blockers) : null,
);

async function loadPage(cursor: string | null, append: boolean): Promise<void> {
  try {
    const page = await leaveApi.listLeaves({
      limit: 20,
      ...(cursor ? { cursor } : {}),
    });
    items.value = append ? items.value.concat(page.items) : page.items;
    nextCursor.value = page.next_cursor;
    loadError.value = null;
  } catch (error) {
    const message = leaveErrorText(error, "请假列表加载失败，请稍后重试");
    if (append) {
      showToast(message);
    } else {
      loadError.value = message;
    }
  }
}

async function loadContext(): Promise<void> {
  try {
    context.value = await leaveApi.getFormContext();
    contextError.value = null;
  } catch (error) {
    contextError.value = leaveErrorText(error, "请假信息加载失败");
  }
}

async function reload(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  await Promise.all([loadPage(null, false), loadContext()]);
  loading.value = false;
}

async function loadMore(): Promise<void> {
  if (!nextCursor.value || loadingMore.value) return;
  loadingMore.value = true;
  await loadPage(nextCursor.value, true);
  loadingMore.value = false;
}

function goNew(): void {
  if (blockerText.value) {
    showToast(blockerText.value);
    return;
  }
  void router.push({ name: "leave-new" });
}

onMounted(() => {
  void reload();
});
</script>

<template>
  <div class="leaves-page">
    <van-nav-bar title="我的请假" left-arrow @click-left="router.push({ name: 'home' })" />

    <div v-if="contextError" class="notice" data-testid="leave-context-error">
      {{ contextError }}
      <span class="retry-link" @click="loadContext">重试</span>
    </div>
    <div v-if="blockerText" class="notice" data-testid="leave-blockers">{{ blockerText }}</div>

    <div v-if="canCreate" class="actions-top">
      <van-button
        round
        block
        type="primary"
        data-testid="leave-new"
        :disabled="Boolean(blockerText)"
        @click="goNew"
      >
        新建请假
      </van-button>
    </div>

    <div v-if="loading" class="hint" data-testid="leave-loading">加载中...</div>
    <div v-else-if="loadError" class="error" data-testid="leave-list-error">
      <p>{{ loadError }}</p>
      <van-button round size="small" data-testid="leave-list-retry" @click="reload">
        重试
      </van-button>
    </div>
    <div v-else-if="items.length === 0" class="hint" data-testid="leave-empty">暂无请假记录</div>
    <van-cell-group v-else inset style="margin-top: 12px">
      <van-cell
        v-for="item in items"
        :key="item.id"
        :title="leaveDateRangeText(item)"
        :label="leaveReasonSummary(item.reason)"
        is-link
        :data-testid="`leave-item-${item.id}`"
        @click="router.push({ name: 'leave-detail', params: { id: item.id } })"
      >
        <template #value>
          <span
            class="status"
            :class="`status-${item.status.toLowerCase()}`"
            :data-testid="`leave-status-${item.id}`"
          >
            {{ leaveStatusLabel(item.status) }}
          </span>
        </template>
      </van-cell>
    </van-cell-group>

    <div v-if="nextCursor && !loading && !loadError" class="more">
      <van-button
        round
        block
        plain
        :loading="loadingMore"
        data-testid="leave-load-more"
        @click="loadMore"
      >
        加载更多
      </van-button>
    </div>
  </div>
</template>

<style scoped>
.leaves-page {
  padding-bottom: 32px;
}
.actions-top {
  padding: 12px 16px 0;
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
.hint {
  text-align: center;
  color: #969799;
  padding: 32px 16px;
  font-size: 14px;
}
.error {
  text-align: center;
  color: #ee0a24;
  padding: 24px 16px;
  font-size: 14px;
}
.retry-link {
  color: #1989fa;
  margin-left: 6px;
}
.status {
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
.more {
  padding: 16px;
}
</style>
