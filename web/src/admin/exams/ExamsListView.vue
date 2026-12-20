<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime, formatPct } from '../../shared/format'
import { adminAuth, formatAdminScope, isSuperAdmin } from '../state/auth'
import type { CourseRecord, PaginatedResponse } from '../types'
import { downloadApiFile } from '../utils/download'
import type { AdminExamListItem, AdminExamListResponse } from './types'

interface CourseOption {
  id: number
  name: string
}

const courses = ref<CourseOption[]>([])
const exams = ref<AdminExamListItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const exporting = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')
const fullPhoneExport = ref(false)

const filters = reactive({
  course_id: '',
  branch: '',
  team: '',
  passed: '',
  submit_reason: '',
  include_voided: true,
  from: '',
  to: '',
  q: '',
})

const superAdmin = computed(() => isSuperAdmin())
const canFilterBranch = computed(() => isSuperAdmin())
const canFilterTeam = computed(
  () => adminAuth.user?.role === 'admin' || adminAuth.user?.role === 'branch_head',
)
const scopeLabel = computed(() => formatAdminScope(adminAuth.user))
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

function submitReasonLabel(reason: string | null): string {
  if (reason === 'manual') return '手动交卷'
  if (reason === 'timeout') return '超时自动交卷'
  if (reason === 'switch') return '切屏自动交卷'
  return reason || '—'
}

function submitReasonBadgeClass(reason: string | null): string {
  if (reason === 'switch') return 'badge-danger'
  if (reason === 'timeout') return 'badge-warning'
  return 'badge-neutral'
}

function buildQueryParams(includePagination = true): URLSearchParams {
  const params = new URLSearchParams()
  if (filters.course_id) params.set('course_id', filters.course_id)
  if (canFilterBranch.value && filters.branch.trim()) {
    params.set('branch', filters.branch.trim())
  }
  if (canFilterTeam.value && filters.team.trim()) {
    params.set('team', filters.team.trim())
  }
  if (filters.passed === 'true' || filters.passed === 'false') {
    params.set('passed', filters.passed)
  }
  if (filters.submit_reason) {
    params.set('submit_reason', filters.submit_reason)
  }
  params.set('include_voided', filters.include_voided ? 'true' : 'false')
  if (filters.from) params.set('from', filters.from)
  if (filters.to) params.set('to', filters.to)
  if (filters.q.trim()) params.set('q', filters.q.trim())
  if (includePagination) {
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))
  }
  return params
}

async function loadCourseOptions(): Promise<void> {
  if (!isSuperAdmin()) return
  try {
    const res = await apiGet<PaginatedResponse<CourseRecord>>(
      '/api/admin/courses?page=1&page_size=100',
    )
    courses.value = res.items.map((c) => ({ id: c.id, name: c.name }))
  } catch {
    courses.value = []
  }
}

function mergeDiscoveredCourses(items: AdminExamListItem[]): void {
  if (isSuperAdmin()) return
  const map = new Map<number, string>(courses.value.map((c) => [c.id, c.name]))
  for (const row of items) {
    if (!map.has(row.course_id)) {
      map.set(row.course_id, row.course_name)
    }
  }
  courses.value = Array.from(map.entries())
    .map(([id, name]) => ({ id, name }))
    .sort((a, b) => a.id - b.id)
}

async function loadExams(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const qs = buildQueryParams(true).toString()
    const res = await apiGet<AdminExamListResponse>(`/api/admin/exams?${qs}`)
    exams.value = res.items
    total.value = res.total
    page.value = res.page
    mergeDiscoveredCourses(res.items)
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载成绩列表失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  page.value = 1
  void loadExams()
}

function handleReset(): void {
  filters.course_id = ''
  filters.branch = ''
  filters.team = ''
  filters.passed = ''
  filters.submit_reason = ''
  filters.include_voided = true
  filters.from = ''
  filters.to = ''
  filters.q = ''
  page.value = 1
  void loadExams()
}

function goToPage(target: number): void {
  if (target < 1 || target > totalPages.value || target === page.value) return
  page.value = target
  void loadExams()
}

async function handleExport(): Promise<void> {
  exporting.value = true
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const params = buildQueryParams(false)
    if (superAdmin.value && fullPhoneExport.value) {
      params.set('full_phone', 'true')
    }
    const filename = await downloadApiFile(
      `/api/admin/export/exams.xlsx?${params.toString()}`,
      { fallbackFilename: 'exams.xlsx' },
    )
    noticeMessage.value = `已导出成绩表：${filename}`
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '导出成绩失败')
  } finally {
    exporting.value = false
  }
}

onMounted(async () => {
  await loadCourseOptions()
  await loadExams()
})
</script>

<template>
  <div data-testid="exams-page">
    <div class="page-toolbar">
      <div>
        <span class="badge badge-neutral">查询范围：{{ scopeLabel }}</span>
        <span style="margin-left: 10px; font-size: 13px; color: var(--text-secondary)">
          共 {{ total }} 条交卷记录
        </span>
      </div>

      <div class="toolbar-actions">
        <label
          v-if="superAdmin"
          class="checkbox-label"
          data-testid="exams-full-phone-wrap"
        >
          <input
            v-model="fullPhoneExport"
            type="checkbox"
            data-testid="exams-full-phone-checkbox"
          />
          导出完整手机号（写审计日志）
        </label>
        <button
          type="button"
          class="btn btn-primary"
          :disabled="exporting"
          data-testid="exams-export-btn"
          @click="handleExport"
        >
          {{ exporting ? '导出中…' : '导出成绩 Excel' }}
        </button>
      </div>
    </div>

    <!-- Filter Bar -->
    <form class="filter-bar" @submit.prevent="handleSearch">
      <div v-if="courses.length > 0" class="filter-field" style="min-width: 190px">
        <label for="ex-course">课程</label>
        <select
          id="ex-course"
          v-model="filters.course_id"
          class="select"
          data-testid="exams-course-filter"
          @change="handleSearch"
        >
          <option value="">全部课程</option>
          <option v-for="c in courses" :key="c.id" :value="String(c.id)">
            {{ c.name }}
          </option>
        </select>
      </div>

      <div v-if="canFilterBranch" class="filter-field">
        <label for="ex-branch">分校</label>
        <input
          id="ex-branch"
          v-model="filters.branch"
          type="text"
          class="input"
          placeholder="全部分校"
        />
      </div>

      <div v-if="canFilterTeam" class="filter-field">
        <label for="ex-team">队伍</label>
        <input
          id="ex-team"
          v-model="filters.team"
          type="text"
          class="input"
          placeholder="全部队伍"
        />
      </div>

      <div class="filter-field">
        <label for="ex-passed">是否及格</label>
        <select
          id="ex-passed"
          v-model="filters.passed"
          class="select"
          @change="handleSearch"
        >
          <option value="">全部</option>
          <option value="true">已及格</option>
          <option value="false">未及格</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="ex-reason">交卷方式</label>
        <select
          id="ex-reason"
          v-model="filters.submit_reason"
          class="select"
          @change="handleSearch"
        >
          <option value="">全部</option>
          <option value="manual">手动交卷</option>
          <option value="timeout">超时自动交卷</option>
          <option value="switch">切屏自动交卷</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="ex-from">交卷日期起</label>
        <input id="ex-from" v-model="filters.from" type="date" class="input" />
      </div>

      <div class="filter-field">
        <label for="ex-to">交卷日期止</label>
        <input id="ex-to" v-model="filters.to" type="date" class="input" />
      </div>

      <div class="filter-field" style="min-width: 180px">
        <label for="ex-q">关键词</label>
        <input
          id="ex-q"
          v-model="filters.q"
          type="text"
          class="input"
          placeholder="姓名 / 编号 / 手机号 / 课程"
          data-testid="exams-search-input"
        />
      </div>

      <label class="checkbox-label" style="height: 36px">
        <input
          v-model="filters.include_voided"
          type="checkbox"
          data-testid="exams-include-voided-checkbox"
          @change="handleSearch"
        />
        包含已作废场次
      </label>

      <div class="toolbar-actions">
        <button type="submit" class="btn btn-primary" :disabled="loading">筛选</button>
        <button type="button" class="btn" :disabled="loading" @click="handleReset">重置</button>
      </div>
    </form>

    <div v-if="noticeMessage" class="alert alert-success" role="status">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <div v-if="loading && exams.length === 0" class="card loading-state">
      正在加载成绩记录…
    </div>

    <div v-else class="table-wrap">
      <div v-if="exams.length === 0" class="empty-state">
        暂无符合条件的成绩记录
      </div>

      <table v-else class="data-table" data-testid="exams-table">
        <thead>
          <tr>
            <th>场次</th>
            <th>教练</th>
            <th>分校 / 队伍</th>
            <th>课程</th>
            <th>得分 / 及格线</th>
            <th>结果</th>
            <th>交卷方式</th>
            <th>切屏</th>
            <th>交卷时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="exam in exams"
            :key="exam.id"
            :class="{ 'is-voided-row': exam.voided }"
            :data-voided="exam.voided ? 'true' : 'false'"
            :data-testid="`exam-row-${exam.id}`"
          >
            <td class="mono" style="white-space: nowrap">
              #{{ exam.id }}
              <div style="font-size: 12px; color: var(--text-muted)">
                第 {{ exam.round }} 轮 · 第 {{ exam.attempt_no }} 次
              </div>
            </td>
            <td>
              <strong>{{ exam.coach_name }}</strong>
              <div class="mono" style="font-size: 12px; color: var(--text-secondary)">
                {{ exam.phone_masked ?? '—' }}
                <span v-if="exam.staff_no"> · {{ exam.staff_no }}</span>
              </div>
            </td>
            <td style="white-space: nowrap">
              <div>{{ exam.branch }}</div>
              <div style="font-size: 12px; color: var(--text-secondary)">
                {{ exam.team || '—' }}
              </div>
            </td>
            <td>{{ exam.course_name }}</td>
            <td style="white-space: nowrap">
              <strong>{{ formatPct(exam.score_pct) }}</strong>
              <span style="font-size: 12px; color: var(--text-muted)">
                / {{ exam.pass_pct }}%
              </span>
              <div style="font-size: 12px; color: var(--text-secondary)">
                答对 {{ exam.correct_count ?? 0 }} / {{ exam.total_count }} 题（{{ exam.points ?? 0 }}/{{ exam.full_points }} 分）
              </div>
            </td>
            <td style="white-space: nowrap">
              <span v-if="exam.voided" class="badge badge-danger">已作废</span>
              <span
                v-else-if="exam.passed"
                class="badge badge-success"
              >
                及格
              </span>
              <span v-else class="badge badge-warning">未及格</span>
            </td>
            <td style="white-space: nowrap">
              <span class="badge" :class="submitReasonBadgeClass(exam.submit_reason)">
                {{ submitReasonLabel(exam.submit_reason) }}
              </span>
            </td>
            <td style="white-space: nowrap">
              <span :class="exam.leave_count >= 3 ? 'badge badge-danger' : ''">
                {{ exam.leave_count }} 次
              </span>
            </td>
            <td style="white-space: nowrap">{{ formatDateTime(exam.submitted_at) }}</td>
            <td>
              <RouterLink
                :to="`/exams/${exam.id}`"
                class="btn btn-sm"
                :data-testid="`exam-detail-link-${exam.id}`"
              >
                查看详情
              </RouterLink>
            </td>
          </tr>
        </tbody>
      </table>

      <div v-if="total > 0" class="pagination-bar">
        <span>共 {{ total }} 条记录，第 {{ page }} / {{ totalPages }} 页</span>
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

<style scoped>
.is-voided-row {
  opacity: 0.72;
  background-color: #fef2f2;
}

.is-voided-row td:not(:last-child) {
  text-decoration: line-through;
}
</style>
