<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { apiGet, apiPatch, apiPost } from '../../shared/api'
import { getErrorMessage } from '../../shared/errors'
import { formatDateTime } from '../../shared/format'
import { adminAuth, getRoleLabel } from '../state/auth'
import type { AdminRole, AdminUserRecord, PaginatedResponse } from '../types'

const filters = reactive({
  role: '',
  active: '',
  q: '',
})

const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const users = ref<AdminUserRecord[]>([])
const loading = ref(false)
const errorMessage = ref('')
const noticeMessage = ref('')

// Create user modal
const createOpen = ref(false)
const creating = ref(false)
const createError = ref('')
const createForm = reactive({
  username: '',
  display_name: '',
  role: 'team_lead' as AdminRole,
  scope_branch: '',
  scope_team: '',
})

// Edit user modal
const editingUser = ref<AdminUserRecord | null>(null)
const editSaving = ref(false)
const editError = ref('')
const editForm = reactive({
  display_name: '',
  scope_branch: '',
  scope_team: '',
  active: true,
})

// Reset password confirm & one-time secret modal
const resetTarget = ref<AdminUserRecord | null>(null)
const resetting = ref(false)
const resetError = ref('')
const oneTimePassword = ref<{ title: string; username: string; password: string } | null>(null)
const passwordCopied = ref(false)

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

async function loadUsers(): Promise<void> {
  loading.value = true
  errorMessage.value = ''
  try {
    const params = new URLSearchParams()
    if (filters.role) params.set('role', filters.role)
    if (filters.active) params.set('active', filters.active)
    if (filters.q.trim()) params.set('q', filters.q.trim())
    params.set('page', String(page.value))
    params.set('page_size', String(pageSize.value))
    const res = await apiGet<PaginatedResponse<AdminUserRecord>>(
      `/api/admin/users?${params.toString()}`,
    )
    users.value = res.items
    total.value = res.total
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '加载后台账号列表失败')
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  page.value = 1
  void loadUsers()
}

function handleResetFilters(): void {
  filters.role = ''
  filters.active = ''
  filters.q = ''
  page.value = 1
  void loadUsers()
}

function goToPage(nextPage: number): void {
  if (nextPage < 1 || nextPage > totalPages.value) return
  page.value = nextPage
  void loadUsers()
}

function formatUserScope(user: AdminUserRecord): string {
  if (user.role === 'admin') return '全站'
  if (user.role === 'branch_head') return user.scope_branch || '—'
  return [user.scope_branch, user.scope_team].filter(Boolean).join(' · ') || '—'
}

function openCreateModal(): void {
  createForm.username = ''
  createForm.display_name = ''
  createForm.role = 'team_lead'
  createForm.scope_branch = ''
  createForm.scope_team = ''
  createError.value = ''
  createOpen.value = true
}

async function handleCreateUser(): Promise<void> {
  createError.value = ''
  const username = createForm.username.trim()
  const displayName = createForm.display_name.trim()
  const branch = createForm.scope_branch.trim()
  const team = createForm.scope_team.trim()

  if (!username) {
    createError.value = '请输入用户名'
    return
  }
  if (/\s/.test(username)) {
    createError.value = '用户名不能包含空格'
    return
  }
  if (!displayName) {
    createError.value = '请输入显示名称'
    return
  }
  if (createForm.role === 'branch_head' && !branch) {
    createError.value = '分校长必须填写分校'
    return
  }
  if (createForm.role === 'team_lead' && (!branch || !team)) {
    createError.value = '角色为队长时，分校和队伍必填'
    return
  }

  creating.value = true
  try {
    const created = await apiPost<AdminUserRecord>('/api/admin/users', {
      username,
      display_name: displayName,
      role: createForm.role,
      scope_branch: createForm.role === 'admin' ? null : branch,
      scope_team: createForm.role === 'team_lead' ? team : null,
    })
    createOpen.value = false
    passwordCopied.value = false
    if (created.initial_password) {
      oneTimePassword.value = {
        title: '后台账号已创建',
        username: created.username,
        password: created.initial_password,
      }
    }
    noticeMessage.value = `已创建后台账号「${created.username}」`
    await loadUsers()
  } catch (err) {
    createError.value = getErrorMessage(err, '创建后台账号失败')
  } finally {
    creating.value = false
  }
}

function openEditModal(user: AdminUserRecord): void {
  editingUser.value = user
  editForm.display_name = user.display_name
  editForm.scope_branch = user.scope_branch ?? ''
  editForm.scope_team = user.scope_team ?? ''
  editForm.active = user.active
  editError.value = ''
}

async function handleSaveEdit(): Promise<void> {
  if (!editingUser.value) return
  editError.value = ''

  const displayName = editForm.display_name.trim()
  const branch = editForm.scope_branch.trim()
  const team = editForm.scope_team.trim()

  if (!displayName) {
    editError.value = '显示名称不能为空'
    return
  }
  if (editingUser.value.role === 'branch_head' && !branch) {
    editError.value = '分校长必须填写分校'
    return
  }
  if (editingUser.value.role === 'team_lead' && (!branch || !team)) {
    editError.value = '角色为队长时，分校和队伍必填'
    return
  }

  editSaving.value = true
  try {
    await apiPatch<AdminUserRecord>(`/api/admin/users/${editingUser.value.id}`, {
      display_name: displayName,
      active: editForm.active,
      scope_branch: editingUser.value.role === 'admin' ? null : branch,
      scope_team: editingUser.value.role === 'team_lead' ? team : null,
    })
    noticeMessage.value = `已更新账号「${editingUser.value.username}」`
    editingUser.value = null
    await loadUsers()
  } catch (err) {
    editError.value = getErrorMessage(err, '更新后台账号失败')
  } finally {
    editSaving.value = false
  }
}

async function toggleUserActive(user: AdminUserRecord): Promise<void> {
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await apiPatch<AdminUserRecord>(`/api/admin/users/${user.id}`, {
      active: !user.active,
    })
    noticeMessage.value = `已${user.active ? '停用' : '启用'}账号「${user.username}」`
    await loadUsers()
  } catch (err) {
    errorMessage.value = getErrorMessage(err, '修改账号状态失败')
  }
}

async function confirmResetPassword(): Promise<void> {
  if (!resetTarget.value) return
  resetting.value = true
  resetError.value = ''
  try {
    const username = resetTarget.value.username
    const res = await apiPost<{ initial_password: string }>(
      `/api/admin/users/${resetTarget.value.id}/reset-password`,
    )
    resetTarget.value = null
    passwordCopied.value = false
    oneTimePassword.value = {
      title: '初始密码已重置',
      username,
      password: res.initial_password,
    }
    await loadUsers()
  } catch (err) {
    resetError.value = getErrorMessage(err, '重置密码失败')
  } finally {
    resetting.value = false
  }
}

async function copyPassword(text: string): Promise<void> {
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
    passwordCopied.value = true
  } catch {
    passwordCopied.value = false
  }
}

onMounted(() => {
  void loadUsers()
})
</script>

<template>
  <div>
    <div class="page-toolbar">
      <span class="section-desc">
        共 {{ total }} 个后台账号。停用或重置密码会立即使该账号所有会话失效。
      </span>
      <button
        type="button"
        class="btn btn-primary"
        data-testid="create-admin-user-btn"
        @click="openCreateModal"
      >
        新建后台账号
      </button>
    </div>

    <div v-if="noticeMessage" class="alert alert-success" role="status">
      {{ noticeMessage }}
    </div>
    <div v-if="errorMessage" class="alert alert-error" role="alert">
      {{ errorMessage }}
    </div>

    <form class="filter-bar" @submit.prevent="handleSearch">
      <div class="filter-field">
        <label for="user-filter-role">角色</label>
        <select id="user-filter-role" v-model="filters.role" class="select">
          <option value="">全部角色</option>
          <option value="admin">管理员</option>
          <option value="branch_head">分校长</option>
          <option value="team_lead">队长</option>
        </select>
      </div>

      <div class="filter-field">
        <label for="user-filter-active">状态</label>
        <select id="user-filter-active" v-model="filters.active" class="select">
          <option value="">全部状态</option>
          <option value="true">启用</option>
          <option value="false">停用</option>
        </select>
      </div>

      <div class="filter-field" style="min-width: 200px">
        <label for="user-filter-q">关键词</label>
        <input
          id="user-filter-q"
          v-model="filters.q"
          type="text"
          class="input"
          placeholder="用户名 / 显示名称"
        />
      </div>

      <div class="toolbar-actions" style="padding-bottom: 1px">
        <button type="submit" class="btn btn-primary" :disabled="loading">查询</button>
        <button type="button" class="btn" :disabled="loading" @click="handleResetFilters">重置</button>
      </div>
    </form>

    <div class="table-wrap">
      <div v-if="loading" class="loading-state">正在加载后台账号…</div>
      <div v-else-if="users.length === 0" class="empty-state">暂无符合条件的后台账号</div>
      <table v-else class="data-table" data-testid="admin-users-table">
        <thead>
          <tr>
            <th>用户名</th>
            <th>显示名称</th>
            <th>角色</th>
            <th>管理范围</th>
            <th>状态</th>
            <th>改密要求</th>
            <th>创建时间</th>
            <th style="width: 240px">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="u in users" :key="u.id">
            <td class="mono"><strong>{{ u.username }}</strong></td>
            <td>{{ u.display_name }}</td>
            <td><span class="badge badge-primary">{{ getRoleLabel(u.role) }}</span></td>
            <td>{{ formatUserScope(u) }}</td>
            <td>
              <span class="badge" :class="u.active ? 'badge-success' : 'badge-danger'">
                {{ u.active ? '启用' : '停用' }}
              </span>
            </td>
            <td>
              <span v-if="u.must_change_password" class="badge badge-warning">待改初始密码</span>
              <span v-else class="badge badge-neutral">正常</span>
            </td>
            <td class="mono">{{ formatDateTime(u.created_at) }}</td>
            <td>
              <div class="table-actions">
                <button type="button" class="btn btn-sm" @click="openEditModal(u)">
                  编辑
                </button>
                <button
                  type="button"
                  class="btn btn-sm"
                  :disabled="u.id === adminAuth.user?.id && u.active"
                  :title="u.id === adminAuth.user?.id ? '不能停用当前登录账号' : undefined"
                  @click="toggleUserActive(u)"
                >
                  {{ u.active ? '停用' : '启用' }}
                </button>
                <button type="button" class="btn btn-sm" @click="resetTarget = u; resetError = ''">
                  重置密码
                </button>
              </div>
            </td>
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

    <!-- Create User Modal -->
    <div v-if="createOpen" class="modal-backdrop" role="dialog" aria-modal="true">
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">新建后台账号</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="createOpen = false">
            ×
          </button>
        </div>

        <div v-if="createError" class="alert alert-error" role="alert">
          {{ createError }}
        </div>

        <form @submit.prevent="handleCreateUser">
          <div class="form-field">
            <label class="form-label" for="new-admin-username">
              用户名<span class="required-mark">*</span>
            </label>
            <input
              id="new-admin-username"
              v-model="createForm.username"
              type="text"
              class="input"
              placeholder="英文或数字，不含空格"
              :disabled="creating"
            />
          </div>

          <div class="form-field">
            <label class="form-label" for="new-admin-display">
              显示名称<span class="required-mark">*</span>
            </label>
            <input
              id="new-admin-display"
              v-model="createForm.display_name"
              type="text"
              class="input"
              placeholder="例如：一分校一队队长"
              :disabled="creating"
            />
          </div>

          <div class="form-field">
            <label class="form-label" for="new-admin-role">
              角色<span class="required-mark">*</span>
            </label>
            <select id="new-admin-role" v-model="createForm.role" class="select" :disabled="creating">
              <option value="admin">管理员（全站读写）</option>
              <option value="branch_head">分校长（本分校只读＋导出）</option>
              <option value="team_lead">队长（本分校本队只读＋导出）</option>
            </select>
          </div>

          <div v-if="createForm.role !== 'admin'" class="form-field">
            <label class="form-label" for="new-admin-branch">
              绑定分校<span class="required-mark">*</span>
            </label>
            <input
              id="new-admin-branch"
              v-model="createForm.scope_branch"
              type="text"
              class="input"
              placeholder="例如：一分校"
              :disabled="creating"
            />
          </div>

          <div v-if="createForm.role === 'team_lead'" class="form-field">
            <label class="form-label" for="new-admin-team">
              绑定队伍<span class="required-mark">*</span>
            </label>
            <input
              id="new-admin-team"
              v-model="createForm.scope_team"
              type="text"
              class="input"
              placeholder="例如：1队"
              :disabled="creating"
            />
            <span class="form-hint">角色为队长时，分校和队伍必填。</span>
          </div>

          <div class="modal-actions">
            <button type="button" class="btn" :disabled="creating" @click="createOpen = false">
              取消
            </button>
            <button type="submit" class="btn btn-primary" :disabled="creating">
              {{ creating ? '创建中…' : '创建并生成初始密码' }}
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Edit User Modal -->
    <div v-if="editingUser" class="modal-backdrop" role="dialog" aria-modal="true">
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">编辑账号：{{ editingUser.username }}</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="editingUser = null">
            ×
          </button>
        </div>

        <div v-if="editError" class="alert alert-error" role="alert">
          {{ editError }}
        </div>

        <form @submit.prevent="handleSaveEdit">
          <div class="form-field">
            <label class="form-label">角色（不可更改）</label>
            <input type="text" class="input" :value="getRoleLabel(editingUser.role)" disabled />
          </div>

          <div class="form-field">
            <label class="form-label" for="edit-admin-display">
              显示名称<span class="required-mark">*</span>
            </label>
            <input
              id="edit-admin-display"
              v-model="editForm.display_name"
              type="text"
              class="input"
              :disabled="editSaving"
            />
          </div>

          <div v-if="editingUser.role !== 'admin'" class="form-field">
            <label class="form-label" for="edit-admin-branch">
              绑定分校<span class="required-mark">*</span>
            </label>
            <input
              id="edit-admin-branch"
              v-model="editForm.scope_branch"
              type="text"
              class="input"
              :disabled="editSaving"
            />
          </div>

          <div v-if="editingUser.role === 'team_lead'" class="form-field">
            <label class="form-label" for="edit-admin-team">
              绑定队伍<span class="required-mark">*</span>
            </label>
            <input
              id="edit-admin-team"
              v-model="editForm.scope_team"
              type="text"
              class="input"
              :disabled="editSaving"
            />
          </div>

          <div class="form-field">
            <label class="checkbox-label">
              <input
                v-model="editForm.active"
                type="checkbox"
                :disabled="editSaving || editingUser.id === adminAuth.user?.id"
              />
              账号处于启用状态
            </label>
          </div>

          <div class="modal-actions">
            <button type="button" class="btn" :disabled="editSaving" @click="editingUser = null">
              取消
            </button>
            <button type="submit" class="btn btn-primary" :disabled="editSaving">
              {{ editSaving ? '保存中…' : '保存修改' }}
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Reset Password Confirm Modal -->
    <div v-if="resetTarget" class="modal-backdrop" role="dialog" aria-modal="true">
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">确认重置密码</h3>
          <button type="button" class="modal-close" aria-label="关闭" @click="resetTarget = null">
            ×
          </button>
        </div>

        <div v-if="resetError" class="alert alert-error" role="alert">
          {{ resetError }}
        </div>

        <p>
          确定重置账号 <strong>{{ resetTarget.username }}</strong>（{{ resetTarget.display_name }}）的密码吗？该账号全部现有会话将立即失效，下次登录须修改密码。
        </p>

        <div class="modal-actions">
          <button type="button" class="btn" :disabled="resetting" @click="resetTarget = null">
            取消
          </button>
          <button type="button" class="btn btn-primary" :disabled="resetting" @click="confirmResetPassword">
            {{ resetting ? '重置中…' : '确认重置密码' }}
          </button>
        </div>
      </div>
    </div>

    <!-- One-Time Password Display Modal -->
    <div
      v-if="oneTimePassword"
      class="modal-backdrop"
      role="dialog"
      aria-modal="true"
      data-testid="initial-password-modal"
    >
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">{{ oneTimePassword.title }}</h3>
        </div>

        <div class="alert alert-warning">
          初始密码仅显示这一次，关闭窗口后将无法再次查看。请立即复制并交予账号持有人，首次登录后系统将强制修改密码。
        </div>

        <p style="margin: 0">
          用户名：<strong class="mono">{{ oneTimePassword.username }}</strong>
        </p>

        <div class="secret-box">
          <span class="secret-value" data-testid="generated-password-value">
            {{ oneTimePassword.password }}
          </span>
          <button
            type="button"
            class="btn btn-sm"
            @click="copyPassword(oneTimePassword.password)"
          >
            {{ passwordCopied ? '已复制' : '复制密码' }}
          </button>
        </div>

        <div class="modal-actions">
          <button type="button" class="btn btn-primary" @click="oneTimePassword = null">
            我已记录，关闭
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
