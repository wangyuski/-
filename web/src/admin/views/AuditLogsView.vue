<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { apiGet } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import type { AuditLogRecord, PaginatedResponse } from '../types'

const ACTION_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'admin.login', label: '后台登录' },
  { value: 'admin.login_failed', label: '后台登录失败' },
  { value: 'admin.password_change', label: '后台修改密码' },
  { value: 'coach.pin_reset', label: '重置教练 PIN' },
  { value: 'coach.initial_pins_export', label: '导出初始 PIN' },
  { value: 'coach.update', label: '更新教练信息' },
  { value: 'import.commit', label: '提交导入批次' },
  { value: 'settings.update', label: '修改全局设置' },
  { value: 'course.create', label: '新建课程' },
  { value: 'course.update', label: '更新课程' },
  { value: 'course.publish', label: '发布课程' },
  { value: 'course.unpublish', label: '下线课程' },
  { value: 'course.targets_update', label: '更新必修范围' },
  { value: 'category.create', label: '新建类别' },
  { value: 'category.update', label: '更新类别' },
  { value: 'category.delete', label: '删除类别' },
  { value: 'material.create', label: '新建资料' },
  { value: 'material.update', label: '更新资料' },
  { value: 'material.publish', label: '发布资料' },
  { value: 'material.archive', label: '下架资料' },
  { value: 'question.update', label: '编辑题目' },
  { value: 'question.approve', label: '审核通过题目' },
  { value: 'question.activate', label: '启用题目' },
  { value: 'question.deactivate', label: '停用题目' },
  { value: 'exam.void', label: '作废考试' },
  { value: 'user.create', label: '新建后台账号' },
  { value: 'user.update', label: '更新后台账号' },
  { value: 'user.password_reset', label: '重置后台密码' },
  { value: 'export.download', label: '导出 Excel' },
]

const ACTION_LABEL_MAP: Record<string, string> = Object.fromEntries(
  ACTION_OPTIONS.map((opt) => [opt.value, opt.label]),
)

const shanghaiSecondsFormatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})

function formatUtc8Seconds(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '—'
  const map: Record<string, string> = {}
  for (const part of shanghaiSecondsFormatter.formatToParts(date)) {
    if (part.type !== 'literal') {
      map[part.type] = part.value
    }
  }
  return `${map.year}-${map.month}-${map.day} ${map.hour}:${map.minute}:${map.second}`
}

const filters = reactive({
  action: '',
  actor_type: '',
  from: '',
  to: '',
})

const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const logs = ref<AuditLogRecord[]>([])
const loading = ref(false)
const errorMessage = ref('')

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

function localDateTimeToUtcIso(localValue: string): string | null {
  if (!localValue) return null
  // Treat datetime-local input as Asia/Shanghai (+08:00)
  const normalized = localValue.length === 16 ? `${localValue}:00+08:00` : `${localValue}+08:00`
  const date = new Date(normalized)
  if (Number.isNaN(date.getTime())) return null
  return date.toISOString()
}

async function loadLogs(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const params = new URLSearchParams()
    if (filters.action) params.set('action', filters.action)
    if (filters.actor_type) params.set('actor_type', filters.actor_type)
    const fromIso = localDateTimeToUtcIso(filters.from)
    const toIso = localDateTimeToUtcIso(filters.to)
    if (fromIso) params.set('from', fromIso)
    if (toIso) params.set('to', toIso)
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))

    const res = await apiGet<PaginatedResponse<AuditLogRecord>>(
      `/api/admin/audit-logs?${params.toString()}`,
    )
    logs.value = res.items
    total.value = res.total
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载审计日志失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  page.value = 1
  void loadLogs()
}

function handleReset(): void {
  filters.action = ''
  filters.actor_type = ''
  filters.from = ''
  filters.to = ''
  page.value = 1
  void loadLogs()
}

function goToPage(nextPage: number): void {
  if (nextPage < 1 || nextPage > totalPages.value) return
  page.value = nextPage
  void loadLogs()
}

function actorTypeLabel(actorType: string): string {
  if (actorType === 'admin') return '后台'
  if (actorType === 'coach') return '教练'
  if (actorType === 'system') return '系统'
  return actorType
}

function formatDetailSummary(detail: Record<string, unknown> | null): string {
  if (!detail || Object.keys(detail).length === 0) return '—'
  try {
    const raw = JSON.stringify(detail)
    return raw.length > 140 ? `${raw.slice(0, 140)}…` : raw
  } catch {
    return '—'
  }
}

onMounted(() => {
  void loadLogs()
})
</script>

<template>
  <div>
    <div class="page-toolbar">
      <span class="section-desc">
        审计日志只读，按操作时间倒序展示（UTC+8 北京时间），共 {{ total }} 条记录。
      </span>
    </div>

    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field" style="min-width: 210px">
        <label for="audit-action">操作类型</label>
        <select id="audit-action" v-model="filters.action" class="select">
          <option value="">全部操作</option>
          <option v-for="opt in ACTION_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }} ({{ opt.value }})
          </option>
        </select>
      </div>

      <div class="filter-field">
        <label for="audit-actor-type">操作者类型</label>
        <select id="audit-actor-type" v-model="filters.actor_type" class="select">
          <option value="">全部</option>
          <option value="admin">后台账号</option>
          <option value="coach">教练</option>
          <option value="system">系统</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="audit-from">开始时间 (UTC+8)</label>
        <input id="audit-from" v-model="filters.from" type="datetime-local" class="input" />
      </div>

      <div class="filter-field">
        <label for="audit-to">结束时间 (UTC+8)</label>
        <input id="audit-to" v-model="filters.to" type="datetime-local" class="input" />
      </div>

      <div class="toolbar-actions" style="padding-bottom: 1px">
        <button type="submit" class="btn btn-primary" :disabled="loading">查询</button>
        <button type="button" class="btn" :disabled="loading" @click="handleReset">重置</button>
      </div>
    </form>

    <div class="table-wrap">
      <div v-if="loading" class="loading-state">正在加载审计日志…</div>
      <div v-else-if="logs.length === 0" class="empty-state">暂无审计日志记录</div>
      <table v-else class="data-table" data-testid="audit-logs-table">
        <thead>
          <tr>
            <th style="width: 170px">时间 (UTC+8)</th>
            <th style="width: 150px">操作者</th>
            <th style="width: 200px">动作</th>
            <th style="width: 150px">目标对象</th>
            <th>详情摘要</th>
            <th style="width: 120px">来源 IP</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="entry in logs" :key="entry.id">
            <td class="mono">{{ formatUtc8Seconds(entry.at) }}</td>
            <td>
              <span class="badge badge-neutral" style="margin-right: 6px">
                {{ actorTypeLabel(entry.actor_type) }}
              </span>
              <span>{{ entry.actor_name || (entry.actor_id !== null ? `#${entry.actor_id}` : '—') }}</span>
            </td>
            <td>
              <div><strong>{{ ACTION_LABEL_MAP[entry.action] ?? entry.action }}</strong></div>
              <div class="mono" style="font-size: 11px; color: var(--text-muted)">
                {{ entry.action }}
              </div>
            </td>
            <td class="mono">
              {{ entry.target_type || '—' }}
              <span v-if="entry.target_id !== null">#{{ entry.target_id }}</span>
            </td>
            <td
              class="mono"
              style="font-size: 12px; color: var(--text-secondary); max-width: 360px; word-break: break-all"
              :title="entry.detail ? JSON.stringify(entry.detail, null, 2) : ''"
            >
              {{ formatDetailSummary(entry.detail) }}
            </td>
            <td class="mono">{{ entry.ip || '—' }}</td>
          </tr>
        </tbody>
      </table>

      <div v-if="!loading && total > 0" class="pagination-bar">
        <span>共 {{ total }} 条，当前第 {{ page }} / {{ totalPages }} 页</span>
        <div class="pagination-controls">
          <button type="button" class="btn btn-sm" :disabled="page <= 1" @click="goToPage(page - 1)">
            上一页
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page >= totalPages"
            @click="goToPage(page + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
