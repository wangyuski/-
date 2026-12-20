<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { apiGet, apiPatch, apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import type { CourseCategoryRecord, CourseRecord, PaginatedResponse } from '../types'
import { translatePublishBlocker } from '../utils/courseBlockers'
import type { MaterialRecord } from './types'

const props = defineProps<{
  open: boolean
  courses: CourseRecord[]
  defaultCourseId?: number | null
  editingMaterial: MaterialRecord | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'saved', material: MaterialRecord): void
}>()

const categories = ref<CourseCategoryRecord[]>([])
const categoriesLoading = ref(false)
const saving = ref(false)
const imageUploading = ref(false)
const errorMessage = ref('')
const bodyTextareaRef = ref<HTMLTextAreaElement | null>(null)
const imageInputRef = ref<HTMLInputElement | null>(null)
const showHtmlPreview = ref(false)

const form = reactive({
  course_id: '',
  category_id: '',
  title: '',
  min_stay_sec: '30',
  sort: '0',
  body_html: '',
})

const isEditMode = computed(() => props.editingMaterial !== null)
const activeCategories = computed(() =>
  categories.value.filter(
    (c) => c.active || (isEditMode.value && String(c.id) === form.category_id),
  ),
)

async function loadCourseCategories(courseIdStr: string): Promise<void> {
  const cid = Number(courseIdStr)
  if (!Number.isInteger(cid) || cid <= 0) {
    categories.value = []
    return
  }
  categoriesLoading.value = true
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${cid}/categories?page=1&page_size=100`,
    )
    categories.value = res.items
    // Keep current category if valid; otherwise pick first active category
    const hasCurrent = res.items.some((c) => String(c.id) === form.category_id)
    if (!hasCurrent) {
      const firstActive = res.items.find((c) => c.active)
      form.category_id = firstActive ? String(firstActive.id) : ''
    }
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载课程类别失败')
    categories.value = []
  } finally {
    categoriesLoading.value = false
  }
}

function insertAtCursor(snippet: string): void {
  const el = bodyTextareaRef.value
  if (!el) {
    form.body_html = form.body_html ? `${form.body_html}\n${snippet}` : snippet
    return
  }
  const start = el.selectionStart ?? form.body_html.length
  const end = el.selectionEnd ?? start
  const before = form.body_html.slice(0, start)
  const after = form.body_html.slice(end)
  form.body_html = `${before}${snippet}${after}`
}

function triggerImagePick(): void {
  imageInputRef.value?.click()
}

async function handleImageSelected(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return

  imageUploading.value = true
  errorMessage.value = ''
  try {
    const fd = new FormData()
    fd.append('file', file)
    const res = await apiPost<{ url: string }>('/api/admin/images', fd)
    insertAtCursor(`\n<p><img src="${res.url}" alt="图文配图" /></p>\n`)
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '上传图片失败')
  } finally {
    imageUploading.value = false
  }
}

async function handleSubmit(): Promise<void> {
  errorMessage.value = ''
  const courseId = Number(form.course_id)
  const categoryId = Number(form.category_id)
  const title = form.title.trim()
  const minStaySec = Number(form.min_stay_sec)
  const sortVal = Number(form.sort)

  if (!isEditMode.value && (!Number.isInteger(courseId) || courseId <= 0)) {
    errorMessage.value = '请选择课程'
    return
  }
  if (!Number.isInteger(categoryId) || categoryId <= 0) {
    errorMessage.value = '请选择类别'
    return
  }
  if (!title) {
    errorMessage.value = '请填写资料标题'
    return
  }
  if (!Number.isInteger(minStaySec) || minStaySec < 0) {
    errorMessage.value = '最少停留秒数须为不小于 0 的整数'
    return
  }
  if (!Number.isInteger(sortVal)) {
    errorMessage.value = '排序须为整数'
    return
  }
  if (!form.body_html.trim()) {
    errorMessage.value = '请填写图文正文内容'
    return
  }

  saving.value = true
  try {
    let saved: MaterialRecord
    if (isEditMode.value && props.editingMaterial) {
      saved = await apiPatch<MaterialRecord>(
        `/api/admin/materials/${props.editingMaterial.id}`,
        {
          category_id: categoryId,
          title,
          min_stay_sec: minStaySec,
          sort: sortVal,
          body_html: form.body_html,
        },
      )
    } else {
      saved = await apiPost<MaterialRecord>('/api/admin/materials', {
        course_id: courseId,
        category_id: categoryId,
        title,
        min_stay_sec: minStaySec,
        sort: sortVal,
        body_html: form.body_html,
      })
    }
    emit('saved', saved)
  } catch (err) {
    if (isApiError(err, ERROR_CODES.COURSE_RULE_VIOLATED)) {
      const reasons = err.details.reasons
      const targetCourseId = props.editingMaterial?.course_id ?? courseId
      if (Array.isArray(reasons) && reasons.length > 0) {
        const labels = reasons.map(
          (code) => translatePublishBlocker(String(code), targetCourseId).message,
        )
        errorMessage.value = `${err.message}（${labels.join('；')}）`
      } else {
        errorMessage.value = err.message
      }
    } else {
      errorMessage.value = getErrorMessage(err, '保存图文资料失败')
    }
  } finally {
    saving.value = false
  }
}

watch(
  () => [props.open, props.editingMaterial?.id ?? null] as const,
  ([isOpen]) => {
    if (!isOpen) return
    errorMessage.value = ''
    showHtmlPreview.value = false
    if (props.editingMaterial) {
      form.course_id = String(props.editingMaterial.course_id)
      form.category_id = String(props.editingMaterial.category_id)
      form.title = props.editingMaterial.title
      form.min_stay_sec = String(props.editingMaterial.min_stay_sec ?? 30)
      form.sort = String(props.editingMaterial.sort)
      form.body_html = props.editingMaterial.body_html ?? ''
    } else {
      const fallbackCourseId =
        props.defaultCourseId ?? props.courses[0]?.id ?? null
      form.course_id = fallbackCourseId ? String(fallbackCourseId) : ''
      form.category_id = ''
      form.title = ''
      form.min_stay_sec = '30'
      form.sort = '0'
      form.body_html = '<p></p>'
    }
    if (form.course_id) {
      void loadCourseCategories(form.course_id)
    }
  },
  { immediate: true },
)

watch(
  () => form.course_id,
  (newCourseId, oldCourseId) => {
    if (!props.open || newCourseId === oldCourseId) return
    if (!isEditMode.value) {
      form.category_id = ''
    }
    void loadCourseCategories(newCourseId)
  },
)
</script>

<template>
  <div
    v-if="open"
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    aria-labelledby="doc-editor-title"
    data-testid="doc-editor-modal"
  >
    <div class="modal-card doc-modal-card">
      <div class="modal-header">
        <h3 id="doc-editor-title" class="modal-title">
          {{ isEditMode ? '编辑图文资料' : '新建图文资料' }}
        </h3>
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

      <form @submit.prevent="handleSubmit">
        <div class="form-grid">
          <div class="form-field">
            <label class="form-label" for="doc-course">
              所属课程<span class="required-mark">*</span>
            </label>
            <select
              id="doc-course"
              v-model="form.course_id"
              class="select"
              :disabled="isEditMode || saving"
              data-testid="doc-course-select"
            >
              <option value="">请选择课程</option>
              <option v-for="c in courses" :key="c.id" :value="String(c.id)">
                {{ c.name }}
              </option>
            </select>
          </div>

          <div class="form-field">
            <label class="form-label" for="doc-category">
              所属类别<span class="required-mark">*</span>
            </label>
            <select
              id="doc-category"
              v-model="form.category_id"
              class="select"
              :disabled="categoriesLoading || saving || !form.course_id"
              data-testid="doc-category-select"
            >
              <option value="">
                {{ categoriesLoading ? '加载类别中…' : '请选择类别' }}
              </option>
              <option
                v-for="cat in activeCategories"
                :key="cat.id"
                :value="String(cat.id)"
              >
                {{ cat.name }}{{ cat.active ? '' : '（已停用）' }}
              </option>
            </select>
          </div>

          <div class="form-field full-span">
            <label class="form-label" for="doc-title">
              资料标题<span class="required-mark">*</span>
            </label>
            <input
              id="doc-title"
              v-model="form.title"
              type="text"
              class="input"
              placeholder="例如：雪场安全行为规范（图文版）"
              maxlength="200"
              :disabled="saving"
              data-testid="doc-title-input"
            />
          </div>

          <div class="form-field">
            <label class="form-label" for="doc-min-stay">最少阅读停留时间（秒）</label>
            <input
              id="doc-min-stay"
              v-model="form.min_stay_sec"
              type="number"
              min="0"
              step="1"
              class="input"
              :disabled="saving"
              data-testid="doc-min-stay-input"
            />
            <span class="form-hint">默认 30 秒，教练需滚到底并停留满该时长方算看完</span>
          </div>

          <div class="form-field">
            <label class="form-label" for="doc-sort">排序</label>
            <input
              id="doc-sort"
              v-model="form.sort"
              type="number"
              step="1"
              class="input"
              :disabled="saving"
            />
          </div>
        </div>

        <div class="form-field">
          <div class="editor-toolbar">
            <label class="form-label" for="doc-body" style="margin: 0">
              正文内容（支持安全 HTML 标签）<span class="required-mark">*</span>
            </label>
            <div class="toolbar-actions">
              <button
                type="button"
                class="btn btn-sm"
                :disabled="saving"
                @click="insertAtCursor('<h3>小节标题</h3>\n<p>正文内容</p>\n')"
              >
                插入小节
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :disabled="saving"
                @click="insertAtCursor('<ul>\n  <li>要点一</li>\n  <li>要点二</li>\n</ul>\n')"
              >
                插入列表
              </button>
              <button
                type="button"
                class="btn btn-sm"
                :disabled="saving || imageUploading"
                data-testid="doc-upload-image-btn"
                @click="triggerImagePick"
              >
                {{ imageUploading ? '上传图片中…' : '上传图片' }}
              </button>
              <input
                ref="imageInputRef"
                type="file"
                accept="image/jpeg,image/png,image/webp"
                style="display: none"
                data-testid="doc-upload-image-input"
                @change="handleImageSelected"
              />
              <button
                type="button"
                class="btn btn-sm"
                @click="showHtmlPreview = !showHtmlPreview"
              >
                {{ showHtmlPreview ? '关闭预览' : '预览效果' }}
              </button>
            </div>
          </div>

          <textarea
            id="doc-body"
            ref="bodyTextareaRef"
            v-model="form.body_html"
            class="textarea doc-body-textarea mono"
            rows="10"
            placeholder="<p>在这里输入图文正文内容…</p>"
            :disabled="saving"
            data-testid="doc-body-textarea"
          />
          <span class="form-hint">
            支持 jpg / png / webp 图片（单张 ≤ 5 MB），提交后服务端将自动执行安全白名单清洗。
          </span>
        </div>

        <div v-if="showHtmlPreview" class="doc-preview-box">
          <div class="doc-preview-label">效果预览</div>
          <!-- eslint-disable-next-line vue/no-v-html -->
          <div class="doc-preview-content" v-html="form.body_html" />
        </div>

        <div class="modal-actions">
          <button type="button" class="btn" :disabled="saving" @click="emit('close')">
            取消
          </button>
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="saving || imageUploading"
            data-testid="doc-save-btn"
          >
            {{ saving ? '保存中…' : isEditMode ? '保存修改' : '创建图文（待发布）' }}
          </button>
        </div>
      </form>
    </div>
  </div>
</template>

<style scoped>
.doc-modal-card {
  max-width: 760px;
}

.editor-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.doc-body-textarea {
  min-height: 200px;
  font-size: 13px;
  line-height: 1.5;
}

.doc-preview-box {
  margin-top: 12px;
  padding: 14px 16px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
}

.doc-preview-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 8px;
}

.doc-preview-content :deep(img) {
  max-width: 100%;
  height: auto;
  border-radius: 6px;
}
</style>
