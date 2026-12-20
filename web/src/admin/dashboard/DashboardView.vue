<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime, formatPct } from '../../shared/format'
import { adminAuth, isSuperAdmin } from '../state/auth'
import type { CourseRecord, PaginatedResponse } from '../types'
import type { CourseOption, DashboardResponse } from './types'

const loading = ref(false)
const errorMessage = ref('')
const stats = ref<DashboardResponse | null>(null)
const courses = ref<CourseOption[]>([])

const filters = reactive({
  course_id: '',
  branch: '',
  team: '',
})

const canFilterBranch = computed(() => isSuperAdmin())
const canFilterTeam = computed(
  () => adminAuth.user?.role === 'admin' || adminAuth.user?.role === 'branch_head',
)
const showBreakdownTables = computed(
  () => adminAuth.user?.role === 'admin' || adminAuth.user?.role === 'branch_head',
)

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

  // Non-admin roles cannot access GET /api/admin/courses (api.md §5); derive visible courses from scoped exams.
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

async function loadDashboard(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const params = new URLSearchParams()
    if (filters.course_id) {
      params.set('course_id', filters.course_id)
    }
    if (canFilterBranch.value && filters.branch.trim()) {
      params.set('branch', filters.branch.trim())
    }
    if (canFilterTeam.value && filters.team.trim()) {
      params.set('team', filters.team.trim())
    }
    const qs = params.toString()
    stats.value = await apiGet<DashboardResponse>(
      `/api/admin/dashboard${qs ? `?${qs}` : ''}`,
    )
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载数据看板失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  void loadDashboard()
}

function handleReset(): void {
  filters.course_id = ''
  filters.branch = ''
  filters.team = ''
  void loadDashboard()
}

function formatRate(rate: number): string {
  return formatPct(rate * 100)
}

onMounted(() => {
  void loadCourseOptions()
  void loadDashboard()
})
</script>

<template>
  <div data-testid="dashboard-page">
    <!-- Filter Bar -->
    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field" style="min-width: 220px">
        <label for="dash-course">统计课程</label>
        <select
          id="dash-course"
          v-model="filters.course_id"
          class="select"
          data-testid="dashboard-course-select"
          @change="handleSearch"
        >
          <option value="">全部已发布课程</option>
          <option v-for="c in courses" :key="c.id" :value="String(c.id)">
            {{ c.name }}
          </option>
        </select>
      </div>

      <div v-if="canFilterBranch" class="filter-field">
        <label for="dash-branch">分校</label>
        <input
          id="dash-branch"
          v-model="filters.branch"
          type="text"
          class="input"
          placeholder="全部分校"
          data-testid="dashboard-branch-input"
        />
      </div>

      <div v-if="canFilterTeam" class="filter-field">
        <label for="dash-team">队伍</label>
        <input
          id="dash-team"
          v-model="filters.team"
          type="text"
          class="input"
          placeholder="全部队伍"
          data-testid="dashboard-team-input"
        />
      </div>

      <div class="toolbar-actions" style="margin-left: auto">
        <button
          type="submit"
          class="btn btn-primary"
          :disabled="loading"
          data-testid="dashboard-search-btn"
        >
          {{ loading ? '刷新中…' : '查询' }}
        </button>
        <button type="button" class="btn" :disabled="loading" @click="handleReset">
          重置
        </button>
        <RouterLink
          :to="
            filters.course_id
              ? { path: '/unqualified', query: { course_id: filters.course_id } }
              : '/unqualified'
          "
          class="btn"
          data-testid="dashboard-unqualified-link"
        >
          未过关名单
        </RouterLink>
        <RouterLink to="/exams" class="btn" data-testid="dashboard-exams-link">
          成绩明细
        </RouterLink>
      </div>
    </form>

    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <div v-if="loading && !stats" class="card loading-state">正在加载统计数据…</div>

    <template v-else-if="stats">
      <!-- Scope & Updated Time Banner -->
      <div class="dashboard-meta" data-testid="dashboard-meta">
        <div>
          <strong>统计范围：</strong>
          <span class="badge badge-primary" data-testid="dashboard-scope-badge">
            {{ stats.scope }}
          </span>
          <span style="margin-left: 14px">
            <strong>统计口径：</strong>
            {{ stats.course_name ? `课程「${stats.course_name}」` : '全部已发布课程（按人 × 课程统计比率）' }}
          </span>
        </div>
        <div class="meta-time" data-testid="dashboard-updated-at">
          更新时间：{{ formatDateTime(stats.updated_at) }}
        </div>
      </div>

      <!-- 5 Summary KPI Cards -->
      <div class="dashboard-kpi-grid" data-testid="dashboard-kpi-grid">
        <div class="stat-card" data-testid="kpi-coach-count">
          <div class="stat-label">必修人数</div>
          <div class="stat-value">{{ stats.coach_count }}</div>
          <div class="kpi-sub">范围内可登录必修教练</div>
        </div>

        <div class="stat-card" data-testid="kpi-learning-rate">
          <div class="stat-label">学习完成率</div>
          <div class="stat-value">{{ formatRate(stats.learning_rate) }}</div>
          <div class="kpi-sub">已完成首轮学习占比</div>
        </div>

        <div class="stat-card is-success" data-testid="kpi-pass-rate">
          <div class="stat-label">考试过关率</div>
          <div class="stat-value">{{ formatRate(stats.pass_rate) }}</div>
          <div class="kpi-sub">已过关占比（不含作废）</div>
        </div>

        <div
          class="stat-card"
          :class="{ 'is-warning': stats.relearning_count > 0 }"
          data-testid="kpi-relearning-count"
        >
          <div class="stat-label">待重学人数</div>
          <div class="stat-value">{{ stats.relearning_count }}</div>
          <div class="kpi-sub">当前处于重学阶段人数</div>
        </div>

        <div class="stat-card" data-testid="kpi-active-7d">
          <div class="stat-label">近 7 天活跃</div>
          <div class="stat-value">{{ stats.active_7d }}</div>
          <div class="kpi-sub">近 7 天有学习或交卷人数</div>
        </div>
      </div>

      <!-- By Branch Table -->
      <div
        v-if="showBreakdownTables"
        class="card"
        style="margin-top: 16px"
        data-testid="dashboard-by-branch-card"
      >
        <div class="card-header">
          <div>
            <h3 class="card-title">按分校汇总</h3>
            <p class="section-desc">展示当前统计范围内各分校的学习与过关进度</p>
          </div>
        </div>

        <div v-if="stats.by_branch.length === 0" class="empty-state">
          当前筛选条件下暂无分校统计数据
        </div>
        <div v-else class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>分校</th>
                <th>必修人数</th>
                <th>学习完成率</th>
                <th>考试过关率</th>
                <th>待重学人数</th>
                <th>近 7 天活跃</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in stats.by_branch" :key="row.branch">
                <td><strong>{{ row.branch }}</strong></td>
                <td>{{ row.coach_count }}</td>
                <td>{{ formatRate(row.learning_rate) }}</td>
                <td>{{ formatRate(row.pass_rate) }}</td>
                <td>
                  <span :class="row.relearning_count > 0 ? 'badge badge-warning' : ''">
                    {{ row.relearning_count }}
                  </span>
                </td>
                <td>{{ row.active_7d }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- By Team Table -->
      <div
        v-if="showBreakdownTables"
        class="card"
        style="margin-top: 16px"
        data-testid="dashboard-by-team-card"
      >
        <div class="card-header">
          <div>
            <h3 class="card-title">按队伍汇总</h3>
            <p class="section-desc">按分校与队伍细分查看学习完成率与过关率</p>
          </div>
        </div>

        <div v-if="stats.by_team.length === 0" class="empty-state">
          当前筛选条件下暂无队伍统计数据
        </div>
        <div v-else class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>分校</th>
                <th>队伍</th>
                <th>必修人数</th>
                <th>学习完成率</th>
                <th>考试过关率</th>
                <th>待重学人数</th>
                <th>近 7 天活跃</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in stats.by_team"
                :key="`${row.branch}::${row.team ?? ''}`"
              >
                <td>{{ row.branch }}</td>
                <td><strong>{{ row.team || '未分队' }}</strong></td>
                <td>{{ row.coach_count }}</td>
                <td>{{ formatRate(row.learning_rate) }}</td>
                <td>{{ formatRate(row.pass_rate) }}</td>
                <td>
                  <span :class="row.relearning_count > 0 ? 'badge badge-warning' : ''">
                    {{ row.relearning_count }}
                  </span>
                </td>
                <td>{{ row.active_7d }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.dashboard-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-lg);
  margin-bottom: 16px;
  font-size: 13px;
  color: var(--text-secondary);
}

.meta-time {
  color: var(--text-muted);
  white-space: nowrap;
}

.dashboard-kpi-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 14px;
}

.kpi-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
}
</style>
