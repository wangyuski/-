<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime, formatDuration } from '../../shared/format'
import type {
  CourseCategoryRecord,
  CourseMaterialBrief,
  CourseQuestionBrief,
  CourseRecord,
  CourseRelearnMode,
  CourseRevealPolicy,
  CourseTargetBoard,
  CourseTargetsResponse,
  PaginatedResponse,
} from '../types'
import {
  translateCourseWarning,
  translatePublishBlocker,
  type TranslatedBlocker,
} from '../utils/courseBlockers'

type DetailTab = 'basic' | 'categories' | 'targets' | 'materials' | 'questions'

interface EditableTargetRow {
  key: number
  branch: string
  team: string
  board: '' | CourseTargetBoard
}

const route = useRoute()
const router = useRouter()

const courseId = computed(() => Number(route.params.id))
const activeTab = ref<DetailTab>('basic')

const course = ref<CourseRecord | null>(null)
const loading = ref(false)
const pageError = ref('')
const pageNotice = ref('')

// Publish / Unpublish state
const publishBusy = ref(false)
const unpublishConfirmOpen = ref(false)

// Tab 1: Basic settings form
const basicSaving = ref(false)
const basicError = ref('')
const basicForm = reactive({
  name: '',
  sort: '0' as string | number,
  pass_pct: '' as string | number,
  draw_count: '' as string | number,
  duration_min: '' as string | number,
  relearn_mode: 'linked' as CourseRelearnMode,
  reveal_policy: 'after_pass' as CourseRevealPolicy,
})

// Tab 2: Categories
const categories = ref<CourseCategoryRecord[]>([])
const categoriesLoading = ref(false)
const categoryError = ref('')
const newCatName = ref('')
const newCatSort = ref<string | number>('0')
const addingCategory = ref(false)

const editingCategory = ref<CourseCategoryRecord | null>(null)
const editCatForm = reactive({
  name: '',
  sort: '0' as string | number,
  active: true,
})
const savingCategory = ref(false)

// Tab 3: Targets
let targetRowSeq = 1
const targetRows = ref<EditableTargetRow[]>([])
const targetsSaving = ref(false)
const targetsError = ref('')

// Tab 4 & 5: Materials & Questions overview
const materials = ref<CourseMaterialBrief[]>([])
const materialsLoading = ref(false)
const questions = ref<CourseQuestionBrief[]>([])
const questionsLoading = ref(false)

const translatedBlockers = computed<TranslatedBlocker[]>(() => {
  if (!course.value) return []
  return course.value.publish_blockers.map((code) =>
    translatePublishBlocker(code, course.value!.id),
  )
})

const translatedWarnings = computed<string[]>(() => {
  if (!course.value) return []
  return course.value.warnings.map((code) => translateCourseWarning(code))
})

const localDrawOverHalf = computed(() => {
  if (!course.value) return false
  const trimmed = String(basicForm.draw_count ?? '').trim()
  const n = Number(trimmed)
  if (!trimmed || !Number.isInteger(n) || n <= 0) return false
  return course.value.active_question_count > 0 && n * 2 > course.value.active_question_count
})

function syncFormsFromCourse(c: CourseRecord): void {
  basicForm.name = c.name
  basicForm.sort = String(c.sort)
  basicForm.pass_pct = c.pass_pct !== null ? String(c.pass_pct) : ''
  basicForm.draw_count = c.draw_count !== null ? String(c.draw_count) : ''
  basicForm.duration_min = c.duration_min !== null ? String(c.duration_min) : ''
  basicForm.relearn_mode = c.relearn_mode
  basicForm.reveal_policy = c.reveal_policy

  targetRows.value = c.targets.map((t) => ({
    key: targetRowSeq++,
    branch: t.branch ?? '',
    team: t.team ?? '',
    board: t.board ?? '',
  }))
}

async function loadCourse(): Promise<void> {
  if (!Number.isInteger(courseId.value) || courseId.value <= 0) {
    pageError.value = '无效的课程 ID'
    return
  }
  loading.value = true
  pageError.value = ''
  try {
    const data = await apiGet<CourseRecord>(`/api/admin/courses/${courseId.value}`)
    course.value = data
    syncFormsFromCourse(data)
  } catch (err) {
    pageError.value = getErrorMessage(err, '加载课程详情失败')
  } finally {
    loading.value = false
  }
}

async function loadCategories(): Promise<void> {
  if (!Number.isInteger(courseId.value) || courseId.value <= 0) return
  categoriesLoading.value = true
  categoryError.value = ''
  try {
    const res = await apiGet<PaginatedResponse<CourseCategoryRecord>>(
      `/api/admin/courses/${courseId.value}/categories?page=1&page_size=100`,
    )
    categories.value = res.items
  } catch (err) {
    categoryError.value = getErrorMessage(err, '加载类别列表失败')
  } finally {
    categoriesLoading.value = false
  }
}

async function loadMaterials(): Promise<void> {
  if (!Number.isInteger(courseId.value) || courseId.value <= 0) return
  materialsLoading.value = true
  try {
    const res = await apiGet<PaginatedResponse<CourseMaterialBrief>>(
      `/api/admin/materials?course_id=${courseId.value}&page=1&page_size=100`,
    )
    materials.value = res.items
  } catch {
    materials.value = []
  } finally {
    materialsLoading.value = false
  }
}

async function loadQuestions(): Promise<void> {
  if (!Number.isInteger(courseId.value) || courseId.value <= 0) return
  questionsLoading.value = true
  try {
    const res = await apiGet<PaginatedResponse<CourseQuestionBrief>>(
      `/api/admin/questions?course_id=${courseId.value}&page=1&page_size=100`,
    )
    questions.value = res.items
  } catch {
    questions.value = []
  } finally {
    questionsLoading.value = false
  }
}

function parseOptionalInt(
  raw: string | number | null | undefined,
  label: string,
): { ok: true; value: number | null } | { ok: false; error: string } {
  const trimmed = String(raw ?? '').trim()
  if (!trimmed) {
    return { ok: true, value: null }
  }
  const num = Number(trimmed)
  if (!Number.isInteger(num)) {
    return { ok: false, error: `${label}必须为整数` }
  }
  return { ok: true, value: num }
}

async function handleSaveBasic(): Promise<void> {
  if (!course.value) return
  basicError.value = ''
  pageNotice.value = ''

  const cleanName = basicForm.name.trim()
  if (!cleanName) {
    basicError.value = '课程名称不能为空'
    return
  }

  const sortParsed = parseOptionalInt(basicForm.sort, '排序')
  if (!sortParsed.ok || sortParsed.value === null) {
    basicError.value = sortParsed.ok ? '排序必须为整数' : sortParsed.error
    return
  }

  const passParsed = parseOptionalInt(basicForm.pass_pct, '及格线')
  if (!passParsed.ok) {
    basicError.value = passParsed.error
    return
  }
  if (passParsed.value !== null && (passParsed.value < 1 || passParsed.value > 100)) {
    basicError.value = '及格线必须在 1 到 100 之间（%）'
    return
  }

  const drawParsed = parseOptionalInt(basicForm.draw_count, '抽题数')
  if (!drawParsed.ok) {
    basicError.value = drawParsed.error
    return
  }
  if (drawParsed.value !== null && drawParsed.value < 1) {
    basicError.value = '抽题数至少为 1'
    return
  }

  const durParsed = parseOptionalInt(basicForm.duration_min, '考试时长')
  if (!durParsed.ok) {
    basicError.value = durParsed.error
    return
  }
  if (durParsed.value !== null && (durParsed.value < 1 || durParsed.value > 300)) {
    basicError.value = '考试时长必须在 1 到 300 分钟之间'
    return
  }

  basicSaving.value = true
  try {
    const updated = await apiPatch<CourseRecord>(`/api/admin/courses/${course.value.id}`, {
      name: cleanName,
      sort: sortParsed.value,
      pass_pct: passParsed.value,
      draw_count: drawParsed.value,
      duration_min: durParsed.value,
      relearn_mode: basicForm.relearn_mode,
      reveal_policy: basicForm.reveal_policy,
    })
    course.value = updated
    syncFormsFromCourse(updated)
    pageNotice.value = '课程基本设置已保存'
  } catch (err) {
    basicError.value = getErrorMessage(err, '保存课程设置失败')
  } finally {
    basicSaving.value = false
  }
}

async function handleBlockerJump(blocker: TranslatedBlocker): Promise<void> {
  if (blocker.target.kind === 'route') {
    await router.push({ path: blocker.target.path, query: blocker.target.query })
    return
  }
  activeTab.value = blocker.target.tab
  if (blocker.target.focusId) {
    const targetId = blocker.target.focusId
    await nextTick()
    const el = document.getElementById(targetId)
    if (el) {
      el.focus()
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
  }
}

async function handlePublishCourse(): Promise<void> {
  if (!course.value) return
  publishBusy.value = true
  pageError.value = ''
  pageNotice.value = ''
  try {
    const updated = await apiPost<CourseRecord>(`/api/admin/courses/${course.value.id}/publish`)
    course.value = updated
    syncFormsFromCourse(updated)
    pageNotice.value = `课程「${updated.name}」已成功发布！`
  } catch (err) {
    pageError.value = getErrorMessage(err, '发布课程失败')
    await loadCourse()
  } finally {
    publishBusy.value = false
  }
}

async function confirmUnpublishCourse(): Promise<void> {
  if (!course.value) return
  unpublishConfirmOpen.value = false
  publishBusy.value = true
  pageError.value = ''
  pageNotice.value = ''
  try {
    const updated = await apiPost<CourseRecord>(`/api/admin/courses/${course.value.id}/unpublish`)
    course.value = updated
    syncFormsFromCourse(updated)
    pageNotice.value = `课程「${updated.name}」已下线`
  } catch (err) {
    pageError.value = getErrorMessage(err, '下线课程失败')
  } finally {
    publishBusy.value = false
  }
}

// Targets editor
function addAllStaffTargetRow(): void {
  targetRows.value.push({
    key: targetRowSeq++,
    branch: '',
    team: '',
    board: '',
  })
}

function addConditionTargetRow(): void {
  targetRows.value.push({
    key: targetRowSeq++,
    branch: '',
    team: '',
    board: '',
  })
}

function removeTargetRow(key: number): void {
  targetRows.value = targetRows.value.filter((row) => row.key !== key)
}

async function handleSaveTargets(): Promise<void> {
  if (!course.value) return
  targetsError.value = ''
  pageNotice.value = ''

  for (let i = 0; i < targetRows.value.length; i++) {
    const row = targetRows.value[i]!
    if (row.team.trim() && !row.branch.trim()) {
      targetsError.value = `第 ${i + 1} 行：指定队伍时必须同时指定分校`
      return
    }
  }

  targetsSaving.value = true
  try {
    const payload = {
      targets: targetRows.value.map((r) => ({
        branch: r.branch.trim() || null,
        team: r.team.trim() || null,
        board: r.board || null,
      })),
    }
    const res = await apiPut<CourseTargetsResponse>(
      `/api/admin/courses/${course.value.id}/targets`,
      payload,
    )
    course.value.targets = res.targets
    course.value.matched_coach_count = res.matched_coach_count
    // Refresh course so publish_blockers updates immediately
    await loadCourse()
    pageNotice.value = `必修范围已保存，当前匹配 ${res.matched_coach_count} 位可登录教练`
  } catch (err) {
    targetsError.value = getErrorMessage(err, '保存必修范围失败')
  } finally {
    targetsSaving.value = false
  }
}

// Categories manager
async function handleAddCategory(): Promise<void> {
  if (!course.value) return
  categoryError.value = ''
  pageNotice.value = ''
  const cleanName = newCatName.value.trim()
  if (!cleanName) {
    categoryError.value = '请输入类别名称'
    return
  }
  const sortStr = String(newCatSort.value ?? '').trim()
  const sortNum = Number(sortStr === '' ? '0' : sortStr)
  if (!Number.isInteger(sortNum)) {
    categoryError.value = '排序必须为整数'
    return
  }

  addingCategory.value = true
  try {
    await apiPost<CourseCategoryRecord>(`/api/admin/courses/${course.value.id}/categories`, {
      name: cleanName,
      sort: sortNum,
    })
    newCatName.value = ''
    newCatSort.value = '0'
    pageNotice.value = `已添加类别「${cleanName}」`
    await loadCategories()
  } catch (err) {
    categoryError.value = getErrorMessage(err, '新增类别失败')
  } finally {
    addingCategory.value = false
  }
}

function openEditCategory(cat: CourseCategoryRecord): void {
  editingCategory.value = cat
  editCatForm.name = cat.name
  editCatForm.sort = String(cat.sort)
  editCatForm.active = cat.active
  categoryError.value = ''
}

async function handleSaveCategoryEdit(): Promise<void> {
  if (!editingCategory.value) return
  categoryError.value = ''
  const cleanName = editCatForm.name.trim()
  if (!cleanName) {
    categoryError.value = '类别名称不能为空'
    return
  }
  const sortStr = String(editCatForm.sort ?? '').trim()
  const sortNum = Number(sortStr)
  if (!sortStr || !Number.isInteger(sortNum)) {
    categoryError.value = '排序必须为整数'
    return
  }

  savingCategory.value = true
  try {
    await apiPatch<CourseCategoryRecord>(`/api/admin/categories/${editingCategory.value.id}`, {
      name: cleanName,
      sort: sortNum,
      active: editCatForm.active,
    })
    editingCategory.value = null
    pageNotice.value = `已更新类别「${cleanName}」`
    await loadCategories()
  } catch (err) {
    categoryError.value = getErrorMessage(err, '更新类别失败')
  } finally {
    savingCategory.value = false
  }
}

async function handleToggleCategoryActive(cat: CourseCategoryRecord): Promise<void> {
  categoryError.value = ''
  pageNotice.value = ''
  try {
    await apiPatch<CourseCategoryRecord>(`/api/admin/categories/${cat.id}`, {
      active: !cat.active,
    })
    pageNotice.value = `已${cat.active ? '停用' : '启用'}类别「${cat.name}」`
    await loadCategories()
  } catch (err) {
    categoryError.value = getErrorMessage(err, '更新类别状态失败')
  }
}

async function handleDeleteCategory(cat: CourseCategoryRecord): Promise<void> {
  categoryError.value = ''
  pageNotice.value = ''
  try {
    await apiDelete(`/api/admin/categories/${cat.id}`)
    pageNotice.value = `已删除类别「${cat.name}」`
    await loadCategories()
  } catch (err) {
    categoryError.value = getErrorMessage(err, '删除类别失败')
  }
}

function switchTab(tab: DetailTab): void {
  activeTab.value = tab
  if (tab === 'categories') {
    void loadCategories()
  } else if (tab === 'materials') {
    void loadMaterials()
  } else if (tab === 'questions') {
    void loadQuestions()
  }
}

function materialStatusLabel(status: string): string {
  const map: Record<string, string> = {
    published: '已发布',
    ready: '待发布',
    queued: '排队转码',
    transcoding: '转码中',
    failed: '转码失败',
    archived: '已下架',
  }
  return map[status] ?? status
}

function questionTypeLabel(type: string): string {
  if (type === 'single') return '单选'
  if (type === 'multiple') return '多选'
  if (type === 'judge') return '判断'
  return type
}

function questionStatusLabel(status: string): string {
  if (status === 'active') return '已启用'
  if (status === 'pending_review') return '待审核'
  if (status === 'disabled') return '已停用'
  return status
}

watch(
  () => route.params.id,
  () => {
    void loadCourse()
    void loadCategories()
  },
)

onMounted(() => {
  void loadCourse()
  void loadCategories()
})
</script>

<template>
  <div>
    <div v-if="loading && !course" class="card loading-state">正在加载课程信息…</div>

    <div v-else-if="pageError && !course" class="card">
      <div class="alert alert-error">{{ pageError }}</div>
      <RouterLink to="/courses" class="btn">返回课程列表</RouterLink>
    </div>

    <template v-else-if="course">
      <!-- Top Course Header Card -->
      <div class="card">
        <div class="card-header" style="margin-bottom: 0">
          <div>
            <div style="margin-bottom: 6px">
              <RouterLink to="/courses" style="font-size: 13px">← 返回课程列表</RouterLink>
            </div>
            <div style="display: flex; align-items: center; gap: 10px">
              <h2 style="margin: 0; font-size: 20px" data-testid="course-detail-name">
                {{ course.name }}
              </h2>
              <span
                class="badge"
                :class="course.published ? 'badge-success' : 'badge-neutral'"
                data-testid="course-publish-status"
              >
                {{ course.published ? '已发布' : '未发布' }}
              </span>
            </div>
            <p class="section-desc" style="margin-top: 6px">
              有效及格线：{{ course.effective_pass_pct !== null ? `${course.effective_pass_pct}%` : '未设置' }}
              · 抽题数：{{ course.draw_count !== null ? `${course.draw_count} 题` : '未设置' }}（题库已启用 {{ course.active_question_count }} 题）
              · 时长：{{ course.duration_min !== null ? `${course.duration_min} 分钟` : '未设置' }}
              · 必修范围匹配：{{ course.matched_coach_count }} 人
              <span v-if="course.published_at"> · 发布于 {{ formatDateTime(course.published_at) }}</span>
            </p>
          </div>

          <div class="toolbar-actions">
            <button type="button" class="btn" :disabled="loading" @click="loadCourse">
              刷新检查
            </button>
            <button
              v-if="!course.published"
              type="button"
              class="btn btn-primary"
              :disabled="publishBusy || course.publish_blockers.length > 0"
              data-testid="publish-course-btn"
              @click="handlePublishCourse"
            >
              {{ publishBusy ? '发布中…' : '发布课程' }}
            </button>
            <button
              v-else
              type="button"
              class="btn btn-danger-outline"
              :disabled="publishBusy"
              data-testid="unpublish-course-btn"
              @click="unpublishConfirmOpen = true"
            >
              {{ publishBusy ? '处理中…' : '下线课程' }}
            </button>
          </div>
        </div>
      </div>

      <div v-if="pageNotice" class="alert alert-success" role="status" style="margin-top: 16px">
        {{ pageNotice }}
      </div>
      <div v-if="pageError" class="alert alert-error" role="alert" style="margin-top: 16px">
        {{ pageError }}
      </div>

      <!-- Publish Blockers Checklist -->
      <div
        v-if="translatedBlockers.length > 0"
        class="alert alert-error"
        style="margin-top: 16px"
        data-testid="publish-blockers-panel"
      >
        <div style="font-weight: 700; font-size: 14px">
          发布前检查：还差 {{ translatedBlockers.length }} 项条件未满足，补齐后方可发布
        </div>
        <ul class="blocker-list">
          <li
            v-for="blocker in translatedBlockers"
            :key="blocker.code"
            class="blocker-item"
            :data-testid="`blocker-item-${blocker.code}`"
          >
            <div>
              <span class="blocker-text">{{ blocker.message }}</span>
              <RouterLink
                v-if="blocker.secondaryRoute"
                :to="blocker.secondaryRoute.path"
                style="margin-left: 10px; font-size: 12px"
              >
                {{ blocker.secondaryRoute.label }}
              </RouterLink>
            </div>
            <button
              type="button"
              class="btn btn-sm"
              :data-testid="`blocker-jump-${blocker.code}`"
              @click="handleBlockerJump(blocker)"
            >
              → {{ blocker.actionLabel }}
            </button>
          </li>
        </ul>
      </div>

      <div
        v-else-if="!course.published"
        class="alert alert-success"
        style="margin-top: 16px"
        data-testid="publish-ready-banner"
      >
        全部发布条件已满足，现在可以点击右上角「发布课程」向必修教练开放。
      </div>

      <!-- Non-blocking Warnings -->
      <div
        v-for="(warn, idx) in translatedWarnings"
        :key="`warn-${idx}`"
        class="alert alert-warning"
        style="margin-top: 12px"
        data-testid="course-warning-banner"
      >
        {{ warn }}
      </div>

      <!-- Main Tabs Card -->
      <div class="card" style="margin-top: 16px">
        <div class="tab-bar" role="tablist">
          <button
            type="button"
            class="tab-btn"
            :class="{ 'is-active': activeTab === 'basic' }"
            data-testid="tab-basic"
            @click="switchTab('basic')"
          >
            基本设置
          </button>
          <button
            type="button"
            class="tab-btn"
            :class="{ 'is-active': activeTab === 'categories' }"
            data-testid="tab-categories"
            @click="switchTab('categories')"
          >
            类别管理（{{ categories.length }}）
          </button>
          <button
            type="button"
            class="tab-btn"
            :class="{ 'is-active': activeTab === 'targets' }"
            data-testid="tab-targets"
            @click="switchTab('targets')"
          >
            必修范围（{{ course.targets.length }}）
          </button>
          <button
            type="button"
            class="tab-btn"
            :class="{ 'is-active': activeTab === 'materials' }"
            data-testid="tab-materials"
            @click="switchTab('materials')"
          >
            资料
          </button>
          <button
            type="button"
            class="tab-btn"
            :class="{ 'is-active': activeTab === 'questions' }"
            data-testid="tab-questions"
            @click="switchTab('questions')"
          >
            题目（已启用 {{ course.active_question_count }}）
          </button>
        </div>

        <!-- Tab 1: Basic Settings -->
        <div v-if="activeTab === 'basic'" data-testid="panel-basic">
          <div v-if="basicError" class="alert alert-error" role="alert" data-testid="basic-error">
            {{ basicError }}
          </div>

          <form @submit.prevent="handleSaveBasic">
            <div class="form-grid">
              <div class="form-field">
                <label class="form-label" for="course-name">
                  课程名称<span class="required-mark">*</span>
                </label>
                <input
                  id="course-name"
                  v-model="basicForm.name"
                  type="text"
                  class="input"
                  :disabled="basicSaving"
                />
              </div>

              <div class="form-field">
                <label class="form-label" for="course-sort">排序</label>
                <input
                  id="course-sort"
                  v-model="basicForm.sort"
                  type="number"
                  step="1"
                  class="input"
                  :disabled="basicSaving"
                />
              </div>

              <div class="form-field">
                <label class="form-label" for="course-pass-pct">及格线（单位：%）</label>
                <input
                  id="course-pass-pct"
                  v-model="basicForm.pass_pct"
                  type="number"
                  min="1"
                  max="100"
                  step="1"
                  class="input"
                  placeholder="1 ~ 100，留空则沿用全局及格线"
                  :disabled="basicSaving"
                  data-testid="course-pass-pct-input"
                />
                <span class="form-hint">
                  按答对题数百分比判定及格（整数运算，不四舍五入）。
                  <RouterLink to="/settings">查看全局及格线设置</RouterLink>
                </span>
              </div>

              <div class="form-field">
                <label class="form-label" for="course-draw-count">每次考试抽题数</label>
                <input
                  id="course-draw-count"
                  v-model="basicForm.draw_count"
                  type="number"
                  min="1"
                  step="1"
                  class="input"
                  placeholder="请输入正整数"
                  :disabled="basicSaving"
                  data-testid="course-draw-count-input"
                />
                <span class="form-hint" data-testid="draw-count-hint">
                  题库共 {{ course.active_question_count }} 题，最多可抽 {{ course.active_question_count }} 题
                </span>
                <span v-if="localDrawOverHalf" style="font-size: 12px; color: var(--warning)">
                  提示：超过启用题数的一半，重考题目重复率会较高（不拦截保存或发布）
                </span>
              </div>

              <div class="form-field">
                <label class="form-label" for="course-duration-min">考试时长（分钟）</label>
                <input
                  id="course-duration-min"
                  v-model="basicForm.duration_min"
                  type="number"
                  min="1"
                  max="300"
                  step="1"
                  class="input"
                  placeholder="1 ~ 300 分钟"
                  :disabled="basicSaving"
                  data-testid="course-duration-min-input"
                />
              </div>

              <div class="form-field">
                <label class="form-label" for="course-relearn-mode">未及格重学模式</label>
                <select
                  id="course-relearn-mode"
                  v-model="basicForm.relearn_mode"
                  class="select"
                  :disabled="basicSaving"
                >
                  <option value="linked">按错题所属类别重学（推荐）</option>
                  <option value="full">重学整门课程全部已发布资料</option>
                </select>
              </div>

              <div class="form-field">
                <label class="form-label" for="course-reveal-policy">答案公布策略</label>
                <select
                  id="course-reveal-policy"
                  v-model="basicForm.reveal_policy"
                  class="select"
                  :disabled="basicSaving"
                >
                  <option value="after_pass">及格后公布正确答案与解析（默认）</option>
                  <option value="on_fail">未及格场次公布正确答案与解析</option>
                </select>
              </div>
            </div>

            <div class="toolbar-actions" style="margin-top: 12px">
              <button
                type="submit"
                class="btn btn-primary"
                :disabled="basicSaving"
                data-testid="save-course-basic-btn"
              >
                {{ basicSaving ? '保存中…' : '保存基本设置' }}
              </button>
            </div>
          </form>
        </div>

        <!-- Tab 2: Categories -->
        <div v-else-if="activeTab === 'categories'" data-testid="panel-categories">
          <div v-if="categoryError" class="alert alert-error" role="alert">
            {{ categoryError }}
          </div>

          <form
            style="display: flex; gap: 10px; align-items: flex-end; margin-bottom: 16px; flex-wrap: wrap"
            @submit.prevent="handleAddCategory"
          >
            <div class="filter-field" style="min-width: 240px">
              <label for="new-cat-name">新增类别名称</label>
              <input
                id="new-cat-name"
                v-model="newCatName"
                type="text"
                class="input"
                placeholder="例如：儿童教学法"
                :disabled="addingCategory"
              />
            </div>
            <div class="filter-field" style="min-width: 100px">
              <label for="new-cat-sort">排序</label>
              <input
                id="new-cat-sort"
                v-model="newCatSort"
                type="number"
                step="1"
                class="input"
                :disabled="addingCategory"
              />
            </div>
            <button type="submit" class="btn btn-primary" :disabled="addingCategory">
              {{ addingCategory ? '添加中…' : '添加类别' }}
            </button>
          </form>

          <div v-if="categoriesLoading" class="loading-state">正在加载类别…</div>
          <div v-else-if="categories.length === 0" class="empty-state">暂无类别</div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width: 80px">排序</th>
                  <th>类别名称</th>
                  <th>状态</th>
                  <th>资料数</th>
                  <th>题目数</th>
                  <th style="width: 220px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="cat in categories" :key="cat.id">
                  <td class="mono">{{ cat.sort }}</td>
                  <td><strong>{{ cat.name }}</strong></td>
                  <td>
                    <span class="badge" :class="cat.active ? 'badge-success' : 'badge-neutral'">
                      {{ cat.active ? '启用' : '停用' }}
                    </span>
                  </td>
                  <td class="mono">{{ cat.material_count }}</td>
                  <td class="mono">{{ cat.question_count }}</td>
                  <td>
                    <div class="table-actions">
                      <button type="button" class="btn btn-sm" @click="openEditCategory(cat)">
                        编辑
                      </button>
                      <button type="button" class="btn btn-sm" @click="handleToggleCategoryActive(cat)">
                        {{ cat.active ? '停用' : '启用' }}
                      </button>
                      <button
                        type="button"
                        class="btn btn-sm btn-danger-outline"
                        @click="handleDeleteCategory(cat)"
                      >
                        删除
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="form-hint" style="margin-top: 10px">
            说明：已被资料、题目或历史考试引用的类别不可删除（将返回引用保护提示），可改为停用。
          </p>
        </div>

        <!-- Tab 3: Targets -->
        <div v-else-if="activeTab === 'targets'" data-testid="panel-targets">
          <div class="alert alert-info" style="display: flex; align-items: center; justify-content: space-between">
            <div>
              <strong>当前匹配可登录教练人数：</strong>
              <span data-testid="matched-coach-count" style="font-size: 16px; font-weight: 700">
                {{ course.matched_coach_count }} 人
              </span>
            </div>
            <span style="font-size: 12px">
              每行内各条件同时满足，多行满足任一即必修；三项全空 = 全员必修；双修教练同时匹配单板和双板
            </span>
          </div>

          <div v-if="targetsError" class="alert alert-error" role="alert">
            {{ targetsError }}
          </div>

          <div class="toolbar-actions" style="margin-bottom: 12px">
            <button
              type="button"
              class="btn"
              data-testid="add-all-staff-target-btn"
              @click="addAllStaffTargetRow"
            >
              + 添加全员必修行
            </button>
            <button
              type="button"
              class="btn"
              data-testid="add-condition-target-btn"
              @click="addConditionTargetRow"
            >
              + 添加条件行
            </button>
          </div>

          <div v-if="targetRows.length === 0" class="empty-state" style="border: 1px dashed var(--border-strong); border-radius: var(--radius-md)">
            尚未设置任何必修范围。请点击上方按钮添加「全员必修」或指定分校 / 队伍 / 板型条件。
          </div>

          <div v-else class="table-wrap" style="margin-bottom: 16px">
            <table class="data-table">
              <thead>
                <tr>
                  <th>分校（留空为不限）</th>
                  <th>队伍（留空为不限，填队伍须同时填分校）</th>
                  <th>板型</th>
                  <th style="width: 100px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(row, idx) in targetRows" :key="row.key">
                  <td>
                    <input
                      v-model="row.branch"
                      type="text"
                      class="input"
                      style="width: 100%"
                      placeholder="留空 = 全部分校"
                      :data-testid="`target-branch-${idx}`"
                    />
                  </td>
                  <td>
                    <input
                      v-model="row.team"
                      type="text"
                      class="input"
                      style="width: 100%"
                      placeholder="留空 = 全部队伍"
                      :data-testid="`target-team-${idx}`"
                    />
                  </td>
                  <td>
                    <select
                      v-model="row.board"
                      class="select"
                      style="width: 100%"
                      :data-testid="`target-board-${idx}`"
                    >
                      <option value="">不限板型</option>
                      <option value="snowboard">单板（含双修）</option>
                      <option value="ski">双板（含双修）</option>
                    </select>
                  </td>
                  <td>
                    <button
                      type="button"
                      class="btn btn-sm btn-danger-outline"
                      @click="removeTargetRow(row.key)"
                    >
                      删除
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <button
            type="button"
            class="btn btn-primary"
            :disabled="targetsSaving"
            data-testid="save-targets-btn"
            @click="handleSaveTargets"
          >
            {{ targetsSaving ? '保存中…' : '保存必修范围' }}
          </button>
        </div>

        <!-- Tab 4: Materials summary -->
        <div v-else-if="activeTab === 'materials'" data-testid="panel-materials">
          <div class="page-toolbar">
            <span class="section-desc">
              本课程资料概览（共 {{ materials.length }} 份）。上传视频、编写图文、预览与发布请前往资料管理。
            </span>
            <RouterLink
              :to="`/materials?course_id=${course.id}`"
              class="btn btn-primary"
              data-testid="goto-course-materials-btn"
            >
              前往资料管理
            </RouterLink>
          </div>

          <div v-if="materialsLoading" class="loading-state">正在加载课程资料…</div>
          <div v-else-if="materials.length === 0" class="empty-state">
            本课程尚未添加任何资料
          </div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>标题</th>
                  <th>类型</th>
                  <th>状态</th>
                  <th>时长</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="mat in materials" :key="mat.id">
                  <td><strong>{{ mat.title }}</strong></td>
                  <td>{{ mat.type === 'video' ? '视频' : '图文' }}</td>
                  <td>
                    <span
                      class="badge"
                      :class="mat.status === 'published' ? 'badge-success' : 'badge-neutral'"
                    >
                      {{ materialStatusLabel(mat.status) }}
                    </span>
                  </td>
                  <td class="mono">{{ mat.duration_sec ? formatDuration(mat.duration_sec) : '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Tab 5: Questions summary -->
        <div v-else-if="activeTab === 'questions'" data-testid="panel-questions">
          <div class="page-toolbar">
            <span class="section-desc">
              本课程题目概览（已加载 {{ questions.length }} 题，已启用 {{ course.active_question_count }} 题）。导入、编辑与审核请前往题库管理。
            </span>
            <RouterLink
              :to="`/questions?course_id=${course.id}`"
              class="btn btn-primary"
              data-testid="goto-course-questions-btn"
            >
              前往题库管理
            </RouterLink>
          </div>

          <div v-if="questionsLoading" class="loading-state">正在加载课程题目…</div>
          <div v-else-if="questions.length === 0" class="empty-state">
            本课程尚未导入任何题目
          </div>
          <div v-else class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th style="width: 70px">题型</th>
                  <th>题干</th>
                  <th style="width: 120px">类别</th>
                  <th style="width: 90px">状态</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="q in questions" :key="q.id">
                  <td>{{ questionTypeLabel(q.type) }}</td>
                  <td>{{ q.stem }}</td>
                  <td>{{ q.category_name || `#${q.category_id}` }}</td>
                  <td>
                    <span
                      class="badge"
                      :class="q.status === 'active' ? 'badge-success' : 'badge-warning'"
                    >
                      {{ questionStatusLabel(q.status) }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- Edit Category Modal -->
      <div
        v-if="editingCategory"
        class="modal-backdrop"
        role="dialog"
        aria-modal="true"
      >
        <div class="modal-card">
          <div class="modal-header">
            <h3 class="modal-title">编辑类别</h3>
            <button type="button" class="modal-close" aria-label="关闭" @click="editingCategory = null">
              ×
            </button>
          </div>

          <form @submit.prevent="handleSaveCategoryEdit">
            <div class="form-field">
              <label class="form-label" for="edit-cat-name">类别名称</label>
              <input id="edit-cat-name" v-model="editCatForm.name" type="text" class="input" :disabled="savingCategory" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-cat-sort">排序</label>
              <input id="edit-cat-sort" v-model="editCatForm.sort" type="number" step="1" class="input" :disabled="savingCategory" />
            </div>

            <div class="form-field">
              <label class="checkbox-label">
                <input v-model="editCatForm.active" type="checkbox" :disabled="savingCategory" />
                启用该类别
              </label>
            </div>

            <div class="modal-actions">
              <button type="button" class="btn" :disabled="savingCategory" @click="editingCategory = null">
                取消
              </button>
              <button type="submit" class="btn btn-primary" :disabled="savingCategory">
                {{ savingCategory ? '保存中…' : '保存' }}
              </button>
            </div>
          </form>
        </div>
      </div>

      <!-- Unpublish Confirm Modal -->
      <div
        v-if="unpublishConfirmOpen"
        class="modal-backdrop"
        role="dialog"
        aria-modal="true"
      >
        <div class="modal-card">
          <div class="modal-header">
            <h3 class="modal-title">确认下线课程</h3>
            <button type="button" class="modal-close" aria-label="关闭" @click="unpublishConfirmOpen = false">
              ×
            </button>
          </div>

          <p>
            确定要下线课程「<strong>{{ course.name }}</strong>」吗？下线后教练将看不到此课程，但正在进行中的考试不受影响。
          </p>

          <div class="modal-actions">
            <button type="button" class="btn" @click="unpublishConfirmOpen = false">取消</button>
            <button type="button" class="btn btn-danger" @click="confirmUnpublishCourse">
              确认下线
            </button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
