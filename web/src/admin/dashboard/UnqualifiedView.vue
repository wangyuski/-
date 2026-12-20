<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatPct } from '../../shared/format'
import { adminAuth, formatAdminScope, isSuperAdmin } from '../state/auth'
import type { CourseRecord, PaginatedResponse } from '../types'
import { downloadApiFile } from '../utils/download'
import type { CourseOption, UnqualifiedCoachItem, UnqualifiedListResponse } from './types'

const route = useRoute()

const courses = ref<CourseOption[]>([])
const loading = ref(false)
const exporting = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')

const items = ref<UnqualifiedCoachItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const fullPhoneExport = ref(false)

const filters = reactive({
  course_id: '',
  branch: '',
  team: '',
  stage: '',
  q: '',
})

const superAdmin = computed(() => isSuperAdmin())
const canFilterBranch = computed(() => isSuperAdmin())
const canFilterTeam = computed(
  () => adminAuth.user?.role === 'admin' || adminAuth.user?.role === 'branch_head',
)
const scopeLabel = computed(() => formatAdminScope(adminAuth.user))
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const hasSelectedCourse = computed(() => {
  const num = Number(filters.course_id)
  return Number.isInteger(num) && num > 0
})

function stageLabel(stage: string): string {
  switch (stage) {
    case 'learning':
      return '学习中'
    case 'exam_ready':
      return '可以考试'
    case 'in_exam':
      return '考试中'
    case 'relearning':
      return '需要重学'
    default:
      return stage
  }
}

function stageBadgeClass(stage: string): string {
  switch (stage) {
    case 'relearning':
      return 'badge-warning'
    case 'exam_ready':
      return 'badge-primary'
    case 'in_exam':
      return 'badge-danger'
    default:
      return 'badge-neutral'
  }
}

function buildQueryParams(includePagination = true): URLSearchParams {
  const params = new URLSearchParams()
  params.set('course_id', String(Number(filters.course_id)))
  if (canFilterBranch.value && filters.branch.trim()) {
    params.set('branch', filters.branch.trim())
  }
  if (canFilterTeam.value && filters.team.trim()) {
    params.set('team', filters.team.trim())
  }
  if (filters.stage) {
    params.set('stage', filters.stage)
  }
  if (filters.q.trim()) {
    params.set('q', filters.q.trim())
  }
  if (includePagination) {
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))
  }
  return params
}

async function loadCourseOptions(): Promise<void> {
  if (isSuperAdmin()) {
    try {
      const res = await apiGet<PaginatedResponse<CourseRecord>>(
        '/api/admin/courses?page=1&page_size=100',
      )
      courses.value = res.items.map((c) => ({ id: c.id, name: c.name }))
    } catch {
      courses.value = []
    }
    return
  }

  try {
    const res = await apiGet<
      PaginatedResponse<{ course_id: number; course_name: string }>
    >('/api/admin/exams?page=1&page_size=100&include_voided=true')
    const map = new Map<number, string>()
    for (const item of res.items) {
      if (!map.has(item.course_id)) {
        map.set(item.course_id, item.course_name)
      }
    }
    courses.value = Array.from(map.entries())
      .map(([id, name]) => ({ id, name }))
      .sort((a, b) => a.id - b.id)
  } catch {
    courses.value = []
  }
}

async function loadUnqualified(): Promise<void> {
  errorMessage.value = ''
  if (!hasSelectedCourse.value) {
    items.value = []
    total.value = 0
    return
  }

  loading.value = true
  try {
    const qs = buildQueryParams(true).toString()
    const res = await apiGet<UnqualifiedListResponse>(`/api/admin/unqualified?${qs}`)
    items.value = res.items
    total.value = res.total
    page.value = res.page
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载未过关名单失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  page.value = 1
  void loadUnqualified()
}

function handleReset(): void {
  filters.branch = ''
  filters.team = ''
  filters.stage = ''
  filters.q = ''
  page.value = 1
  void loadUnqualified()
}

function goToPage(target: number): void {
  if (target < 1 || target > totalPages.value || target === page.value) return
  page.value = target
  void loadUnqualified()
}

async function handleExport(): Promise<void> {
  if (!hasSelectedCourse.value) {
    errorMessage.value = '请先选择课程再导出未过关名单'
    return
  }
  exporting.value = true
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const params = buildQueryParams(false)
    if (superAdmin.value && fullPhoneExport.value) {
      params.set('full_phone', 'true')
    }
    const filename = await downloadApiFile(
      `/api/admin/export/unqualified.xlsx?${params.toString()}`,
      { fallbackFilename: 'unqualified.xlsx' },
    )
    noticeMessage.value = `已导出：${filename}`
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '导出未过关名单失败')
  } finally {
    exporting.value = false
  }
}

onMounted(async () => {
  const qCourseId = typeof route.query.course_id === 'string' ? route.query.course_id.trim() : ''
  if (qCourseId && /^\d+$/.test(qCourseId)) {
    filters.course_id = qCourseId
  }
  await loadCourseOptions()
  if (hasSelectedCourse.value) {
    await loadUnqualified()
  }
})
</script>

<template>
  <div data-testid="unqualified-page">
    <div class="page-toolbar">
      <div>
        <span class="badge badge-neutral">查询范围：{{ scopeLabel }}</span>
        <span v-if="hasSelectedCourse" style="margin-left: 10px; font-size: 13px; color: var(--text-secondary)">
          共 {{ total }} 人尚未过关
        </span>
      </div>

      <div class="toolbar-actions">
        <label
          v-if="superAdmin"
          class="checkbox-label"
          data-testid="unqualified-full-phone-wrap"
        >
          <input
            v-model="fullPhoneExport"
            type="checkbox"
            data-testid="unqualified-full-phone-checkbox"
          />
          导出完整手机号（写审计日志）
        </label>
        <button
          type="button"
          class="btn btn-primary"
          :disabled="!hasSelectedCourse || exporting"
          data-testid="unqualified-export-btn"
          @click="handleExport"
        >
          {{ exporting ? '导出中…' : '导出未过关 Excel' }}
        </button>
      </div>
    </div>

    <!-- Filter Bar -->
    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field" style="min-width: 220px">
        <label for="unq-course">选择课程（必选）</label>
        <select
          v-if="courses.length > 0"
          id="unq-course"
          v-model="filters.course_id"
          class="select"
          data-testid="unqualified-course-select"
          @change="handleSearch"
        >
          <option value="">— 请选择课程 —</option>
          <option v-for="c in courses" :key="c.id" :value="String(c.id)">
            {{ c.name }}
          </option>
        </select>
        <input
          v-else
          id="unq-course"
          v-model="filters.course_id"
          type="number"
          min="1"
          step="1"
          class="input"
          placeholder="输入课程 ID"
          data-testid="unqualified-course-input"
        />
      </div>

      <div v-if="canFilterBranch" class="filter-field">
        <label for="unq-branch">分校</label>
        <input
          id="unq-branch"
          v-model="filters.branch"
          type="text"
          class="input"
          placeholder="全部分校"
        />
      </div>

      <div v-if="canFilterTeam" class="filter-field">
        <label for="unq-team">队伍</label>
        <input
          id="unq-team"
          v-model="filters.team"
          type="text"
          class="input"
          placeholder="全部队伍"
        />
      </div>

      <div class="filter-field">
        <label for="unq-stage">学习阶段</label>
        <select id="unq-stage" v-model="filters.stage" class="select">
          <option value="">全部阶段</option>
          <option value="learning">学习中</option>
          <option value="exam_ready">可以考试</option>
          <option value="in_exam">考试中</option>
          <option value="relearning">需要重学</option>
        </select>
      </div>

      <div class="filter-field" style="min-width: 180px">
        <label for="unq-q">关键词</label>
        <input
          id="unq-q"
          v-model="filters.q"
          type="text"
          class="input"
          placeholder="姓名 / 编号 / 手机号"
        />
      </div>

      <div class="toolbar-actions">
        <button type="submit" class="btn btn-primary" :disabled="!hasSelectedCourse || loading">
          查询
        </button>
        <button type="button" class="btn" :disabled="loading" @click="handleReset">
          重置
        </button>
      </div>
    </form>

    <div v-if="noticeMessage" class="alert alert-success" role="status">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <div
      v-if="!hasSelectedCourse"
      class="card empty-state"
      data-testid="unqualified-select-course-prompt"
    >
      请先在上方选择一门课程，再查看该课程的未过关教练名单。
    </div>

    <div v-else-if="loading && items.length === 0" class="card loading-state">
      正在加载未过关名单…
    </div>

    <div v-else class="table-wrap">
      <div v-if="items.length === 0" class="empty-state">
        当前筛选条件下所有必修教练均已过关，或暂无必修人员。
      </div>

      <table v-else class="data-table" data-testid="unqualified-table">
        <thead>
          <tr>
            <th>姓名</th>
            <th>手机号</th>
            <th>分校</th>
            <th>队伍</th>
            <th>当前阶段</th>
            <th>历史最高分</th>
            <th>已考次数</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in items" :key="row.coach_id" :data-testid="`unq-row-${row.coach_id}`">
            <td><strong>{{ row.name }}</strong></td>
            <td class="mono">{{ row.phone_masked ?? '—' }}</td>
            <td>{{ row.branch }}</td>
            <td>{{ row.team || '—' }}</td>
            <td>
              <span class="badge" :class="stageBadgeClass(row.stage)">
                {{ stageLabel(row.stage) }}
              </span>
            </td>
            <td>{{ row.best_pct !== null ? formatPct(row.best_pct) : '—' }}</td>
            <td>{{ row.attempts }}</td>
          </tr>
        </tbody>
      </table>

      <div v-if="total > 0" class="pagination-bar">
        <span>共 {{ total }} 条，第 {{ page }} / {{ totalPages }} 页</span>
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
  </div>
</template>
