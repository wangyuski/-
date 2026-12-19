<script setup lang="ts">
import { computed, ref } from 'vue'
import { apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import type {
  ImportCommitResult,
  RosterImportReport,
  RosterPreviewResponse,
} from '../types'

type WizardStep = 1 | 2 | 3 | 4

const step = ref<WizardStep>(1)
const selectedFile = ref<File | null>(null)
const uploading = ref(false)
const committing = ref(false)
const errorMessage = ref('')

const batchId = ref<string | null>(null)
const report = ref<RosterImportReport | null>(null)

const importMode = ref<'update' | 'replace'>('update')
const includeTestRows = ref(false)
const replaceConfirmOpen = ref(false)

const commitResult = ref<ImportCommitResult | null>(null)

const hasBlockingErrors = computed(() => (report.value?.blocking.length ?? 0) > 0)

const willDisableCount = computed(() => {
  if (!report.value) return 0
  if (includeTestRows.value) {
    return (
      report.value.summary.will_disable_on_replace_include_test ??
      report.value.summary.will_disable_on_replace ??
      report.value.will_disable_on_replace ??
      0
    )
  }
  return (
    report.value.summary.will_disable_on_replace ??
    report.value.will_disable_on_replace ??
    0
  )
})

const boardValueEntries = computed(() => {
  if (!report.value || !report.value.board_values) return []
  return Object.entries(report.value.board_values)
})

function onFileChange(event: Event): void {
  errorMessage.value = ''
  const target = event.target as HTMLInputElement
  const file = target.files?.[0] ?? null
  selectedFile.value = file
}

async function handleUploadPrecheck(): Promise<void> {
  errorMessage.value = ''
  if (!selectedFile.value) {
    errorMessage.value = '请先选择一个花名册 .xlsx 文件'
    return
  }

  const formData = new FormData()
  formData.append('file', selectedFile.value)

  uploading.value = true
  try {
    const res = await apiPost<RosterPreviewResponse>('/api/admin/imports/roster', formData)
    batchId.value = res.id
    report.value = res.report
    importMode.value = 'update'
    includeTestRows.value = false
    commitResult.value = null
    step.value = 2
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '上传预检失败，请检查文件格式')
  } finally {
    uploading.value = false
  }
}

function goToStep3(): void {
  if (hasBlockingErrors.value) {
    return
  }
  errorMessage.value = ''
  step.value = 3
}

function handleClickCommit(): void {
  if (hasBlockingErrors.value || !batchId.value) return
  if (importMode.value === 'replace') {
    replaceConfirmOpen.value = true
    return
  }
  void executeCommit()
}

async function executeCommit(): Promise<void> {
  if (!batchId.value) return
  replaceConfirmOpen.value = false
  errorMessage.value = ''
  committing.value = true
  try {
    const res = await apiPost<ImportCommitResult>(`/api/admin/imports/${batchId.value}/commit`, {
      mode: importMode.value,
      include_test_rows: includeTestRows.value,
    })
    commitResult.value = res
    step.value = 4
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '提交导入失败，请稍后重试')
  } finally {
    committing.value = false
  }
}

function resetWizard(): void {
  step.value = 1
  selectedFile.value = null
  batchId.value = null
  report.value = null
  commitResult.value = null
  importMode.value = 'update'
  includeTestRows.value = false
  replaceConfirmOpen.value = false
  errorMessage.value = ''
}

function issueCodeLabel(code: string): string {
  const map: Record<string, string> = {
    HEADER_MISSING: '缺少表头列',
    PHONE_INVALID: '手机号格式错误',
    PHONE_DUPLICATE: '手机号重复',
    REQUIRED_EMPTY: '必填项为空',
    STATUS_UNKNOWN: '状态值无法识别',
    NO_PHONE: '无手机号',
    TEST_ROW: '疑似测试账号',
    BOARD_UNKNOWN: '板型无法识别',
  }
  return map[code] ?? code
}
</script>

<template>
  <div>
    <!-- Stepper -->
    <div class="wizard-steps" data-testid="roster-wizard-steps">
      <div class="wizard-step" :class="{ 'is-active': step === 1, 'is-done': step > 1 }">
        <span class="wizard-step-num">1</span>
        <span>上传花名册</span>
      </div>
      <div class="wizard-step-sep" />
      <div class="wizard-step" :class="{ 'is-active': step === 2, 'is-done': step > 2 }">
        <span class="wizard-step-num">2</span>
        <span>查看预检报告</span>
      </div>
      <div class="wizard-step-sep" />
      <div class="wizard-step" :class="{ 'is-active': step === 3, 'is-done': step > 3 }">
        <span class="wizard-step-num">3</span>
        <span>选择导入方式</span>
      </div>
      <div class="wizard-step-sep" />
      <div class="wizard-step" :class="{ 'is-active': step === 4 }">
        <span class="wizard-step-num">4</span>
        <span>完成导入</span>
      </div>
    </div>

    <div v-if="errorMessage" class="alert alert-error" role="alert" data-testid="import-error-alert">
      {{ errorMessage }}
    </div>

    <!-- Step 1: Upload -->
    <div v-if="step === 1" class="card" data-testid="wizard-step-1">
      <h3 class="card-title">第 1 步：上传花名册 Excel 文件</h3>
      <p class="section-desc">
        请上传包含工作表「教练花名册」的 .xlsx 文件（第 1 行为表头，大小不超过 10 MB）。系统不会读取、存储或记录身份证号列。
      </p>

      <div class="form-field" style="margin-top: 20px; max-width: 520px">
        <label class="form-label" for="roster-file-input">选择花名册文件 (.xlsx)</label>
        <input
          id="roster-file-input"
          type="file"
          accept=".xlsx"
          class="input"
          style="padding-top: 5px"
          data-testid="roster-file-input"
          :disabled="uploading"
          @change="onFileChange"
        />
        <span v-if="selectedFile" class="form-hint">
          已选择：{{ selectedFile.name }}（{{ (selectedFile.size / 1024).toFixed(1) }} KB）
        </span>
      </div>

      <div class="toolbar-actions" style="margin-top: 20px">
        <button
          type="button"
          class="btn btn-primary"
          :disabled="uploading || !selectedFile"
          data-testid="roster-upload-btn"
          @click="handleUploadPrecheck"
        >
          {{ uploading ? '上传预检中…' : '上传并预检' }}
        </button>
        <RouterLink to="/coaches" class="btn">返回教练名单</RouterLink>
      </div>
    </div>

    <!-- Step 2: Precheck Report -->
    <div v-else-if="step === 2 && report" data-testid="wizard-step-2">
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">第 2 步：花名册预检报告</h3>
            <p class="section-desc">
              文件：{{ selectedFile?.name || '花名册.xlsx' }}
            </p>
          </div>
          <div class="toolbar-actions">
            <button type="button" class="btn" @click="resetWizard">
              重新上传
            </button>
            <button
              type="button"
              class="btn btn-primary"
              :disabled="hasBlockingErrors"
              data-testid="wizard-next-step3-btn"
              @click="goToStep3"
            >
              下一步：选择导入方式
            </button>
          </div>
        </div>

        <div class="stats-grid">
          <div class="stat-card">
            <div class="stat-label">解析总行数</div>
            <div class="stat-value">{{ report.total }}</div>
          </div>
          <div class="stat-card" :class="hasBlockingErrors ? 'is-danger' : 'is-success'">
            <div class="stat-label">预计可导入行数</div>
            <div class="stat-value">{{ report.summary.importable ?? 0 }}</div>
          </div>
          <div class="stat-card" :class="{ 'is-danger': hasBlockingErrors }">
            <div class="stat-label">阻断错误</div>
            <div class="stat-value" data-testid="blocking-count">{{ report.blocking.length }}</div>
          </div>
          <div class="stat-card" :class="{ 'is-warning': report.warnings.length > 0 }">
            <div class="stat-label">警告提示</div>
            <div class="stat-value" data-testid="warning-count">{{ report.warnings.length }}</div>
          </div>
        </div>

        <!-- Blocking Errors -->
        <div
          v-if="hasBlockingErrors"
          class="alert alert-error"
          role="alert"
          data-testid="blocking-errors-banner"
        >
          <strong>无法提交导入：</strong>预检发现 {{ report.blocking.length }} 条阻断错误，请修正 Excel
          文件后重新上传预检。
        </div>

        <div v-if="hasBlockingErrors" data-testid="blocking-errors-panel" style="margin-bottom: 20px">
          <h4 style="margin: 0 0 10px; color: var(--danger)">阻断错误明细（必须修正）</h4>
          <div class="table-wrap" style="border-color: var(--danger-border)">
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width: 90px">行号</th>
                  <th style="width: 180px">错误类型</th>
                  <th>错误说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, idx) in report.blocking" :key="`b-${idx}`" style="background: #fef2f2">
                  <td class="mono">第 {{ item.row }} 行</td>
                  <td>
                    <span class="badge badge-danger">{{ issueCodeLabel(item.code) }}</span>
                  </td>
                  <td style="color: #991b1b; font-weight: 500">{{ item.message }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Warnings -->
        <div v-if="report.warnings.length > 0" data-testid="warnings-panel" style="margin-bottom: 20px">
          <h4 style="margin: 0 0 8px; color: var(--warning)">
            警告明细（不阻断导入：无手机号 {{ report.summary.NO_PHONE ?? 0 }}，疑似测试账号
            {{ report.summary.TEST_ROW ?? 0 }}，板型未识别 {{ report.summary.BOARD_UNKNOWN ?? 0 }}）
          </h4>
          <div class="table-wrap" style="border-color: var(--warning-border)">
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width: 90px">行号</th>
                  <th style="width: 180px">警告类型</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, idx) in report.warnings" :key="`w-${idx}`">
                  <td class="mono">第 {{ item.row }} 行</td>
                  <td>
                    <span class="badge badge-warning">{{ issueCodeLabel(item.code) }}</span>
                  </td>
                  <td>{{ item.message }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div v-if="!hasBlockingErrors && report.warnings.length === 0" class="alert alert-success">
          预检通过，没有发现任何阻断错误或警告，可进入下一步选择导入方式。
        </div>

        <!-- Board value breakdown -->
        <div v-if="boardValueEntries.length > 0" style="margin-top: 12px">
          <h4 style="margin: 0 0 8px; font-size: 13px; color: var(--text-secondary)">
            文件中识别到的板型分布
          </h4>
          <div class="toolbar-actions">
            <span
              v-for="[label, count] in boardValueEntries"
              :key="label || '__empty__'"
              class="badge badge-neutral"
            >
              {{ label || '（空）' }}：{{ count }} 人
            </span>
          </div>
        </div>

        <p v-if="!hasBlockingErrors" class="section-desc" style="margin-top: 14px">
          若在下一步选择「整表覆盖」，预计将停用 <strong>{{ willDisableCount }}</strong> 位未出现在本次花名册中的教练（仅改为停用，不删除数据）。
        </p>
      </div>
    </div>

    <!-- Step 3: Select Mode & Confirm -->
    <div v-else-if="step === 3 && report" class="card" data-testid="wizard-step-3">
      <h3 class="card-title">第 3 步：选择导入方式并确认</h3>
      <p class="section-desc">
        系统将按「手机号优先，其次编号 + 姓名」匹配已有教练，并在同一事务中原子完成写入。
      </p>

      <div style="display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-top: 18px">
        <label
          class="card"
          style="cursor: pointer; margin: 0"
          :style="importMode === 'update' ? 'border-color: var(--primary); background: var(--primary-soft)' : ''"
        >
          <div style="display: flex; align-items: center; gap: 8px; font-weight: 700">
            <input
              v-model="importMode"
              type="radio"
              value="update"
              data-testid="mode-update-radio"
            />
            只更新变化（推荐）
          </div>
          <p class="section-desc" style="margin-top: 8px">
            新增花名册中的新教练，更新已匹配教练的信息；未出现在文件中的现有教练保持原状态不变。
          </p>
        </label>

        <label
          class="card"
          style="cursor: pointer; margin: 0"
          :style="importMode === 'replace' ? 'border-color: var(--danger); background: var(--danger-soft)' : ''"
        >
          <div style="display: flex; align-items: center; gap: 8px; font-weight: 700; color: var(--danger)">
            <input
              v-model="importMode"
              type="radio"
              value="replace"
              data-testid="mode-replace-radio"
            />
            整表覆盖
          </div>
          <p class="section-desc" style="margin-top: 8px">
            未出现在本次花名册中的在岗/请假教练将被改为停用（不删除记录，并立即撤销其登录会话）。
          </p>
          <p style="margin: 8px 0 0; font-weight: 700; color: var(--danger)" data-testid="replace-disable-warning">
            将停用 {{ willDisableCount }} 人
          </p>
        </label>
      </div>

      <div style="margin-top: 18px">
        <label class="checkbox-label">
          <input
            v-model="includeTestRows"
            type="checkbox"
            data-testid="include-test-rows-checkbox"
          />
          同时导入疑似测试账号（姓名含「验收」或「测试」，本次检测到 {{ report.summary.TEST_ROW ?? 0 }} 条，默认不导入）
        </label>
      </div>

      <div class="toolbar-actions" style="margin-top: 24px">
        <button type="button" class="btn" :disabled="committing" @click="step = 2">
          上一步：查看报告
        </button>
        <button
          type="button"
          class="btn"
          :class="importMode === 'replace' ? 'btn-danger' : 'btn-primary'"
          :disabled="committing || hasBlockingErrors"
          data-testid="wizard-commit-btn"
          @click="handleClickCommit"
        >
          {{ committing ? '正在提交导入…' : '确认提交导入' }}
        </button>
      </div>
    </div>

    <!-- Step 4: Done -->
    <div v-else-if="step === 4 && commitResult" class="card" data-testid="wizard-step-4">
      <div class="alert alert-success">
        花名册导入已完成！
      </div>

      <div class="stats-grid">
        <div class="stat-card is-success">
          <div class="stat-label">新增教练</div>
          <div class="stat-value" data-testid="commit-created">{{ commitResult.created }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">更新教练</div>
          <div class="stat-value" data-testid="commit-updated">{{ commitResult.updated }}</div>
        </div>
        <div class="stat-card" :class="{ 'is-warning': commitResult.disabled > 0 }">
          <div class="stat-label">停用教练</div>
          <div class="stat-value" data-testid="commit-disabled">{{ commitResult.disabled }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">跳过行数</div>
          <div class="stat-value" data-testid="commit-skipped">{{ commitResult.skipped }}</div>
        </div>
      </div>

      <div class="toolbar-actions" style="margin-top: 16px">
        <RouterLink to="/coaches" class="btn btn-primary" data-testid="back-to-coaches-btn">
          返回教练名单
        </RouterLink>
        <button type="button" class="btn" @click="resetWizard">
          继续导入新文件
        </button>
      </div>
    </div>

    <!-- Secondary confirmation modal for replace mode -->
    <div
      v-if="replaceConfirmOpen"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="replace-confirm-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">二次确认：整表覆盖导入</h3>
          <button
            type="button"
            class="modal-close"
            aria-label="关闭"
            @click="replaceConfirmOpen = false"
          >
            ×
          </button>
        </div>

        <div class="alert alert-error">
          整表覆盖将停用 <strong>{{ willDisableCount }}</strong> 位未出现在本次花名册中的教练，并立即使其会话失效（数据不会被删除）。
        </div>
        <p>请确认已核对预检报告，确定要执行整表覆盖吗？</p>

        <div class="modal-actions">
          <button type="button" class="btn" @click="replaceConfirmOpen = false">
            取消
          </button>
          <button
            type="button"
            class="btn btn-danger"
            data-testid="confirm-replace-commit-btn"
            @click="executeCommit"
          >
            确认整表覆盖并导入
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
