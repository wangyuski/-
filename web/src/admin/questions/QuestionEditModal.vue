<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { apiGet, apiPatch } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import type { CourseCategoryRecord, PaginatedResponse } from '../types'
import { translatePublishBlocker } from '../utils/courseBlockers'
import type { QuestionOption, QuestionRecord, QuestionType } from './types'

const OPTION_KEYS = ['A', 'B', 'C', 'D', 'E', 'F'] as const

const props = defineProps<{
  question: QuestionRecord | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'saved', question: QuestionRecord): void
}>()

const categories = ref<CourseCategoryRecord[]>([])
const saving = ref(false)
const errorMessage = ref('')

const form = reactive({
  type: 'single' as QuestionType,
  category_id: '',
  stem: '',
  options: [] as QuestionOption[],
  answer: [] as string[],
  analysis: '',
  note: '',
})

const isJudge = computed(() => form.type === 'judge')
const showR29Warning = computed(
  () => props.question !== null && props.question.status !== 'pending_review',
)

async function loadCategories(courseId: number): Promise<void> {
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${courseId}/categories?page=1&page_size=100`,
    )
    categories.value = res.items
  } catch {
    categories.value = []
  }
}

function handleTypeChange(): void {
  if (form.type === 'judge') {
    form.options = [
      { key: 'A', text: '对' },
      { key: 'B', text: '错' },
    ]
    form.answer = form.answer.filter((k) => k === 'A' || k === 'B').slice(0, 1)
    if (form.answer.length === 0) {
      form.answer = ['A']
    }
  } else {
    if (form.options.length < 2) {
      form.options = [
        { key: 'A', text: '' },
        { key: 'B', text: '' },
      ]
    }
    if (form.type === 'single' && form.answer.length > 1) {
      form.answer = form.answer.slice(0, 1)
    }
  }
}

function addOption(): void {
  if (isJudge.value || form.options.length >= 6) return
  const nextKey = OPTION_KEYS[form.options.length]
  if (!nextKey) return
  form.options.push({ key: nextKey, text: '' })
}

function removeLastOption(): void {
  if (isJudge.value || form.options.length <= 2) return
  const removed = form.options.pop()
  if (removed) {
    form.answer = form.answer.filter((k) => k !== removed.key)
  }
}

function toggleAnswerKey(key: string): void {
  if (form.type === 'single' || form.type === 'judge') {
    form.answer = [key]
    return
  }
  if (form.answer.includes(key)) {
    form.answer = form.answer.filter((k) => k !== key)
  } else {
    form.answer = [...form.answer, key].sort()
  }
}

async function handleSubmit(): Promise<void> {
  if (!props.question) return
  errorMessage.value = ''

  const stem = form.stem.trim()
  const categoryId = Number(form.category_id)

  if (!stem) {
    errorMessage.value = '题干不能为空'
    return
  }
  if (!Number.isInteger(categoryId) || categoryId <= 0) {
    errorMessage.value = '请选择类别'
    return
  }

  const normalizedOptions: QuestionOption[] = isJudge.value
    ? [
        { key: 'A', text: '对' },
        { key: 'B', text: '错' },
      ]
    : form.options.map((o, idx) => ({
        key: OPTION_KEYS[idx] ?? o.key,
        text: o.text.trim(),
      }))

  if (normalizedOptions.some((o) => !o.text)) {
    errorMessage.value = '所有选项内容均不能为空'
    return
  }

  if (form.type === 'single' && form.answer.length !== 1) {
    errorMessage.value = '单选题必须且只能选择 1 个正确答案'
    return
  }
  if (form.type === 'multiple' && form.answer.length < 2) {
    errorMessage.value = '多选题至少需要选择 2 个正确答案'
    return
  }
  if (form.type === 'judge' && (form.answer.length !== 1 || !['A', 'B'].includes(form.answer[0]!))) {
    errorMessage.value = '判断题答案必须为 A（对）或 B（错）'
    return
  }

  saving.value = true
  try {
    const updated = await apiPatch<QuestionRecord>(
      `/api/admin/questions/${props.question.id}`,
      {
        type: form.type,
        category_id: categoryId,
        stem,
        options: normalizedOptions,
        answer: [...form.answer].sort(),
        analysis: form.analysis.trim() || null,
        note: form.note.trim() || null,
      },
    )
    emit('saved', updated)
  } catch (err) {
    if (isApiError(err, ERROR_CODES.COURSE_RULE_VIOLATED)) {
      const reasons = err.details.reasons
      if (Array.isArray(reasons) && reasons.length > 0) {
        const labels = reasons.map(
          (code) => translatePublishBlocker(String(code), props.question!.course_id).message,
        )
        errorMessage.value = `${err.message}（${labels.join('；')}）`
      } else {
        errorMessage.value = err.message
      }
    } else {
      errorMessage.value = getErrorMessage(err, '保存题目修改失败')
    }
  } finally {
    saving.value = false
  }
}

watch(
  () => props.question?.id ?? null,
  (qid) => {
    if (qid === null || !props.question) return
    errorMessage.value = ''
    form.type = props.question.type
    form.category_id = String(props.question.category_id)
    form.stem = props.question.stem
    form.options = props.question.options.map((o) => ({ key: o.key, text: o.text }))
    form.answer = [...props.question.answer]
    form.analysis = props.question.analysis ?? ''
    form.note = props.question.note ?? ''
    void loadCategories(props.question.course_id)
  },
  { immediate: true },
)
</script>

<template>
  <div
    v-if="question"
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="q-edit-title"
    data-testid="question-edit-modal"
  >
    <div class="modal-card modal-wide">
      <div class="modal-header">
        <h3 id="q-edit-title" class="modal-title">
          编辑题目 #{{ question.id }}（v{{ question.version }}）
        </h3>
        <button type="button" class="modal-close" @click="emit('close')">×</button>
      </div>

      <div v-if="showR29Warning" class="alert alert-warning">
        注意（R-29）：修改已启用/已停用题目的题型、题干、选项或答案，将使版本号加 1 并退回「待审核」状态，需重新审核后才能启用；历史考试快照不受影响。
      </div>

      <div v-if="errorMessage" class="alert alert-error" role="alert">
        {{ errorMessage }}
      </div>

      <form @submit.prevent="handleSubmit">
        <div class="form-grid">
          <div class="form-field">
            <label class="form-label" for="qe-type">题型</label>
            <select
              id="qe-type"
              v-model="form.type"
              class="select"
              :disabled="saving"
              @change="handleTypeChange"
            >
              <option value="single">单选题</option>
              <option value="multiple">多选题</option>
              <option value="judge">判断题</option>
            </select>
          </div>

          <div class="form-field">
            <label class="form-label" for="qe-category">所属类别</label>
            <select
              id="qe-category"
              v-model="form.category_id"
              class="select"
              :disabled="saving"
            >
              <option
                v-for="cat in categories"
                :key="cat.id"
                :value="String(cat.id)"
                :disabled="!cat.active && String(cat.id) !== form.category_id"
              >
                {{ cat.name }}{{ cat.active ? '' : '（已停用）' }}
              </option>
            </select>
          </div>
        </div>

        <div class="form-field">
          <label class="form-label" for="qe-stem">
            题干<span class="required-mark">*</span>
          </label>
          <textarea
            id="qe-stem"
            v-model="form.stem"
            class="textarea"
            rows="3"
            :disabled="saving"
          />
        </div>

        <div class="form-field">
          <div style="display: flex; align-items: center; justify-content: space-between">
            <label class="form-label" style="margin: 0">
              选项与正确答案<span class="required-mark">*</span>
            </label>
            <div v-if="!isJudge" class="toolbar-actions">
              <button
                type="button"
                class="btn btn-sm"
                :disabled="saving || form.options.length >= 6"
                @click="addOption"
              >
                + 添加选项
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :disabled="saving || form.options.length <= 2"
                @click="removeLastOption"
              >
                删除末项
              </button>
            </div>
          </div>

          <div class="edit-options-list">
            <div v-for="(opt, idx) in form.options" :key="opt.key" class="edit-option-row">
              <label class="checkbox-label" style="min-width: 72px">
                <input
                  :type="form.type === 'multiple' ? 'checkbox' : 'radio'"
                  :name="`qe-ans-${question.id}`"
                  :checked="form.answer.includes(opt.key)"
                  :disabled="saving"
                  @change="toggleAnswerKey(opt.key)"
                />
                <span class="mono"><strong>{{ OPTION_KEYS[idx] }}</strong></span>
              </label>
              <input
                v-model="opt.text"
                type="text"
                class="input"
                style="flex: 1"
                :disabled="saving || isJudge"
                :placeholder="`选项 ${OPTION_KEYS[idx]} 内容`"
              />
            </div>
          </div>
        </div>

        <div class="form-field">
          <label class="form-label" for="qe-analysis">解析（可选）</label>
          <textarea
            id="qe-analysis"
            v-model="form.analysis"
            class="textarea"
            rows="2"
            :disabled="saving"
          />
        </div>

        <div class="form-field">
          <label class="form-label" for="qe-note">备注（可选，含「请核对」将在列表标黄提醒）</label>
          <input
            id="qe-note"
            v-model="form.note"
            type="text"
            class="input"
            :disabled="saving"
          />
        </div>

        <div class="modal-actions">
          <button type="button" class="btn" :disabled="saving" @click="emit('close')">
            取消
          </button>
          <button type="submit" class="btn btn-primary" :disabled="saving">
            {{ saving ? '保存中…' : '保存修改' }}
          </button>
        </div>
      </form>
    </div>
  </div>
</template>

<style scoped>
.edit-options-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 6px;
}

.edit-option-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
</style>
