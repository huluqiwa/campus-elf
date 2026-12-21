<script setup lang="ts">
/**
 * 审批超时配置（M5-APV-05B）：三类审批的提醒/升级小时阈值列表 + 弹窗修改。
 *
 * - 路由与菜单按 `school.approval.config` 显示；后端 GET/PUT 的 403 + 拒绝审计是最终边界；
 * - 前端预检：1–720 整数、升级必须晚于提醒、理由去空白非空且 ≤200 字；
 * - 保存失败以服务端 message 为主、错误码/403 兜底，失败时不关闭弹窗、不改本地行。
 */
import type { ApprovalTypeConfigView } from "@campus-elf/api-client";
import { ElMessage } from "element-plus";
import { computed, onMounted, reactive, ref } from "vue";

import { approvalsApi } from "../api";
import { reportError } from "../error-toast";
import {
  approvalConfigErrorMessage,
  approvalTimeoutConfigErrors,
  type TimeoutConfigErrors,
} from "../approval-logic";

const configs = ref<ApprovalTypeConfigView[]>([]);
const loading = ref(false);
const loadFailed = ref(false);

const dialogVisible = ref(false);
const editingCode = ref<string | null>(null);
const editingName = ref("");
const remindHours = ref<number | undefined>(undefined);
const escalateHours = ref<number | undefined>(undefined);
const reason = ref("");
const fieldErrors = reactive<TimeoutConfigErrors>({});
const saveError = ref<string | null>(null);
const saving = ref(false);

const dialogTitle = computed(() =>
  editingName.value ? `修改超时配置 · ${editingName.value}` : "修改超时配置",
);

async function loadConfigs(): Promise<void> {
  loading.value = true;
  loadFailed.value = false;
  try {
    configs.value = await approvalsApi.listApprovalTypeConfigs();
  } catch (error) {
    loadFailed.value = true;
    reportError(error, "审批超时配置加载失败");
  } finally {
    loading.value = false;
  }
}

function clearErrors(): void {
  fieldErrors.remind_after_hours = undefined;
  fieldErrors.escalate_after_hours = undefined;
  fieldErrors.reason = undefined;
  saveError.value = null;
}

function openEdit(row: ApprovalTypeConfigView): void {
  editingCode.value = row.code;
  editingName.value = row.name;
  remindHours.value = row.remind_after_hours;
  escalateHours.value = row.escalate_after_hours;
  reason.value = "";
  clearErrors();
  dialogVisible.value = true;
}

function validate(): boolean {
  clearErrors();
  const errors = approvalTimeoutConfigErrors({
    remind_after_hours: remindHours.value ?? null,
    escalate_after_hours: escalateHours.value ?? null,
    reason: reason.value,
  });
  fieldErrors.remind_after_hours = errors.remind_after_hours;
  fieldErrors.escalate_after_hours = errors.escalate_after_hours;
  fieldErrors.reason = errors.reason;
  return Object.keys(errors).length === 0;
}

async function onSave(): Promise<void> {
  const code = editingCode.value;
  if (!code) return;
  if (!validate()) return;
  saving.value = true;
  try {
    const updated = await approvalsApi.updateApprovalTypeConfig(code, {
      remind_after_hours: remindHours.value as number,
      escalate_after_hours: escalateHours.value as number,
      reason: reason.value.trim(),
    });
    configs.value = configs.value.map((item) => (item.code === code ? updated : item));
    dialogVisible.value = false;
    ElMessage.success("超时配置已更新");
  } catch (error) {
    saveError.value = approvalConfigErrorMessage(error, "保存超时配置失败");
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  void loadConfigs();
});
</script>

<template>
  <div class="page">
    <el-card>
      <template #header>
        <div class="card-head">
          <span>审批超时配置</span>
          <span class="hint">超过提醒/升级小时数后系统只发催办/升级通知，不会自动过期审批单。</span>
        </div>
      </template>

      <div class="toolbar">
        <el-button data-testid="approval-type-reload" @click="loadConfigs">刷新</el-button>
      </div>

      <el-alert
        v-if="loadFailed"
        class="load-alert"
        type="warning"
        :closable="false"
        show-icon
        data-testid="approval-type-load-failed"
      >
        <div class="load-body">
          <span>审批超时配置加载失败</span>
          <el-button size="small" @click="loadConfigs">重试</el-button>
        </div>
      </el-alert>

      <el-table
        v-loading="loading"
        :data="configs"
        data-testid="approval-type-table"
        empty-text="暂无审批类型配置"
      >
        <el-table-column label="审批类型" min-width="200">
          <template #default="{ row }">
            <span :data-testid="`approval-type-row-${row.code}`">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="提醒小时" width="120">
          <template #default="{ row }">{{ row.remind_after_hours }} 小时</template>
        </el-table-column>
        <el-table-column label="升级小时" width="120">
          <template #default="{ row }">{{ row.escalate_after_hours }} 小时</template>
        </el-table-column>
        <el-table-column label="启用状态" width="120">
          <template #default="{ row }">
            <el-tag size="small" :type="row.enabled ? 'success' : 'info'">
              {{ row.enabled ? "启用中" : "已停用" }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="100">
          <template #default="{ row }">
            <el-button
              size="small"
              :data-testid="`approval-type-edit-${row.code}`"
              @click="openEdit(row as ApprovalTypeConfigView)"
            >
              修改
            </el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogTitle"
      width="480px"
      data-testid="approval-type-dialog"
    >
      <div class="form">
        <div class="field">
          <label>提醒小时（1–720）</label>
          <el-input-number
            v-model="remindHours"
            :min="1"
            :max="720"
            :step="1"
            :precision="0"
            step-strictly
            data-testid="approval-type-remind-input"
          />
          <p
            v-if="fieldErrors.remind_after_hours"
            class="field-error"
            data-testid="approval-type-remind-error"
          >
            {{ fieldErrors.remind_after_hours }}
          </p>
        </div>
        <div class="field">
          <label>升级小时（1–720，必须晚于提醒）</label>
          <el-input-number
            v-model="escalateHours"
            :min="1"
            :max="720"
            :step="1"
            :precision="0"
            step-strictly
            data-testid="approval-type-escalate-input"
          />
          <p
            v-if="fieldErrors.escalate_after_hours"
            class="field-error"
            data-testid="approval-type-escalate-error"
          >
            {{ fieldErrors.escalate_after_hours }}
          </p>
        </div>
        <div class="field">
          <label>修改理由（必填，最长 200 字）</label>
          <el-input
            v-model="reason"
            type="textarea"
            :rows="3"
            placeholder="请填写修改原因（写入审计）"
            data-testid="approval-type-reason-input"
          />
          <p v-if="fieldErrors.reason" class="field-error" data-testid="approval-type-reason-error">
            {{ fieldErrors.reason }}
          </p>
        </div>
        <el-alert
          v-if="saveError"
          type="error"
          :closable="false"
          show-icon
          data-testid="approval-type-save-error"
        >
          {{ saveError }}
        </el-alert>
      </div>
      <template #footer>
        <el-button data-testid="approval-type-cancel" @click="dialogVisible = false">
          取消
        </el-button>
        <el-button
          type="primary"
          :loading="saving"
          data-testid="approval-type-save"
          @click="onSave"
        >
          保存
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.card-head {
  display: flex;
  align-items: baseline;
  gap: 12px;
}

.card-head .hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.toolbar {
  margin-bottom: 12px;
}

.load-alert {
  margin-bottom: 12px;
}

.load-body {
  display: flex;
  align-items: center;
  gap: 12px;
}

.form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
}

.field-error {
  margin: 0;
  color: var(--el-color-danger);
  font-size: 12px;
}
</style>
