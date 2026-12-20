<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import { formatDateTime } from '../../shared/format'
import { translatePublishBlocker } from '../utils/courseBlockers'
import type { QuestionRecord } from './types'

const props = defineProps<{
  question: QuestionRecord | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated', message: string): void
  (e: 'edit', question: QuestionRecord): void
}>()

const busy = ref(false)
const errorMessage = ref('')

watch(
  () => props.question?.id ?? null,
  () => {
    errorMessage.value = ''
  },
)

const needsCheckHighlight = computed(() =>
  Boolean(props.question?.note && props.question.note.trim().length > 0),
)

const isCheckUrgent = computed(() =>
  Boolean(props.question?.note && props.question.note.includes('请核对')),
)

function typeLabel(t: string): string {
  if (t === 'single') return '单选题'
  if (t === 'multiple') return '多选题'
  if (t === 'judge') return '判断题'
  return t
}

function statusLabel(s: string): string {
  if (s === 'active') return '已启用'
  if (s === 'pending_review') return '待审核'
  if (s === 'inactive') return '已停用'
  return s
}

function statusBadgeClass(s: string): string {
  if (s === 'active') return 'badge-success'
  if (s === 'pending_review') return 'badge-warning'
  return 'badge-neutral'
}

function isAnswerOption(key: string): boolean {
  return Boolean(props.question?.answer.includes(key))
}

function formatRuleError(err: unknown, courseId: number, fallback: string): string {
  if (isApiError(err, ERROR_CODES.COURSE_RULE_VIOLATED)) {
    const reasons = err.details.reasons
    if (Array.isArray(reasons) && reasons.length > 0) {
      const labels = reasons.map((code) => translatePublishBlocker(String(code), courseId).message)
      return `${err.message}（${labels.join('；')}）`
    }
  }
  return getErrorMessage(err, fallback)
}

async function handleApprove(): Promise<void> {
  if (!props.question) return
  busy.value = true
  errorMessage.value = ''
  try {
    await apiPost<{ approved: number }>('/api/admin/questions/approve', {
      ids: [props.question.id],
    })
    emit('updated', `题目 #${props.question.id} 已审核通过并启用`)
  } catch (err) {
    errorMessage.value = formatRuleError(err, props.question.course_id, '审核通过失败')
  } finally {
    busy.value = false
  }
}

async function handleDeactivate(): Promise<void> {
  if (!props.question) return
  busy.value = true
  errorMessage.value = ''
  try {
    await apiPost<{ changed: number }>('/api/admin/questions/deactivate', {
      ids: [props.question.id],
    })
    emit('updated', `题目 #${props.question.id} 已停用`)
  } catch (err) {
    errorMessage.value = formatRuleError(err, props.question.course_id, '停用题目失败')
  } finally {
    busy.value = false
  }
}

async function handleActivate(): Promise<void> {
  if (!props.question) return
  busy.value = true
  errorMessage.value = ''
  try {
    await apiPost<{ changed: number }>('/api/admin/questions/activate', {
      ids: [props.question.id],
    })
    emit('updated', `题目 #${props.question.id} 已重新启用`)
  } catch (err) {
    errorMessage.value = formatRuleError(err, props.question.course_id, '重新启用题目失败')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div
    v-if="question"
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="q-detail-title"
    data-testid="question-detail-modal"
  >
    <div class="modal-card modal-wide">
      <div class="modal-header">
        <div class="detail-title-row">
          <h3 id="q-detail-title" class="modal-title">
            题目详情 #{{ question.id }}
          </h3>
          <span class="badge badge-primary">{{ typeLabel(question.type) }}</span>
          <span class="badge" :class="statusBadgeClass(question.status)">
            {{ statusLabel(question.status) }}
          </span>
          <span class="badge badge-neutral">v{{ question.version }}</span>
        </div>
        <button
          type="button"
          class="modal-close"
          aria-label="关闭"
          @click="emit('close')"
        >
          ×
        </button>
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        {{ errorMessage }}
      </div>

      <div
        v-if="question.type === 'multiple' && question.status === 'pending_review'"
        class="alert alert-info"
      >
        多选题须逐题核对题干、全部选项及答案后，再点击下方「通过启用」。
      </div>

      <div
        v-if="needsCheckHighlight"
        class="detail-note-box"
        :class="{ 'is-urgent': isCheckUrgent }"
        data-testid="question-detail-note"
      >
        <strong>审核备注：</strong>{{ question.note }}
      </div>

      <div class="detail-meta-grid">
        <div>
          <span class="meta-label">所属课程：</span>
          <span>{{ question.course_name ?? `课程 #${question.course_id}` }}</span>
        </div>
        <div>
          <span class="meta-label">所属类别：</span>
          <span>{{ question.category_name ?? `类别 #${question.category_id}` }}</span>
        </div>
        <div>
          <span class="meta-label">来源题号：</span>
          <span class="mono">{{ question.source_ref || '—' }}</span>
        </div>
        <div>
          <span class="meta-label">更新时间：</span>
          <span>{{ formatDateTime(question.updated_at) }}</span>
        </div>
      </div>

      <div class="detail-section">
        <div class="detail-section-label">题干</div>
        <div class="detail-stem">{{ question.stem }}</div>
      </div>

      <div class="detail-section">
        <div class="detail-section-label">选项与正确答案</div>
        <ul class="option-list">
          <li
            v-for="opt in question.options"
            :key="opt.key"
            class="option-item"
            :class="{ 'is-answer': isAnswerOption(opt.key) }"
          >
            <span class="option-key mono">{{ opt.key }}.</span>
            <span class="option-text">{{ opt.text }}</span>
            <span v-if="isAnswerOption(opt.key)" class="badge badge-success">
              正确答案
            </span>
          </li>
        </ul>
      </div>

      <div class="detail-section">
        <div class="detail-section-label">标准答案</div>
        <div>
          <span class="badge badge-success mono" style="font-size: 14px">
            {{ question.answer.join('') }}
          </span>
        </div>
      </div>

      <div v-if="question.analysis" class="detail-section">
        <div class="detail-section-label">题目解析</div>
        <div class="detail-analysis">{{ question.analysis }}</div>
      </div>

      <div class="modal-actions">
        <button
          type="button"
          class="btn"
          :disabled="busy"
          @click="emit('edit', question)"
        >
          编辑题目
        </button>

        <button
          v-if="question.status === 'active'"
          type="button"
          class="btn btn-danger-outline"
          :disabled="busy"
          data-testid="detail-deactivate-btn"
          @click="handleDeactivate"
        >
          停用
        </button>

        <button
          v-if="question.status === 'inactive' && question.reviewed_at"
          type="button"
          class="btn"
          :disabled="busy"
          data-testid="detail-activate-btn"
          @click="handleActivate"
        >
          重新启用
        </button>

        <button
          v-if="question.status === 'pending_review'"
          type="button"
          class="btn btn-primary"
          :disabled="busy"
          data-testid="detail-approve-btn"
          @click="handleApprove"
        >
          {{ busy ? '处理中…' : '通过启用' }}
        </button>

        <button type="button" class="btn" :disabled="busy" @click="emit('close')">
          关闭
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.detail-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.detail-note-box {
  padding: 12px 14px;
  border-radius: var(--radius-md);
  background: #fef9c3;
  border: 1px solid #f59e0b;
  color: #92400e;
  font-size: 13px;
  margin-bottom: 16px;
}

.detail-note-box.is-urgent {
  background: #fef08a;
  border-color: #d97706;
  font-weight: 600;
}

.detail-meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 16px;
  padding: 12px 14px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  font-size: 13px;
  margin-bottom: 16px;
}

.meta-label {
  color: var(--text-secondary);
  font-weight: 600;
}

.detail-section {
  margin-bottom: 14px;
}

.detail-section-label {
  font-size: 12px;
  font-weight: 700;
  color: var(--text-secondary);
  margin-bottom: 6px;
}

.detail-stem {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: pre-wrap;
}

.option-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.option-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  background: #ffffff;
}

.option-item.is-answer {
  background: var(--success-soft);
  border-color: var(--success-border);
}

.option-key {
  font-weight: 700;
}

.option-text {
  flex: 1;
}

.detail-analysis {
  padding: 10px 12px;
  background: var(--bg-subtle);
  border-radius: var(--radius-sm);
  font-size: 13px;
  color: var(--text-secondary);
  white-space: pre-wrap;
}
</style>
