<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { apiGet, apiPatch, apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { adminAuth, isSuperAdmin } from '../state/auth'
import type {
  CoachBoard,
  CoachLoginState,
  CoachRecord,
  CoachStatus,
  PaginatedResponse,
} from '../types'
import { downloadApiFile } from '../utils/download'

const isAdmin = computed(() => isSuperAdmin())
const isBranchLocked = computed(
  () => adminAuth.user?.role === 'branch_head' || adminAuth.user?.role === 'team_lead',
)
const isTeamLocked = computed(() => adminAuth.user?.role === 'team_lead')

const filters = reactive({
  branch: adminAuth.user?.scope_branch ?? '',
  team: adminAuth.user?.scope_team ?? '',
  board: '',
  status: '',
  login_state: '',
  q: '',
})

const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const items = ref<CoachRecord[]>([])
const loading = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')

// Export coaches state
const exportFullPhone = ref(false)
const exportingCoaches = ref(false)

// Edit modal state
const editingCoach = ref<CoachRecord | null>(null)
const editSaving = ref(false)
const editError = ref('')
const editForm = reactive({
  name: '',
  staff_no: '',
  branch: '',
  team: '',
  board: '' as '' | CoachBoard,
  status: 'active' as CoachStatus,
  grade: '',
  duty: '',
  newPhone: '',
  clearPhone: false,
})

// Reset PIN state
const resetPinTarget = ref<CoachRecord | null>(null)
const resettingPin = ref(false)
const resetPinError = ref('')
const resetPinResult = ref<{ coachName: string; initialPin: string } | null>(null)
const pinCopied = ref(false)

// Initial PINs batch export modal state
const initialPinsModalOpen = ref(false)
const initialPinsBranch = ref('')
const initialPinsTeam = ref('')
const exportingPins = ref(false)
const initialPinsError = ref('')

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

function buildQueryParams(): URLSearchParams {
  const params = new URLSearchParams()
  const branchVal = isBranchLocked.value
    ? (adminAuth.user?.scope_branch ?? '')
    : filters.branch.trim()
  const teamVal = isTeamLocked.value
    ? (adminAuth.user?.scope_team ?? '')
    : filters.team.trim()

  if (branchVal) params.set('branch', branchVal)
  if (teamVal) params.set('team', teamVal)
  if (filters.board) params.set('board', filters.board)
  if (filters.status) params.set('status', filters.status)
  if (filters.login_state) params.set('login_state', filters.login_state)
  if (filters.q.trim()) params.set('q', filters.q.trim())
  return params
}

async function loadCoaches(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const params = buildQueryParams()
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))
    const res = await apiGet<PaginatedResponse<CoachRecord>>(
      `/api/admin/coaches?${params.toString()}`,
    )
    items.value = res.items
    total.value = res.total
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载教练名单失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  page.value = 1
  void loadCoaches()
}

function handleResetFilters(): void {
  filters.branch = isBranchLocked.value ? (adminAuth.user?.scope_branch ?? '') : ''
  filters.team = isTeamLocked.value ? (adminAuth.user?.scope_team ?? '') : ''
  filters.board = ''
  filters.status = ''
  filters.login_state = ''
  filters.q = ''
  page.value = 1
  void loadCoaches()
}

function goToPage(nextPage: number): void {
  if (nextPage < 1 || nextPage > totalPages.value) return
  page.value = nextPage
  void loadCoaches()
}

function boardLabel(board: CoachBoard | null): string {
  if (board === 'snowboard') return '单板'
  if (board === 'ski') return '双板'
  if (board === 'both') return '双修'
  return '未识别'
}

function statusLabel(status: CoachStatus): string {
  if (status === 'active') return '在岗'
  if (status === 'leave') return '请假'
  return '停用'
}

function statusBadgeClass(status: CoachStatus): string {
  if (status === 'active') return 'badge-success'
  if (status === 'leave') return 'badge-warning'
  return 'badge-danger'
}

function loginStateLabel(state: CoachLoginState): string {
  if (state === 'ok') return '可登录'
  if (state === 'no_phone') return '待补全·不可登录'
  if (state === 'no_pin') return '待发 PIN'
  return '已停用'
}

function loginStateBadgeClass(state: CoachLoginState): string {
  if (state === 'ok') return 'badge-success'
  if (state === 'no_phone') return 'badge-warning'
  if (state === 'no_pin') return 'badge-neutral'
  return 'badge-danger'
}

function openEditModal(coach: CoachRecord): void {
  editingCoach.value = coach
  editError.value = ''
  editForm.name = coach.name
  editForm.staff_no = coach.staff_no ?? ''
  editForm.branch = coach.branch ?? ''
  editForm.team = coach.team ?? ''
  editForm.board = coach.board ?? ''
  editForm.status = coach.status
  editForm.grade = coach.grade ?? ''
  editForm.duty = coach.duty ?? ''
  editForm.newPhone = ''
  editForm.clearPhone = false
}

function closeEditModal(): void {
  editingCoach.value = null
  editError.value = ''
}

async function submitEditCoach(): Promise<void> {
  if (!editingCoach.value) return
  editError.value = ''

  if (!editForm.name.trim()) {
    editError.value = '姓名不能为空'
    return
  }
  if (!editForm.branch.trim()) {
    editError.value = '分校不能为空'
    return
  }
  const cleanPhone = editForm.newPhone.trim()
  if (!editForm.clearPhone && cleanPhone && !/^1[3-9]\d{9}$/.test(cleanPhone)) {
    editError.value = '手机号格式不正确，需为 11 位中国大陆手机号'
    return
  }

  const payload: Record<string, unknown> = {
    name: editForm.name.trim(),
    staff_no: editForm.staff_no.trim() || null,
    branch: editForm.branch.trim(),
    team: editForm.team.trim() || null,
    board: editForm.board || null,
    status: editForm.status,
    grade: editForm.grade.trim() || null,
    duty: editForm.duty.trim() || null,
  }
  if (editForm.clearPhone) {
    payload.phone = null
  } else if (cleanPhone) {
    payload.phone = cleanPhone
  }

  editSaving.value = true
  try {
    await apiPatch<CoachRecord>(`/api/admin/coaches/${editingCoach.value.id}`, payload)
    noticeMessage.value = `已保存教练「${editForm.name.trim()}」的资料`
    closeEditModal()
    await loadCoaches()
  } catch (err) {
    editError.value = getErrorMessage(err, '保存教练信息失败')
  } finally {
    editSaving.value = false
  }
}

function openResetPinConfirm(coach: CoachRecord): void {
  resetPinTarget.value = coach
  resetPinError.value = ''
}

function closeResetPinConfirm(): void {
  resetPinTarget.value = null
  resetPinError.value = ''
}

async function confirmResetPin(): Promise<void> {
  if (!resetPinTarget.value) return
  resettingPin.value = true
  resetPinError.value = ''
  try {
    const coachName = resetPinTarget.value.name
    const res = await apiPost<{ initial_pin: string }>(
      `/api/admin/coaches/${resetPinTarget.value.id}/reset-pin`,
    )
    resetPinTarget.value = null
    pinCopied.value = false
    resetPinResult.value = {
      coachName,
      initialPin: res.initial_pin,
    }
    await loadCoaches()
  } catch (err) {
    resetPinError.value = getErrorMessage(err, '重置 PIN 失败')
  } finally {
    resettingPin.value = false
  }
}

async function copySecretText(text: string): Promise<void> {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      ta.remove()
    }
    pinCopied.value = true
  } catch {
    pinCopied.value = false
  }
}

async function handleExportCoaches(): Promise<void> {
  exportingCoaches.value = true
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const params = buildQueryParams()
    if (isAdmin.value && exportFullPhone.value) {
      params.set('full_phone', 'true')
    }
    const qs = params.toString()
    const filename = await downloadApiFile(
      `/api/admin/export/coaches.xlsx${qs ? `?${qs}` : ''}`,
      { method: 'GET', fallbackFilename: '教练名单.xlsx' },
    )
    noticeMessage.value = `已导出名单文件：${filename}`
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '导出教练名单失败')
  } finally {
    exportingCoaches.value = false
  }
}

function openInitialPinsModal(): void {
  initialPinsBranch.value = filters.branch.trim()
  initialPinsTeam.value = filters.team.trim()
  initialPinsError.value = ''
  initialPinsModalOpen.value = true
}

async function confirmExportInitialPins(): Promise<void> {
  exportingPins.value = true
  initialPinsError.value = ''
  try {
    const filename = await downloadApiFile('/api/admin/coaches/initial-pins', {
      method: 'POST',
      body: {
        branch: initialPinsBranch.value.trim() || null,
        team: initialPinsTeam.value.trim() || null,
      },
      fallbackFilename: '初始PIN名单.xlsx',
    })
    initialPinsModalOpen.value = false
    noticeMessage.value = `已生成并导出初始 PIN：${filename}`
    await loadCoaches()
  } catch (err) {
    initialPinsError.value = getErrorMessage(err, '导出初始 PIN 失败')
  } finally {
    exportingPins.value = false
  }
}

onMounted(() => {
  void loadCoaches()
})
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <span class="section-desc">
          共 {{ total }} 位教练（手机号默认脱敏显示）
        </span>
      </div>

      <div class="toolbar-actions">
        <label
          v-if="isAdmin"
          class="checkbox-label"
          title="仅管理员可导出完整手机号，操作将写入审计日志"
        >
          <input
            v-model="exportFullPhone"
            type="checkbox"
            data-testid="export-full-phone-checkbox"
          />
          导出含完整手机号
        </label>

        <button
          type="button"
          class="btn"
          :disabled="exportingCoaches"
          data-testid="export-coaches-btn"
          @click="handleExportCoaches"
        >
          {{ exportingCoaches ? '导出中…' : '导出名单 (.xlsx)' }}
        </button>

        <button
          v-if="isAdmin"
          type="button"
          class="btn"
          data-testid="open-initial-pins-btn"
          @click="openInitialPinsModal"
        >
          按队导出初始 PIN
        </button>

        <RouterLink
          v-if="isAdmin"
          to="/coaches/import"
          class="btn btn-primary"
          data-testid="goto-roster-import-btn"
        >
          花名册导入
        </RouterLink>
      </div>
    </div>

    <div v-if="noticeMessage" class="alert alert-success" role="status">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field">
        <label for="filter-branch">分校</label>
        <input
          id="filter-branch"
          v-model="filters.branch"
          type="text"
          class="input"
          placeholder="全部分校"
          :disabled="isBranchLocked"
        />
      </div>

      <div class="filter-field">
        <label for="filter-team">队伍</label>
        <input
          id="filter-team"
          v-model="filters.team"
          type="text"
          class="input"
          placeholder="全部队伍"
          :disabled="isTeamLocked"
        />
      </div>

      <div class="filter-field">
        <label for="filter-board">板型</label>
        <select id="filter-board" v-model="filters.board" class="select">
          <option value="">全部板型</option>
          <option value="snowboard">单板</option>
          <option value="ski">双板</option>
          <option value="both">双修</option>
          <option value="unknown">未识别</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="filter-status">在岗状态</label>
        <select id="filter-status" v-model="filters.status" class="select">
          <option value="">全部状态</option>
          <option value="active">在岗</option>
          <option value="leave">请假</option>
          <option value="disabled">停用</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="filter-login-state">登录状态</label>
        <select id="filter-login-state" v-model="filters.login_state" class="select">
          <option value="">全部</option>
          <option value="ok">可登录</option>
          <option value="no_phone">待补全·不可登录</option>
          <option value="no_pin">待发 PIN</option>
          <option value="disabled">已停用</option>
        </select>
      </div>

      <div class="filter-field" style="min-width: 200px">
        <label for="filter-q">关键词</label>
        <input
          id="filter-q"
          v-model="filters.q"
          type="text"
          class="input"
          placeholder="姓名 / 编号 / 手机尾号"
        />
      </div>

      <div class="toolbar-actions" style="padding-bottom: 1px">
        <button type="submit" class="btn btn-primary" :disabled="loading">
          查询
        </button>
        <button type="button" class="btn" :disabled="loading" @click="handleResetFilters">
          重置
        </button>
      </div>
    </form>

    <div class="table-wrap">
      <div v-if="loading" class="loading-state">正在加载教练名单…</div>

      <div v-else-if="items.length === 0" class="empty-state">
        暂无符合条件的教练记录
      </div>

      <table v-else class="data-table" data-testid="coaches-table">
        <thead>
          <tr>
            <th>编号</th>
            <th>姓名</th>
            <th>手机号</th>
            <th>分校</th>
            <th>队伍</th>
            <th>板型</th>
            <th>状态</th>
            <th>登录状态</th>
            <th v-if="isAdmin">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="coach in items" :key="coach.id">
            <td class="mono">{{ coach.staff_no || '—' }}</td>
            <td><strong>{{ coach.name }}</strong></td>
            <td class="mono">{{ coach.phone_masked || '未填写' }}</td>
            <td>{{ coach.branch || '—' }}</td>
            <td>{{ coach.team || '—' }}</td>
            <td :title="coach.board_raw ?? undefined">
              {{ boardLabel(coach.board) }}
            </td>
            <td>
              <span class="badge" :class="statusBadgeClass(coach.status)">
                {{ statusLabel(coach.status) }}
              </span>
            </td>
            <td>
              <span class="badge" :class="loginStateBadgeClass(coach.login_state)">
                {{ loginStateLabel(coach.login_state) }}
              </span>
            </td>
            <td v-if="isAdmin">
              <div class="table-actions">
                <button
                  type="button"
                  class="btn btn-sm"
                  :data-testid="`edit-coach-${coach.id}`"
                  @click="openEditModal(coach)"
                >
                  编辑
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="coach.login_state === 'disabled' || coach.login_state === 'no_phone'"
                  :title="
                    coach.login_state === 'disabled' || coach.login_state === 'no_phone'
                      ? '停用或无手机号的教练不可重置 PIN'
                      : '生成新的 6 位初始 PIN'
                  "
                  :data-testid="`reset-pin-${coach.id}`"
                  @click="openResetPinConfirm(coach)"
                >
                  重置 PIN
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>

      <div v-if="!loading && total > 0" class="pagination-bar">
        <span>共 {{ total }} 条，当前第 {{ page }} / {{ totalPages }} 页</span>
        <div class="pagination-controls">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="page <= 1"
            @click="goToPage(page - 1)"
          >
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

    <!-- Edit Coach Modal -->
    <div
      v-if="editingCoach"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="edit-coach-modal"
    >
      <div class="modal-card modal-wide">
        <div class="modal-header">
          <h3 class="modal-title">编辑教练：{{ editingCoach.name }}</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="closeEditModal">
            ×
          </button>
        </div>

        <div v-if="editError" class="alert alert-error" role="alert">
          {{ editError }}
        </div>

        <form @submit.prevent="submitEditCoach">
          <div class="form-grid">
            <div class="form-field">
              <label class="form-label" for="edit-name">姓名<span class="required-mark">*</span></label>
              <input id="edit-name" v-model="editForm.name" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-staff-no">编号</label>
              <input id="edit-staff-no" v-model="editForm.staff_no" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-branch">分校<span class="required-mark">*</span></label>
              <input id="edit-branch" v-model="editForm.branch" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-team">队伍</label>
              <input id="edit-team" v-model="editForm.team" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-board">板型</label>
              <select id="edit-board" v-model="editForm.board" class="select" :disabled="editSaving">
                <option value="">未识别 / 留空</option>
                <option value="snowboard">单板</option>
                <option value="ski">双板</option>
                <option value="both">双修</option>
              </select>
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-status">状态</label>
              <select id="edit-status" v-model="editForm.status" class="select" :disabled="editSaving">
                <option value="active">在岗</option>
                <option value="leave">请假</option>
                <option value="disabled">停用</option>
              </select>
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-grade">计提等级</label>
              <input id="edit-grade" v-model="editForm.grade" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field">
              <label class="form-label" for="edit-duty">职务</label>
              <input id="edit-duty" v-model="editForm.duty" type="text" class="input" :disabled="editSaving" />
            </div>

            <div class="form-field full-span">
              <label class="form-label" for="edit-phone">
                补全或修改手机号（当前：{{ editingCoach.phone_masked || '未填写' }}）
              </label>
              <input
                id="edit-phone"
                v-model="editForm.newPhone"
                type="text"
                class="input"
                placeholder="留空表示保持现有手机号不变；填写 11 位数字可更新"
                :disabled="editSaving || editForm.clearPhone"
              />
              <label class="checkbox-label" style="margin-top: 6px">
                <input v-model="editForm.clearPhone" type="checkbox" :disabled="editSaving" />
                清空该教练手机号（清空后教练将不可登录并立即下线）
              </label>
            </div>
          </div>

          <div class="modal-actions">
            <button type="button" class="btn" :disabled="editSaving" @click="closeEditModal">
              取消
            </button>
            <button type="submit" class="btn btn-primary" :disabled="editSaving">
              {{ editSaving ? '保存中…' : '保存修改' }}
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Reset PIN Confirm Modal -->
    <div
      v-if="resetPinTarget"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="reset-pin-confirm-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">确认重置 PIN</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="closeResetPinConfirm">
            ×
          </button>
        </div>

        <div v-if="resetPinError" class="alert alert-error" role="alert">
          {{ resetPinError }}
        </div>

        <p>
          确定要重置教练 <strong>{{ resetPinTarget.name }}</strong>（{{ resetPinTarget.phone_masked }}）的登录
          PIN 吗？重置后系统将生成新的 6 位一次性初始 PIN，并立即使该教练当前会话失效。
        </p>

        <div class="modal-actions">
          <button type="button" class="btn" :disabled="resettingPin" @click="closeResetPinConfirm">
            取消
          </button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="resettingPin"
            data-testid="confirm-reset-pin-btn"
            @click="confirmResetPin"
          >
            {{ resettingPin ? '重置中…' : '确认重置' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Reset PIN One-Time Result Modal -->
    <div
      v-if="resetPinResult"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="reset-pin-result-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">新初始 PIN 已生成</h3>
        </div>

        <div class="alert alert-warning">
          此初始 PIN 仅显示这一次，关闭后无法再次查看。请立即复制并线下转交教练本人。
        </div>

        <p style="margin: 0">
          教练：<strong>{{ resetPinResult.coachName }}</strong>
        </p>

        <div class="secret-box">
          <span class="secret-value" data-testid="generated-pin-value">{{ resetPinResult.initialPin }}</span>
          <button
            type="button"
            class="btn btn-sm"
            data-testid="copy-pin-btn"
            @click="copySecretText(resetPinResult.initialPin)"
          >
            {{ pinCopied ? '已复制' : '复制 PIN' }}
          </button>
        </div>

        <div class="modal-actions">
          <button
            type="button"
            class="btn btn-primary"
            @click="resetPinResult = null"
          >
            我已记录，关闭
          </button>
        </div>
      </div>
    </div>

    <!-- Batch Export Initial PINs Modal -->
    <div
      v-if="initialPinsModalOpen"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="initial-pins-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">按队导出初始 PIN</h3>
          <button
            type="button"
            class="modal-close"
            aria-label="关闭"
            @click="initialPinsModalOpen = false"
          >
            ×
          </button>
        </div>

        <div class="alert alert-warning">
          <strong>重要提示：</strong>未改过 PIN 的人，旧初始 PIN 将失效并重新生成。已自行改过 PIN 的教练不受影响，如需重置请单独操作。
        </div>

        <div v-if="initialPinsError" class="alert alert-error" role="alert">
          {{ initialPinsError }}
        </div>

        <div class="form-field">
          <label class="form-label" for="pins-branch">分校（留空则导出全部分校）</label>
          <input
            id="pins-branch"
            v-model="initialPinsBranch"
            type="text"
            class="input"
            placeholder="例如：一分校"
            :disabled="exportingPins"
          />
        </div>

        <div class="form-field">
          <label class="form-label" for="pins-team">队伍（留空则导出全部队伍）</label>
          <input
            id="pins-team"
            v-model="initialPinsTeam"
            type="text"
            class="input"
            placeholder="例如：1队"
            :disabled="exportingPins"
          />
        </div>

        <div class="modal-actions">
          <button
            type="button"
            class="btn"
            :disabled="exportingPins"
            @click="initialPinsModalOpen = false"
          >
            取消
          </button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="exportingPins"
            data-testid="confirm-export-initial-pins-btn"
            @click="confirmExportInitialPins"
          >
            {{ exportingPins ? '生成导出中…' : '确认生成并下载 (.xlsx)' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
