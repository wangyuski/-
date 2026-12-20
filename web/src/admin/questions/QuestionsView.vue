<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { apiGet, apiPost } from '../../shared/api'
import { ERROR_CODES, getErrorMessage, isApiError } from '../../shared/errors'
import type { CourseCategoryRecord, CourseRecord, PaginatedResponse } from '../types'
import { translatePublishBlocker } from '../utils/courseBlockers'
import { downloadApiFile } from '../utils/download'
import QuestionDetailModal from './QuestionDetailModal.vue'
import QuestionEditModal from './QuestionEditModal.vue'
import QuestionImportModal from './QuestionImportModal.vue'
import type { QuestionImportCommitResult, QuestionRecord } from './types'

const route = useRoute()

const courses = ref<CourseRecord[]>([])
const categories = ref<CourseCategoryRecord[]>([])
const questions = ref<QuestionRecord[]>([])
const total = ref(0)
const pendingReviewTotal = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const batchBusy = ref(false)
const actionBusyId = ref<number | null>(null)
const downloadingTemplate = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')

const filters = reactive({
  course_id: '',
  category_id: '',
  type: '',
  status: '',
  q: '',
})

const selectedIds = ref<number[]>([])
const detailQuestion = ref<QuestionRecord | null>(null)
const editQuestion = ref<QuestionRecord | null>(null)
const importModalOpen = ref(false)

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const batchSelectableQuestions = computed(() =>
  questions.value.filter((q) => canBatchApprove(q)),
)

const allSelectableChecked = computed(() => {
  if (batchSelectableQuestions.value.length === 0) return false
  return batchSelectableQuestions.value.every((q) => selectedIds.value.includes(q.id))
})

function canBatchApprove(q: QuestionRecord): boolean {
  // R-28 & T-22 #3: Only pending_review single/judge questions can be batch approved
  return q.status === 'pending_review' && q.type !== 'multiple'
}

function hasNote(q: QuestionRecord): boolean {
  return Boolean(q.note && q.note.trim().length > 0)
}

function isCheckNote(q: QuestionRecord): boolean {
  return Boolean(q.note && q.note.includes('请核对'))
}

function typeLabel(t: string): string {
  if (t === 'single') return '单选'
  if (t === 'multiple') return '多选'
  if (t === 'judge') return '判断'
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

async function loadCourses(): Promise<void> {
  try {
    const res = await apiGet<PaginatedResponse<CourseRecord>>(
      '/api/admin/courses?page=1&page_size=100',
    )
    courses.value = res.items
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载课程列表失败')
  }
}

async function loadCategories(courseIdStr: string): Promise<void> {
  const cid = Number(courseIdStr)
  if (!Number.isInteger(cid) || cid <= 0) {
    categories.value = []
    return
  }
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${cid}/categories?page=1&page_size=100`,
    )
    categories.value = res.items
  } catch {
    categories.value = []
  }
}

async function loadPendingCount(): Promise<void> {
  try {
    const params = new URLSearchParams({
      status: 'pending_review',
      page: '1',
      page_size: '1',
    })
    if (filters.course_id) {
      params.set('course_id', filters.course_id)
    }
    const res = await apiGet<PaginatedResponse<QuestionRecord>>(
      `/api/admin/questions?${params.toString()}`,
    )
    pendingReviewTotal.value = res.total
  } catch {
    // Non-critical counter
  }
}

async function loadQuestions(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  selectedIds.value = []
  try {
    const params = new URLSearchParams()
    if (filters.course_id) params.set('course_id', filters.course_id)
    if (filters.category_id) params.set('category_id', filters.category_id)
    if (filters.type) params.set('type', filters.type)
    if (filters.status) params.set('status', filters.status)
    if (filters.q.trim()) params.set('q', filters.q.trim())
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))

    const res = await apiGet<PaginatedResponse<QuestionRecord>>(
      `/api/admin/questions?${params.toString()}`,
    )
    questions.value = res.items
    total.value = res.total
    page.value = res.page
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载题库列表失败')
  } finally {
    loading.value = false
  }
  void loadPendingCount()
}

function handleSearch(): void {
  page.value = 1
  void loadQuestions()
}

function handleReset(): void {
  filters.course_id = ''
  filters.category_id = ''
  filters.type = ''
  filters.status = ''
  filters.q = ''
  page.value = 1
  void loadQuestions()
}

function filterPendingOnly(): void {
  filters.status = 'pending_review'
  page.value = 1
  void loadQuestions()
}

function goToPage(target: number): void {
  if (target < 1 || target > totalPages.value || target === page.value) return
  page.value = target
  void loadQuestions()
}

function toggleSelectQuestion(q: QuestionRecord): void {
  if (!canBatchApprove(q)) return
  if (selectedIds.value.includes(q.id)) {
    selectedIds.value = selectedIds.value.filter((id) => id !== q.id)
  } else {
    selectedIds.value = [...selectedIds.value, q.id]
  }
}

function toggleSelectAll(): void {
  if (allSelectableChecked.value) {
    selectedIds.value = []
  } else {
    selectedIds.value = batchSelectableQuestions.value.map((q) => q.id)
  }
}

async function handleBatchApprove(): Promise<void> {
  if (selectedIds.value.length === 0) return
  batchBusy.value = true
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const res = await apiPost<{ approved: number }>('/api/admin/questions/approve', {
      ids: selectedIds.value,
    })
    noticeMessage.value = `已批量审核通过 ${res.approved} 道题目`
    selectedIds.value = []
    await loadQuestions()
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '批量审核通过失败')
  } finally {
    batchBusy.value = false
  }
}

async function handleQuickApprove(q: QuestionRecord): Promise<void> {
  if (!canBatchApprove(q)) return
  actionBusyId.value = q.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<{ approved: number }>('/api/admin/questions/approve', {
      ids: [q.id],
    })
    noticeMessage.value = `题目 #${q.id} 已通过并启用`
    await loadQuestions()
  } catch (err) {
    errorMessage.value = formatRuleError(err, q.course_id, '审核通过失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleDeactivate(q: QuestionRecord): Promise<void> {
  actionBusyId.value = q.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<{ changed: number }>('/api/admin/questions/deactivate', {
      ids: [q.id],
    })
    noticeMessage.value = `题目 #${q.id} 已停用`
    await loadQuestions()
  } catch (err) {
    errorMessage.value = formatRuleError(err, q.course_id, '停用题目失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleActivate(q: QuestionRecord): Promise<void> {
  actionBusyId.value = q.id
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPost<{ changed: number }>('/api/admin/questions/activate', {
      ids: [q.id],
    })
    noticeMessage.value = `题目 #${q.id} 已重新启用`
    await loadQuestions()
  } catch (err) {
    errorMessage.value = formatRuleError(err, q.course_id, '重新启用题目失败')
  } finally {
    actionBusyId.value = null
  }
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

function handleDetailUpdated(msg: string): void {
  detailQuestion.value = null
  noticeMessage.value = msg
  void loadQuestions()
}

function handleDetailEdit(q: QuestionRecord): void {
  detailQuestion.value = null
  editQuestion.value = q
}

function handleEditSaved(updated: QuestionRecord): void {
  editQuestion.value = null
  noticeMessage.value =
    updated.status === 'pending_review'
      ? `题目 #${updated.id} 已保存（当前版本 v${updated.version}，状态为「待审核」）`
      : `题目 #${updated.id} 已保存`
  void loadQuestions()
}

function handleImportCommitted(res: QuestionImportCommitResult): void {
  noticeMessage.value = `题库导入完成：新增 ${res.created} 题，更新 ${res.updated} 题，跳过 ${res.skipped} 题（均待审核）`
  filters.status = 'pending_review'
  page.value = 1
  void loadQuestions()
}

watch(
  () => filters.course_id,
  (newCid, oldCid) => {
    if (newCid === oldCid) return
    filters.category_id = ''
    void loadCategories(newCid)
  },
)

onMounted(async () => {
  const qCourseId = typeof route.query.course_id === 'string' ? route.query.course_id.trim() : ''
  if (qCourseId && /^\d+$/.test(qCourseId)) {
    filters.course_id = qCourseId
  }
  await loadCourses()
  if (filters.course_id) {
    await loadCategories(filters.course_id)
  }
  await loadQuestions()
})
</script>

<template>
  <div data-testid="questions-page">
    <!-- Pending Review Alert Banner (pages.md §3: 待审核数量显眼显示) -->
    <div
      v-if="pendingReviewTotal > 0"
      class="alert alert-warning pending-banner"
      data-testid="pending-review-banner"
    >
      <div>
        当前共有 <strong style="font-size: 16px">{{ pendingReviewTotal }}</strong> 道题目处于「待审核」状态（单选/判断可批量通过；多选题须逐题打开详情审核）。
      </div>
      <button
        type="button"
        class="btn btn-sm"
        data-testid="filter-pending-btn"
        @click="filterPendingOnly"
      >
        只看待审核
      </button>
    </div>

    <!-- Top Toolbar -->
    <div class="page-toolbar">
      <div class="toolbar-actions">
        <button
          type="button"
          class="btn btn-primary"
          data-testid="open-question-import-btn"
          @click="importModalOpen = true"
        >
          导入题库 (Excel)
        </button>
        <button
          type="button"
          class="btn"
          :disabled="downloadingTemplate"
          data-testid="download-question-template-btn"
          @click="handleDownloadTemplate"
        >
          {{ downloadingTemplate ? '下载中…' : '下载标准模板' }}
        </button>
        <button
          type="button"
          class="btn"
          :disabled="selectedIds.length === 0 || batchBusy"
          data-testid="batch-approve-btn"
          @click="handleBatchApprove"
        >
          {{
            batchBusy
              ? '批量通过中…'
              : `批量通过（已选 ${selectedIds.length} 题，仅单选/判断）`
          }}
        </button>
      </div>

      <span class="badge badge-neutral">共 {{ total }} 题</span>
    </div>

    <div v-if="noticeMessage" class="alert alert-success" role="status" data-testid="questions-notice">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert" data-testid="questions-error">
      {{ errorMessage }}
    </div>

    <!-- Filter Bar -->
    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field" style="min-width: 190px">
        <label for="q-filter-course">课程</label>
        <select
          id="q-filter-course"
          v-model="filters.course_id"
          class="select"
          data-testid="questions-course-filter"
          @change="handleSearch"
        >
          <option value="">全部课程</option>
          <option v-for="c in courses" :key="c.id" :value="String(c.id)">
            {{ c.name }}
          </option>
        </select>
      </div>

      <div class="filter-field" style="min-width: 160px">
        <label for="q-filter-category">类别</label>
        <select
          id="q-filter-category"
          v-model="filters.category_id"
          class="select"
          :disabled="!filters.course_id"
          @change="handleSearch"
        >
          <option value="">全部类别</option>
          <option v-for="cat in categories" :key="cat.id" :value="String(cat.id)">
            {{ cat.name }}
          </option>
        </select>
      </div>

      <div class="filter-field">
        <label for="q-filter-type">题型</label>
        <select
          id="q-filter-type"
          v-model="filters.type"
          class="select"
          data-testid="questions-type-filter"
          @change="handleSearch"
        >
          <option value="">全部题型</option>
          <option value="single">单选</option>
          <option value="multiple">多选</option>
          <option value="judge">判断</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="q-filter-status">状态</label>
        <select
          id="q-filter-status"
          v-model="filters.status"
          class="select"
          data-testid="questions-status-filter"
          @change="handleSearch"
        >
          <option value="">全部状态</option>
          <option value="pending_review">待审核</option>
          <option value="active">已启用</option>
          <option value="inactive">已停用</option>
        </select>
      </div>

      <div class="filter-field" style="flex: 1; min-width: 200px">
        <label for="q-filter-keyword">关键词</label>
        <input
          id="q-filter-keyword"
          v-model="filters.q"
          type="text"
          class="input"
          placeholder="题干 / 来源题号 / 备注"
          data-testid="questions-search-input"
        />
      </div>

      <div class="toolbar-actions">
        <button type="submit" class="btn btn-primary" :disabled="loading">筛选</button>
        <button type="button" class="btn" :disabled="loading" @click="handleReset">重置</button>
      </div>
    </form>

    <!-- Questions Table -->
    <div v-if="loading && questions.length === 0" class="card loading-state">
      正在加载题库列表…
    </div>

    <div v-else class="table-wrap">
      <div v-if="questions.length === 0" class="empty-state">
        暂无符合条件的题目，可点击上方「导入题库 (Excel)」导入标准题库。
      </div>

      <table v-else class="data-table" data-testid="questions-table">
        <thead>
          <tr>
            <th style="width: 42px">
              <input
                type="checkbox"
                :checked="allSelectableChecked"
                :disabled="batchSelectableQuestions.length === 0"
                title="全选本页可批量通过的单选/判断题（多选题须逐题审核）"
                data-testid="select-all-batch-checkbox"
                @change="toggleSelectAll"
              />
            </th>
            <th>ID / 来源</th>
            <th>课程 / 类别</th>
            <th>题型</th>
            <th>题干与备注</th>
            <th>答案</th>
            <th>状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="q in questions"
            :key="q.id"
            :class="{
              'is-note-check-highlight': isCheckNote(q),
              'is-note-soft-highlight': hasNote(q) && !isCheckNote(q),
            }"
            :data-note-highlight="isCheckNote(q) ? 'yellow' : hasNote(q) ? 'soft-yellow' : 'none'"
            :data-testid="`question-row-${q.id}`"
          >
            <td>
              <input
                type="checkbox"
                :checked="selectedIds.includes(q.id)"
                :disabled="!canBatchApprove(q)"
                :title="
                  q.type === 'multiple'
                    ? '多选题须打开详情逐题审核'
                    : q.status !== 'pending_review'
                      ? '仅待审核题目可批量通过'
                      : '勾选批量通过'
                "
                :data-testid="`question-checkbox-${q.id}`"
                @change="toggleSelectQuestion(q)"
              />
            </td>
            <td style="white-space: nowrap">
              <div class="mono">#{{ q.id }} · v{{ q.version }}</div>
              <div style="font-size: 12px; color: var(--text-muted)">
                {{ q.source_ref || '—' }}
              </div>
            </td>
            <td style="white-space: nowrap">
              <div>{{ q.course_name ?? `课程 #${q.course_id}` }}</div>
              <div style="font-size: 12px; color: var(--text-secondary)">
                {{ q.category_name ?? `类别 #${q.category_id}` }}
              </div>
            </td>
            <td style="white-space: nowrap">
              <span
                class="badge"
                :class="q.type === 'multiple' ? 'badge-primary' : 'badge-neutral'"
              >
                {{ typeLabel(q.type) }}
              </span>
            </td>
            <td class="stem-cell">
              <div class="stem-text">{{ q.stem }}</div>
              <div
                v-if="hasNote(q)"
                class="question-note-badge"
                :class="{ 'is-urgent-note': isCheckNote(q) }"
                :data-testid="`question-note-${q.id}`"
              >
                备注：{{ q.note }}
              </div>
              <div
                v-if="q.type === 'multiple' && q.status === 'pending_review'"
                class="multi-review-hint"
              >
                多选题须打开详情逐题审核
              </div>
            </td>
            <td class="mono" style="white-space: nowrap">
              <strong>{{ q.answer.join('') }}</strong>
            </td>
            <td style="white-space: nowrap">
              <span class="badge" :class="statusBadgeClass(q.status)">
                {{ statusLabel(q.status) }}
              </span>
            </td>
            <td>
              <div class="table-actions">
                <button
                  type="button"
                  class="btn btn-sm"
                  :class="q.type === 'multiple' && q.status === 'pending_review' ? 'btn-primary' : ''"
                  :data-testid="`question-detail-btn-${q.id}`"
                  @click="detailQuestion = q"
                >
                  {{ q.type === 'multiple' && q.status === 'pending_review' ? '详情审核' : '详情' }}
                </button>
                <button
                  v-if="canBatchApprove(q)"
                  type="button"
                  class="btn btn-sm btn-primary"
                  :disabled="actionBusyId === q.id"
                  :data-testid="`question-quick-approve-btn-${q.id}`"
                  @click="handleQuickApprove(q)"
                >
                  通过
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="actionBusyId === q.id"
                  :data-testid="`question-edit-btn-${q.id}`"
                  @click="editQuestion = q"
                >
                  编辑
                </button>
                <button
                  v-if="q.status === 'active'"
                  type="button"
                  class="btn btn-sm btn-danger-outline"
                  :disabled="actionBusyId === q.id"
                  @click="handleDeactivate(q)"
                >
                  停用
                </button>
                <button
                  v-if="q.status === 'inactive' && q.reviewed_at"
                  type="button"
                  class="btn btn-sm"
                  :disabled="actionBusyId === q.id"
                  @click="handleActivate(q)"
                >
                  启用
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>

      <div v-if="total > 0" class="pagination-bar">
        <span>共 {{ total }} 题，第 {{ page }} / {{ totalPages }} 页</span>
        <div class="pagination-controls">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page <= 1 || loading"
            @click="goToPage(page - 1)"
          >
            上一页
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page >= totalPages || loading"
            @click="goToPage(page + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </div>

    <!-- Question Detail / Single-Question Review Modal -->
    <QuestionDetailModal
      :question="detailQuestion"
      @close="detailQuestion = null"
      @updated="handleDetailUpdated"
      @edit="handleDetailEdit"
    />

    <!-- Question Edit Modal -->
    <QuestionEditModal
      :question="editQuestion"
      @close="editQuestion = null"
      @saved="handleEditSaved"
    />

    <!-- Question Excel Import Modal -->
    <QuestionImportModal
      :open="importModalOpen"
      @close="importModalOpen = false"
      @committed="handleImportCommitted"
    />
  </div>
</template>

<style scoped>
.pending-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.stem-cell {
  max-width: 420px;
}

.stem-text {
  font-weight: 500;
  color: var(--text-primary);
  word-break: break-word;
}

.is-note-check-highlight {
  background-color: #fef9c3 !important;
}

.is-note-check-highlight:hover {
  background-color: #fef08a !important;
}

.is-note-soft-highlight {
  background-color: #fffbeb;
}

.question-note-badge {
  display: inline-block;
  margin-top: 6px;
  padding: 3px 8px;
  border-radius: var(--radius-sm);
  background-color: #fef3c7;
  border: 1px solid #f59e0b;
  color: #92400e;
  font-size: 12px;
  line-height: 1.4;
}

.question-note-badge.is-urgent-note {
  background-color: #fde047;
  border-color: #d97706;
  color: #78350f;
  font-weight: 700;
}

.multi-review-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--primary);
}
</style>
