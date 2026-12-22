<script setup lang="ts">
/**
 * 消息中心（M5-MSG-UI）：收件箱 / 发件箱两个页签 + 详情抽屉 + 发消息弹窗。
 *
 * - 每页 20 条游标分页；两个页签各自维护行、游标栈、页码、加载与失败状态；
 * - 加载失败保留旧行，挂「数据可能不是最新」横幅 + 重试失败页（TD-260 同款）；
 * - 打开未读收件箱且持 school.message.read 时自动已读；失败保留未读并在详情重试；
 * - 发件箱 DEAD 且持 school.message.send 可在详情二次确认后重发邮件，成功后就地更新投递；
 * - 发消息成功 → 提示、切到发件箱并刷新第 1 页。
 */
import type { MessageView } from "@campus-elf/api-client";
import { ApiError } from "@campus-elf/api-client";
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, onMounted, ref } from "vue";

import { messagesApi } from "../api";
import MessageDetailDrawer from "../components/MessageDetailDrawer.vue";
import SendMessageDialog from "../components/SendMessageDialog.vue";
import { reportError } from "../error-toast";
import {
  deliveryStatusLabel,
  deliveryStatusTagType,
  formatMessageDateTime,
  messageCounterpartLabel,
  messageErrorText,
  messageReadStatusLabel,
  messageSenderLabel,
  messageSubjectLabel,
} from "../message-logic";
import { useAuthStore } from "../stores/auth";

const PAGE_SIZE = 20;

type BoxKey = "inbox" | "sent";

interface BoxState {
  rows: MessageView[];
  nextCursor: string | null;
  cursorStack: (string | null)[];
  page: number;
  loading: boolean;
  loaded: boolean;
  lastLoadedAt: Date | null;
  failedPage: number | null;
}

function emptyBox(): BoxState {
  return {
    rows: [],
    nextCursor: null,
    cursorStack: [null],
    page: 0,
    loading: false,
    loaded: false,
    lastLoadedAt: null,
    failedPage: null,
  };
}

const auth = useAuthStore();
const permissions = computed(() => auth.user?.permissions ?? []);
const canSend = computed(() => permissions.value.includes("school.message.send"));
const canRead = computed(() => permissions.value.includes("school.message.read"));

const activeTab = ref<BoxKey>("inbox");
const inbox = ref<BoxState>(emptyBox());
const sent = ref<BoxState>(emptyBox());

function stateOf(tab: BoxKey): BoxState {
  return tab === "inbox" ? inbox.value : sent.value;
}

function boxLabel(tab: BoxKey): string {
  return tab === "inbox" ? "收件箱" : "发件箱";
}

function clockOf(at: Date): string {
  return [at.getHours(), at.getMinutes(), at.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

const activeState = computed(() => stateOf(activeTab.value));

const staleHint = computed<string | null>(() => {
  const state = activeState.value;
  if (state.failedPage === null) return null;
  const at = state.lastLoadedAt;
  return at ? `数据可能不是最新（上次成功 ${clockOf(at)}）` : "数据可能不是最新（尚未成功加载过）";
});

const emptyText = computed(() => {
  const state = activeState.value;
  if (state.failedPage === 0 && state.rows.length === 0) return "加载失败，请点击重试";
  return activeTab.value === "inbox" ? "暂无消息" : "暂无已发送消息";
});

const loadSeq: Record<BoxKey, number> = { inbox: 0, sent: 0 };

async function loadPage(tab: BoxKey, index: number): Promise<void> {
  const state = stateOf(tab);
  const seq = ++loadSeq[tab];
  state.loading = true;
  try {
    const cursor = state.cursorStack[index] ?? null;
    const data = await messagesApi.listSchoolMessages({
      box: tab,
      limit: PAGE_SIZE,
      cursor,
    });
    if (seq !== loadSeq[tab]) return;
    state.rows = data.messages;
    state.nextCursor = data.next_cursor;
    state.cursorStack = state.cursorStack.slice(0, index + 1);
    if (data.next_cursor) state.cursorStack[index + 1] = data.next_cursor;
    state.page = index;
    state.lastLoadedAt = new Date();
    state.failedPage = null;
    state.loaded = true;
  } catch (error) {
    if (seq !== loadSeq[tab]) return;
    state.failedPage = index;
    reportError(error, `${boxLabel(tab)}加载失败`);
  } finally {
    if (seq === loadSeq[tab]) state.loading = false;
  }
}

function switchTab(tab: string | number): void {
  const key: BoxKey = tab === "sent" ? "sent" : "inbox";
  activeTab.value = key;
  const state = stateOf(key);
  void loadPage(key, state.loaded ? state.page : 0);
}

function retryFailedPage(): void {
  const state = activeState.value;
  if (state.failedPage !== null) void loadPage(activeTab.value, state.failedPage);
}

// ---- 详情抽屉与已读 ----

const drawerVisible = ref(false);
const activeBox = ref<BoxKey>("inbox");
const activeMessageId = ref<string | null>(null);
const readError = ref<string | null>(null);
const markingIds = ref<Set<string>>(new Set());
const resending = ref(false);

const activeMessage = computed<MessageView | null>(() => {
  const id = activeMessageId.value;
  if (!id) return null;
  return stateOf(activeBox.value).rows.find((row) => row.id === id) ?? null;
});

const activeMarkingRead = computed(() => {
  const id = activeMessage.value?.id;
  return id ? markingIds.value.has(id) : false;
});

function replaceRow(tab: BoxKey, fresh: MessageView): void {
  const state = stateOf(tab);
  state.rows = state.rows.map((row) => (row.id === fresh.id ? fresh : row));
}

async function markRowRead(messageId: string): Promise<void> {
  if (!canRead.value || markingIds.value.has(messageId)) return;
  const next = new Set(markingIds.value);
  next.add(messageId);
  markingIds.value = next;
  if (activeMessageId.value === messageId) readError.value = null;
  try {
    const fresh = await messagesApi.markSchoolMessageRead(messageId);
    replaceRow("inbox", fresh);
  } catch (error) {
    if (activeBox.value === "inbox" && activeMessageId.value === messageId) {
      readError.value = messageErrorText(error, "标记已读失败，请重试");
    }
  } finally {
    const remaining = new Set(markingIds.value);
    remaining.delete(messageId);
    markingIds.value = remaining;
  }
}

function openRow(row: MessageView): void {
  activeBox.value = activeTab.value;
  activeMessageId.value = row.id;
  readError.value = null;
  drawerVisible.value = true;
  if (activeTab.value === "inbox" && row.read_at === null && canRead.value) {
    void markRowRead(row.id);
  }
}

function retryRead(): void {
  const message = activeMessage.value;
  if (message) void markRowRead(message.id);
}

function showActionError(error: unknown, fallback: string): void {
  if (error instanceof ApiError && error.status === 403) return;
  ElMessage.error(messageErrorText(error, fallback));
}

async function onResend(): Promise<void> {
  const message = activeMessage.value;
  const delivery = message?.delivery ?? null;
  if (activeBox.value !== "sent" || !message || !delivery || delivery.status !== "DEAD") return;
  if (!permissions.value.includes("school.message.send") || resending.value) return;
  try {
    await ElMessageBox.confirm("确认重新发送这封邮件？邮件会重新进入发送队列。", "重发邮件", {
      type: "warning",
      confirmButtonText: "重发",
      cancelButtonText: "取消",
    });
  } catch {
    return;
  }
  resending.value = true;
  try {
    const updated = await messagesApi.resendSchoolMessageDelivery(message.id, delivery.id);
    const current = stateOf("sent").rows.find((row) => row.id === message.id);
    if (current) {
      replaceRow("sent", { ...current, delivery: updated });
    }
    ElMessage.success("邮件已重新加入发送队列");
  } catch (error) {
    showActionError(error, "重发邮件失败，请稍后重试");
  } finally {
    resending.value = false;
  }
}

// ---- 发消息弹窗 ----

const sendDialogVisible = ref(false);

function openSendDialog(): void {
  drawerVisible.value = false;
  sendDialogVisible.value = true;
}

function onMessageSent(): void {
  ElMessage.success("消息已发送");
  loadSeq.sent += 1;
  sent.value = emptyBox();
  activeTab.value = "sent";
  void loadPage("sent", 0);
}

onMounted(() => {
  void loadPage("inbox", 0);
});
</script>

<template>
  <div class="page">
    <el-card>
      <template #header>
        <div class="card-head">
          <span>消息中心</span>
          <span class="hint">收件箱是发给我的消息；发件箱是我发出的消息与邮件投递状态。</span>
          <el-button
            v-if="canSend"
            type="primary"
            data-testid="message-send-open"
            @click="openSendDialog"
          >
            发送消息
          </el-button>
        </div>
      </template>

      <el-tabs :model-value="activeTab" data-testid="message-tabs" @tab-change="switchTab">
        <el-tab-pane label="收件箱" name="inbox" />
        <el-tab-pane label="发件箱" name="sent" />
      </el-tabs>

      <div class="toolbar">
        <el-button
          :data-testid="`message-reload-${activeTab}`"
          @click="loadPage(activeTab, stateOf(activeTab).page)"
        >
          刷新
        </el-button>
      </div>

      <el-alert
        v-if="staleHint"
        class="stale-alert"
        type="warning"
        :closable="false"
        show-icon
        data-testid="message-stale-alert"
      >
        <div class="stale-body">
          <span>{{ staleHint }}</span>
          <el-button size="small" data-testid="message-stale-retry" @click="retryFailedPage">
            重试
          </el-button>
        </div>
      </el-alert>

      <el-table
        v-if="activeTab === 'inbox'"
        v-loading="activeState.loading"
        :data="activeState.rows"
        data-testid="message-table"
        :empty-text="emptyText"
        @row-click="openRow"
      >
        <el-table-column label="状态" width="80">
          <template #default="{ row }">
            <el-tag
              size="small"
              :type="(row as MessageView).read_at ? 'success' : 'warning'"
              :data-testid="`message-read-status-${(row as MessageView).id}`"
            >
              {{ messageReadStatusLabel((row as MessageView).read_at) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="发送方" min-width="160">
          <template #default="{ row }">
            <span :data-testid="`message-sender-${(row as MessageView).id}`">
              {{ messageSenderLabel(row as MessageView) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="主题" min-width="240">
          <template #default="{ row }">
            <span>{{ messageSubjectLabel((row as MessageView).subject) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="时间" min-width="170">
          <template #default="{ row }">
            {{ formatMessageDateTime((row as MessageView).created_at) }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90">
          <template #default="{ row }">
            <el-button
              size="small"
              data-testid="message-open"
              @click.stop="openRow(row as MessageView)"
            >
              详情
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-table
        v-else
        v-loading="activeState.loading"
        :data="activeState.rows"
        data-testid="message-table"
        :empty-text="emptyText"
        @row-click="openRow"
      >
        <el-table-column label="收件人" min-width="160">
          <template #default="{ row }">
            <span :data-testid="`message-counterpart-${(row as MessageView).id}`">
              {{ messageCounterpartLabel(row as MessageView) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="主题" min-width="220">
          <template #default="{ row }">
            <span>{{ messageSubjectLabel((row as MessageView).subject) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="邮件状态" width="110">
          <template #default="{ row }">
            <el-tag
              v-if="(row as MessageView).delivery"
              size="small"
              :type="deliveryStatusTagType((row as MessageView).delivery?.status ?? '')"
              :data-testid="`message-delivery-${(row as MessageView).id}`"
            >
              {{ deliveryStatusLabel((row as MessageView).delivery?.status ?? "") }}
            </el-tag>
            <span v-else data-testid="message-delivery-none">—</span>
          </template>
        </el-table-column>
        <el-table-column label="时间" min-width="170">
          <template #default="{ row }">
            {{ formatMessageDateTime((row as MessageView).created_at) }}
          </template>
        </el-table-column>
        <el-table-column label="操作" width="90">
          <template #default="{ row }">
            <el-button
              size="small"
              data-testid="message-open"
              @click.stop="openRow(row as MessageView)"
            >
              详情
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pager">
        <el-button
          :data-testid="`message-prev-${activeTab}`"
          :disabled="activeState.page === 0"
          @click="loadPage(activeTab, activeState.page - 1)"
        >
          上一页
        </el-button>
        <span class="page-info" :data-testid="`message-page-info-${activeTab}`">
          第 {{ activeState.page + 1 }} 页
        </span>
        <el-button
          :data-testid="`message-next-${activeTab}`"
          :disabled="!activeState.nextCursor || activeState.loading"
          @click="loadPage(activeTab, activeState.page + 1)"
        >
          下一页
        </el-button>
      </div>
    </el-card>

    <MessageDetailDrawer
      v-model="drawerVisible"
      :message="activeMessage"
      :box="activeBox"
      :permissions="permissions"
      :marking-read="activeMarkingRead"
      :read-error="readError"
      :resending="resending"
      @retry-read="retryRead"
      @resend="onResend"
    />

    <SendMessageDialog v-model="sendDialogVisible" @sent="onMessageSent" />
  </div>
</template>

<style scoped>
.card-head {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.card-head .hint {
  flex: 1;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.toolbar {
  display: flex;
  justify-content: flex-end;
  margin-bottom: 12px;
}
.stale-alert {
  margin-bottom: 12px;
}
.stale-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 12px;
  margin-top: 16px;
}
.page-info {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
</style>
