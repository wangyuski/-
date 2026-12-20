<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { downloadApiFile } from '../utils/download'
import type {
  QuestionImportCommitResult,
  QuestionImportPreviewResponse,
  QuestionImportReport,
} from './types'

const props = defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'committed', result: QuestionImportCommitResult): void
}>()

const step = ref<1 | 2 | 3>(1)
const uploading = ref(false)
const committing = ref(false)
const downloadingTemplate = ref(false)
const errorMessage = ref('')

const batchId = ref('')
const report = ref<QuestionImportReport | null>(null)
const commitResult = ref<QuestionImportCommitResult | null>(null)

const hasBlocking = computed(() => (report.value?.blocking.length ?? 0) > 0)
const crossCourseConflicts = computed(
  () => report.value?.warnings.filter((w) => w.code === 'CROSS_COURSE_CONFLICT') ?? [],
)
const otherWarnings = computed(
  () => report.value?.warnings.filter((w) => w.code !== 'CROSS_COURSE_CONFLICT') ?? [],
)

function resetWizard(): void {
  step.value = 1
  errorMessage.value = ''
  batchId.value = ''
  report.value = null
  commitResult.value = null
}

async function handleDownloadTemplate(): Promise<void> {
  downloadingTemplate.value = true
  errorMessage.value = ''
  try {
    await downloadApiFile('/api/admin/templates/questions.xlsx', {
      fallbackFilename: '题库导入模板.xlsx',
    })
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '下载模板失败')
  } finally {
    downloadingTemplate.value = false
  }
}

async function handleFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return

  uploading.value = true
  errorMessage.value = ''
  try {
    const fd = new FormData()
    fd.append('file', file)
    const res = await apiPost<QuestionImportPreviewResponse>(
      '/api/admin/imports/questions',
      fd,
    )
    batchId.value = res.id
    report.value = res.report
    step.value = 2
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '预检题库文件失败')
  } finally {
    uploading.value = false
  }
}

async function handleCommit(): Promise<void> {
  if (!batchId.value || hasBlocking.value) return
  committing.value = true
  errorMessage.value = ''
  try {
    const res = await apiPost<QuestionImportCommitResult>(
      `/api/admin/imports/${batchId.value}/commit`,
      {},
    )
    commitResult.value = res
    step.value = 3
    emit('committed', res)
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '提交题库导入失败')
  } finally {
    committing.value = false
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      resetWizard()
    }
  },
)
</script>

<template>
  <div
    v-if="open"
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="q-import-title"
    data-testid="question-import-modal"
  >
    <div class="modal-card import-modal-card">
      <div class="modal-header">
        <h3 id="q-import-title" class="modal-title">题库 Excel 导入</h3>
        <button type="button" class="modal-close" @click="emit('close')">×</button>
      </div>

      <div class="wizard-steps">
        <div class="wizard-step" :class="{ 'is-active': step === 1, 'is-done': step > 1 }">
          <span class="wizard-step-num">1</span>
          <span>上传文件</span>
        </div>
        <div class="wizard-step-sep" />
        <div class="wizard-step" :class="{ 'is-active': step === 2, 'is-done': step > 2 }">
          <span class="wizard-step-num">2</span>
          <span>预检报告</span>
        </div>
        <div class="wizard-step-sep" />
        <div class="wizard-step" :class="{ 'is-active': step === 3 }">
          <span class="wizard-step-num">3</span>
          <span>导入结果</span>
        </div>
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        {{ errorMessage }}
      </div>

      <!-- Step 1: Upload -->
      <div v-if="step === 1">
        <div class="alert alert-info">
          请使用标准 Excel 模板（工作表名「题库」，第 1 行为表头）。导入的所有题目将先进入「待审核」状态，需管理员核对后启用。
        </div>

        <div class="toolbar-actions" style="margin-bottom: 16px">
          <button
            type="button"
            class="btn"
            :disabled="downloadingTemplate"
            data-testid="import-download-template-btn"
            @click="handleDownloadTemplate"
          >
            {{ downloadingTemplate ? '下载中…' : '下载题库标准模板 (.xlsx)' }}
          </button>
        </div>

        <div class="form-field">
          <label class="form-label" for="q-import-file">选择 .xlsx 题库文件（≤ 10 MB）</label>
          <input
            id="q-import-file"
            type="file"
            accept=".xlsx"
            class="input"
            style="padding-top: 4px"
            :disabled="uploading"
            data-testid="question-import-file-input"
            @change="handleFileChange"
          />
          <span v-if="uploading" class="form-hint">正在上传并执行预检，请稍候…</span>
        </div>

        <div class="modal-actions">
          <button type="button" class="btn" @click="emit('close')">关闭</button>
        </div>
      </div>

      <!-- Step 2: Precheck Report -->
      <div v-else-if="step === 2 && report">
        <div class="stats-grid">
          <div class="stat-card">
            <div class="stat-label">解析总行数</div>
            <div class="stat-value">{{ report.total }}</div>
          </div>
          <div class="stat-card is-success">
            <div class="stat-label">预计新增 / 更新</div>
            <div class="stat-value">
              {{ report.summary.will_create }} / {{ report.summary.will_update }}
            </div>
          </div>
          <div class="stat-card" :class="{ 'is-danger': hasBlocking }">
            <div class="stat-label">阻断错误</div>
            <div class="stat-value">{{ report.blocking.length }}</div>
          </div>
          <div class="stat-card" :class="{ 'is-warning': report.warnings.length > 0 }">
            <div class="stat-label">警告 / 冲突</div>
            <div class="stat-value">{{ report.warnings.length }}</div>
          </div>
        </div>

        <!-- Blocking Errors -->
        <div v-if="hasBlocking" class="alert alert-error" data-testid="import-blocking-box">
          <strong>存在 {{ report.blocking.length }} 条阻断错误，请修正文件后重新上传（不可提交）：</strong>
          <ul style="margin: 8px 0 0; padding-left: 18px">
            <li v-for="(item, idx) in report.blocking" :key="`b-${idx}`">
              第 {{ item.row }} 行 [{{ item.code }}]：{{ item.message }}
            </li>
          </ul>
        </div>

        <!-- Cross-course Conflicts (R-27) -->
        <div
          v-if="crossCourseConflicts.length > 0"
          class="alert alert-warning"
          data-testid="import-conflicts-box"
        >
          <strong>
            跨课程答案冲突警告（{{ crossCourseConflicts.length }} 条，系统不会自动覆盖，请人工核对）：
          </strong>
          <ul style="margin: 8px 0 0; padding-left: 18px">
            <li v-for="(c, idx) in crossCourseConflicts" :key="`c-${idx}`" style="margin-top: 6px">
              <div>第 {{ c.row }} 行：{{ c.message }}</div>
              <div style="font-size: 12px; margin-top: 2px">
                课程「{{ c.course }}」答案：<strong>{{ c.answer?.join('') }}</strong>
                <span v-if="c.answer_texts?.length">（{{ c.answer_texts.join(' / ') }}）</span>
                vs 课程「{{ c.other_course }}」答案：<strong>{{ c.other_answer?.join('') }}</strong>
                <span v-if="c.other_answer_texts?.length">
                  （{{ c.other_answer_texts.join(' / ') }}）
                </span>
              </div>
            </li>
          </ul>
        </div>

        <!-- Other Warnings -->
        <div v-if="otherWarnings.length > 0" class="alert alert-warning">
          <strong>其他提示（{{ otherWarnings.length }} 条）：</strong>
          <ul style="margin: 8px 0 0; padding-left: 18px">
            <li v-for="(w, idx) in otherWarnings" :key="`w-${idx}`">
              第 {{ w.row }} 行 [{{ w.code }}]：{{ w.message }}
            </li>
          </ul>
        </div>

        <div class="modal-actions">
          <button type="button" class="btn" :disabled="committing" @click="resetWizard">
            重新上传
          </button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="hasBlocking || committing"
            data-testid="question-import-commit-btn"
            @click="handleCommit"
          >
            {{ committing ? '提交中…' : '确认提交导入' }}
          </button>
        </div>
      </div>

      <!-- Step 3: Commit Result -->
      <div v-else-if="step === 3 && commitResult">
        <div class="alert alert-success" data-testid="question-import-result">
          导入已完成：新增 <strong>{{ commitResult.created }}</strong> 题、更新
          <strong>{{ commitResult.updated }}</strong> 题、跳过
          <strong>{{ commitResult.skipped }}</strong> 题。
          所有导入题目均处于「待审核」状态，请在列表中审核后启用。
        </div>

        <div class="modal-actions">
          <button type="button" class="btn btn-primary" @click="emit('close')">
            完成并返回题库
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.import-modal-card {
  max-width: 760px;
}
</style>
